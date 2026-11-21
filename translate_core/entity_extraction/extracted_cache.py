"""Durable cache of segments already extracted, to skip redundant LLM calls.

The live confirm path runs ``extract_and_ingest`` on every confirmed
segment. Without a record of what has already been extracted, re-confirming
( or confirming a segment whose entities are already in the KG) calls the smol
model again and again. This cache keys on ``(origin, seg_idx, content_hash)``:

* ``lookup(origin, seg_idx, content_hash)`` → True if that exact bilingual pair
  was already extracted. The content_hash makes the entry invalid when the
  segment text changes (re-edit + re-confirm re-extracts — desired).
* ``record(origin, seg_idx, content_hash, ...)`` → mark as extracted, called
  only after a *successful* extraction (extractor reachable: errors == 0).

This is the dual of ``pending_queue``: pending = "failed, awaiting replay";
this cache = "succeeded, don't re-extract". Both are operational state only —
never ingested into the KG, never bypass the review queue (O-10).

Storage: ``data/extracted_segments.json`` — a single JSON object mapping
``"<origin>#<seg_idx>#<content_hash>"`` → a small record.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict

log = logging.getLogger(__name__)

CACHE_PATH = Path("data/extracted_segments.json")


def content_hash(src: str, tgt: str) -> str:
    return hashlib.sha1(f"{src}\x1f{tgt}".encode("utf-8")).hexdigest()[:16]


def _key(origin: str, seg_idx: int, chash: str) -> str:
    return f"{origin}#{seg_idx}#{chash}"


def _load(path: Path = CACHE_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        log.warning("extracted_cache: corrupt cache, ignoring")
        return {}


def _save(data: Dict[str, Any], path: Path = CACHE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def lookup(origin: str, seg_idx: int, src: str, tgt: str,
           path: Path = CACHE_PATH) -> bool:
    """True iff this exact bilingual pair was already successfully extracted."""
    chash = content_hash(src, tgt)
    data = _load(path)
    return _key(origin, seg_idx, chash) in data


def record(origin: str, seg_idx: int, src: str, tgt: str,
           *, written: int = 0, queued: int = 0,
           path: Path = CACHE_PATH) -> None:
    """Mark a segment as extracted. Call only after a successful extraction."""
    chash = content_hash(src, tgt)
    key = _key(origin, seg_idx, chash)
    data = _load(path)
    # Preserve an existing record's counts if re-recorded (e.g. replay after
    # an earlier success); otherwise store fresh.
    existing = data.get(key, {})
    data[key] = {
        "ts": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "written": written or existing.get("written", 0),
        "queued": queued or existing.get("queued", 0),
    }
    _save(data, path)


def stats(path: Path = CACHE_PATH) -> Dict[str, int]:
    data = _load(path)
    return {"extracted_segments": len(data)}
