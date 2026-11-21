#!/usr/bin/env python3
"""Backfill the live-extraction pending queue from a project's confirmed apparatus segments.

Segments that were confirmed before the pending-queue existed (or while the
smol model was down) never got their entities extracted, so their
``cited_in``/``written_by``/``published_by`` edges are missing. This script
queues every *confirmed* apparatus segment (footnote, bibliography_entry,
inline_citation, endnote) of a project into ``data/extraction_pending.jsonl``
WITHOUT touching the KG. Then run::

    python run_entity_extraction.py --replay-pending

to drain the queue through ``extract_and_ingest`` (needs Ollama up) and
actually write the edges.

Short references like "Ibid., p. 3" are skipped here (``collect_from_editor_segment``
would drop them anyway). Use --dry-run to preview what would be queued.

Usage:
    python scripts/backfill_pending_from_project.py data/projects/9f6cbcc5.json
    python scripts/backfill_pending_from_project.py data/projects/9f6cbcc5.json --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from translate_core.citation_collector import collect_from_editor_segment
from translate_core.entity_extraction.pending_queue import append_pending

# Apparatus types whose confirmed segments drive citation/entity extraction.
APPARATUS_TYPES = {"footnote", "bibliography_entry", "bibliography", "inline_citation", "endnote"}

# Crude short-reference detector (mirrors citation_collector.is_short_reference
# intent) so we don't queue "Ibid., p. 3" entries that would just be dropped.
_SHORT_REF = re.compile(r"^\s*(\[\^[^\]]+\]:\s*)?(ibid\.|op\.\s*cit\.|loc\.\s*cit\.|cf\.|see\s)", re.IGNORECASE)


def _slugify_project(filename: str, project_id: str) -> str:
    base = (filename or project_id or "project").lower()
    return (re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:80]) or "project"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("project_json", type=Path, help="Path to a data/projects/<id>.json file")
    p.add_argument("--dry-run", action="store_true", help="List what would be queued; write nothing.")
    args = p.parse_args()

    proj = json.loads(args.project_json.read_text(encoding="utf-8"))
    filename = proj.get("filename") or args.project_json.stem
    project_id = proj.get("id") or args.project_json.stem
    lang_pair = (proj.get("lang_pair") or "en->sl").replace("->", "-")
    container = _slugify_project(filename, project_id)

    segs = proj.get("segments", [])
    meta = {m.get("index"): m for m in proj.get("segments_meta", [])}

    queued = 0
    skipped_short = 0
    skipped_not_apparatus = 0
    skipped_not_done = 0
    for s in segs:
        if s.get("status") != "done":
            skipped_not_done += 1
            continue
        m = meta.get(s.get("id"), {})
        stype = m.get("type")
        if stype not in APPARATUS_TYPES:
            skipped_not_apparatus += 1
            continue
        src = s.get("source") or ""
        tgt = s.get("target") or ""
        if _SHORT_REF.match(src) or len(src.strip()) < 15:
            skipped_short += 1
            continue
        snippet = collect_from_editor_segment(
            segment_text=src,
            segments_meta_entry=m,
            project_id=project_id,
            container_work_id=container,
            target_text=tgt,
            lang_pair=lang_pair,
        )
        if snippet is None:
            skipped_short += 1
            continue
        if args.dry_run:
            print(f"  [dry-run] {snippet.origin}#{snippet.segment_idx} fmt={snippet.format} | {src[:70]!r}")
            queued += 1
            continue
        added = append_pending(
            origin=snippet.origin,
            seg_idx=snippet.segment_idx,
            container_work_id=snippet.container_work_id or container,
            src=src,
            tgt=tgt,
            fmt=snippet.format,
            lang_pair=lang_pair,
            reason="backfill",
        )
        if added:
            queued += 1

    print(f"\nProject: {args.project_json.name}  container=source:{container}  lang_pair={lang_pair}")
    print(f"  queued={queued}  skipped_short={skipped_short}  "
          f"skipped_not_apparatus={skipped_not_apparatus}  skipped_not_done={skipped_not_done}")
    if not args.dry_run and queued:
        print("  Run `python run_entity_extraction.py --replay-pending` to drain (needs Ollama up).")


if __name__ == "__main__":
    main()
