"""Durable pending queue for live entity extraction.

When the live smol extractor is unavailable (Ollama down, model missing,
timeout) at segment-confirm time, the segment is appended here instead of
being silently lost. ``run_entity_extraction.py --replay-pending`` drains
the queue once the model is back, re-running extraction through the same
``extract_and_ingest`` chokepoint and wiring ``cited_in``/``written_by``/
``published_by`` exactly as the live path would have.

The queue is a JSONL file at ``data/extraction_pending.jsonl``. Each line is
one pending segment carrying enough context to rebuild a ``CitationSnippet``.
Entries are keyed by ``(origin, seg_idx, content_hash)`` so a segment
re-confirmed while the model is down does not duplicate.

This file holds operational state only — it is never ingested into the KG
and never bypasses the review queue (O-10). Successful replay routes through
``extract_and_ingest`` → ``write_to_kg`` like any other extraction.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

log = logging.getLogger(__name__)

PENDING_PATH = Path("data/extraction_pending.jsonl")


def content_hash(src: str, tgt: str) -> str:
    """Stable short hash of the bilingual pair, for dedup and change detection."""
    return hashlib.sha1(f"{src}\x1f{tgt}".encode("utf-8")).hexdigest()[:16]


def _entry_key(origin: str, seg_idx: int, chash: str) -> str:
    return f"{origin}#{seg_idx}#{chash}"


def append_pending(
    *,
    origin: str,
    seg_idx: int,
    container_work_id: str,
    src: str,
    tgt: str,
    fmt: str,
    lang_pair: Optional[str] = None,
    reason: str = "",
    path: Path = PENDING_PATH,
) -> bool:
    """Append one pending segment. Returns True if added, False if deduped.

    Dedup is by ``(origin, seg_idx, content_hash)``: a segment re-confirmed
    with unchanged text while the model is down is not re-appended.
    """
    chash = content_hash(src, tgt)
    key = _entry_key(origin, seg_idx, chash)
    if any(e.get("_key") == key for e in iter_pending(path)):
        return False
    entry: Dict[str, Any] = {
        "_key": key,
        "origin": origin,
        "seg_idx": seg_idx,
        "container_work_id": container_work_id,
        "src": src,
        "tgt": tgt,
        "format": fmt,
        "content_hash": chash,
        "reason": reason,
    }
    if lang_pair:
        entry["lang_pair"] = lang_pair
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return True


def iter_pending(path: Path = PENDING_PATH) -> Iterator[Dict[str, Any]]:
    """Yield pending entries, skipping malformed lines."""
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                log.warning("pending_queue: skipping malformed line")
                continue


def load_pending(path: Path = PENDING_PATH) -> List[Dict[str, Any]]:
    return list(iter_pending(path))


def remove_pending(keys: set[str], path: Path = PENDING_PATH) -> int:
    """Remove entries whose ``_key`` is in ``keys``. Returns count removed.

    Rewrites the file atomically (temp + replace), preserving order of the
    remaining entries.
    """
    if not path.exists():
        return 0
    keep: List[Dict[str, Any]] = []
    removed = 0
    for e in iter_pending(path):
        if e.get("_key") in keys:
            removed += 1
        else:
            keep.append(e)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for e in keep:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return removed
