#!/usr/bin/env python3
"""Orchestrator for the project-type-aware TM entity extractor.

Two-phase pipeline:
  Phase A (export):  --export-segments → writes segments to JSON for OMP agent dispatch
  Phase B (ingest):  --ingest-extractions → reads smol agent results, scores, writes to KG

The smol model (GLM-5.1) is NEVER called from this codebase. It is dispatched
as an agent via the OMP harness, which processes the exported segments and writes
results to data/smol_extractions.json.

No VL calls. No regex heuristics for entity extraction. The book_extractor regex
is kept ONLY as a fallback for citation-style segments where no smol extraction
is available.
"""

from __future__ import annotations

import logging

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).parent))

from translate_core.entity_extraction.smol_extractor import (
    _detect_source_lang,
    format_extract_prompt,
    build_record,
)
from translate_core.entity_extraction.book_extractor import (
    extract_from_book_origin,
)
from translate_core.tm import TranslationMemory
from translate_core.entity_extraction.origin_walker import (
    build_origin_contexts,
    OriginContext,
)
from translate_core.container_attribution import (
    load_curator_anchors,
    load_ngram_anchors,
    attribute_segments_to_containers,
)
from translate_core.kg_ingest_entities import (
    aggregate_agent_signals,
    aggregate_institution_signals,
    score_all,
    dedup_records,
    write_to_kg,
)
from translate_core.citation_collector import (
    CitationSnippet,
    extract_and_ingest,
)
from translate_core.entity_extraction.citation_types import detect_style
from translate_core.entity_extraction.pending_queue import (
    load_pending,
    remove_pending,
)
from translate_core.knowledge_graph import KnowledgeGraph
# ── Paths ─────────────────────────────────────────────────────────────────────

SEGMENTS_EXPORT_PATH = Path("data/smold_segments_for_extraction.json")
SMOL_EXTRACTIONS_PATH = Path("data/smol_entities_map/smol_extractions.json")


# ── Phase A: Export segments for OMP agent dispatch ───────────────────────────

log = logging.getLogger(__name__)

def export_segments(
    contexts: List[OriginContext],
    attrib_result,
    entries_by_t_index: dict[tuple[str, int], int],
) -> None:
    """Write non-noise segments to JSON for OMP smol agent extraction.

    Each segment gets a prompt pre-formatted for the smol model, plus
    metadata (origin, seg_idx, t_index, container_work_id from attribution).
    """
    export: list[dict] = []

    for ctx in contexts:
        for lbl in ctx.labels:
            if lbl.klass.value == "noise":
                continue

            seg_idx = int(lbl.idx)
            t_index = entries_by_t_index.get((ctx.origin, seg_idx))
            container_work_id = ""
            if t_index is not None:
                container_work_id = attrib_result.attributed.get(
                    (ctx.origin, t_index), ""
                )

            prompt = format_extract_prompt(
                src=lbl.src,
                tgt=lbl.tgt,
                origin=ctx.origin,
            )

            export.append({
                "origin": ctx.origin,
                "seg_idx": seg_idx,
                "t_index": t_index,
                "container_work_id": container_work_id,
                "klass": lbl.klass.value,
                "src": lbl.src[:800],
                "tgt": lbl.tgt[:800],
                "prompt": prompt,
            })

    SEGMENTS_EXPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SEGMENTS_EXPORT_PATH.write_text(
        json.dumps(export, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    log.info(f"Wrote {len(export)} segments to {SEGMENTS_EXPORT_PATH}")
    log.info("         Now dispatch OMP smol agents to extract entities.")
    log.info(f"         Write results to {SMOL_EXTRACTIONS_PATH}")


# ── Phase B: Ingest smol agent extraction results ──────────────────────────────

def ingest_extractions(
    args,
    contexts: List[OriginContext],
    attrib_result,
    entries_by_t_index: dict[tuple[str, int], int],
    entries_by_origin: dict[str, list[dict]],
) -> None:
    """Read smol agent results, merge with book_extractor fallback, score, ingest."""
    if not SMOL_EXTRACTIONS_PATH.exists():
        log.error(f"ERROR: No smol extraction results at {SMOL_EXTRACTIONS_PATH}")
        log.info("         Run --export-segments first, then dispatch OMP agents.")
        sys.exit(1)

    raw_extractions = json.loads(SMOL_EXTRACTIONS_PATH.read_text(encoding="utf-8"))
    log.info(f"Loaded {len(raw_extractions)} extraction results from {SMOL_EXTRACTIONS_PATH}")

    all_records: List[dict] = []

    # Build index: (origin, seg_idx) → extraction result
    smol_by_key: dict[tuple[str, int], dict] = {}
    for item in raw_extractions:
        key = (item.get("origin", ""), item.get("seg_idx", -1))
        smol_by_key[key] = item

    # Process each origin context
    for ctx in contexts:
        # Try smol extractions first, fall back to book_extractor per segment
        ctx_records: List[dict] = []
        smol_hit_count = 0
        fallback_count = 0

        for lbl in ctx.labels:
            if lbl.klass.value == "noise":
                continue

            local_idx = int(lbl.idx)
            key = (ctx.origin, local_idx)
            smol_result = smol_by_key.get(key)

            if smol_result and smol_result.get("entities"):
                # Use smol agent extraction
                entities = smol_result["entities"]
                # Determine container_work_id
                container = smol_result.get("container_work_id", "")
                if not container:
                    t_index = entries_by_t_index.get((ctx.origin, local_idx))
                    if t_index is not None:
                        container = attrib_result.attributed.get(
                            (ctx.origin, t_index), ""
                        )

                # Phase 1B: build_record now requires explicit src_lang/tgt_lang
                # (no EN/SL defaults). Derive from the origin filename via the
                # same regex detector smol_extractor uses internally.
                src_lang, tgt_lang = _detect_source_lang(ctx.origin)
                for ent in entities:
                    rec = build_record(
                        ent, ctx.origin, local_idx, container,
                        src_lang=src_lang, tgt_lang=tgt_lang,
                    )
                    if rec:
                        ctx_records.append(rec)
                smol_hit_count += 1
            else:
                fallback_count += 1
        # If smol returned nothing for this entire context, fall back to
        # book_extractor (regex) ONLY when the user did not pass --no-fallback.
        # The user has explicitly stated they want NO regex extraction when
        # smol coverage is complete.
        if not ctx_records:
            if args.no_fallback:
                log.info(f"      {ctx.origin}: smol returned 0, book_extractor fallback DISABLED (--no-fallback)")
            else:
                ctx_records = extract_from_book_origin(ctx.labels)
                log.info(f"      {ctx.origin}: smol returned 0, using book_extractor fallback ({len(ctx_records)} records)")
        else:
            log.info(f"      {ctx.origin}: {smol_hit_count} smol hits, {fallback_count} segments without smol ({'no fallback' if args.no_fallback else 'book_extractor fallback'})")

        # Per-segment supplement: only when fallback is enabled
        if ctx_records and fallback_count > 0 and not args.no_fallback:
            book_recs = extract_from_book_origin(ctx.labels)
            existing_keys = {
                (r["kind"], r["payload"].get("name") or r["payload"].get("title_en") or r["payload"].get("title_orig"))
                for r in ctx_records
                if isinstance(r.get("payload"), dict)
            }
            added = 0
            for br in book_recs:
                key = (
                    br["kind"],
                    br["payload"].get("name") or br["payload"].get("title_en") or br["payload"].get("title_orig"),
                )
                if key not in existing_keys:
                    ctx_records.append(br)
                    added += 1
            if added:
                log.info(f"      {ctx.origin}: supplemented with {added} book_extractor records")
        # Retarget cited_in. Two valid sources of a container_work_id, in
        # priority order:
        #   (1) attribution      — curator + ngram anchors propagated through
        #                          the TM by translate_core.container_attribution
        #   (2) smol payload     — the smol model itself surfaced a container
        # Each yields a `retargeted_via` provenance tag.
        retargeted_attr = 0
        retargeted_smol = 0
        # Retarget container_work_id for ALL types that carry one:
        # cited_work, artwork, performance, concept. Each kind uses
        # `cited_in → container` per ontology §3.2 when ingested.
        for r in ctx_records:
            if r["kind"] not in ("cited_work", "artwork", "performance", "concept"):
                continue
            local_idx = r["source"].get("segment_idx", -1)
            if local_idx < 0:
                continue
            origin = r["source"].get("origin", "")
            t_index = entries_by_t_index.get((origin, int(local_idx)))
            attr_cid = (
                attrib_result.attributed.get((origin, t_index))
                if t_index is not None
                else None
            )
            if attr_cid:
                r["payload"]["container_work_id"] = attr_cid
                r["source"]["retargeted_to"] = f"source:{attr_cid}"
                r["source"]["retargeted_via"] = "attribution"
                retargeted_attr += 1
                continue
            # The smol payload already carried a container_work_id from the
            # per-segment cascade. Acknowledge it as retargeted so the orphan
            # gate below doesn't drop it.
            smol_cwid = r["payload"].get("container_work_id")
            if smol_cwid:
                r["source"]["retargeted_to"] = (
                    smol_cwid if smol_cwid.startswith("source:")
                    else f"source:{smol_cwid}"
                )
                r["source"]["retargeted_via"] = "smol_payload"
                retargeted_smol += 1

        # cited_works without ANY container reference stay as floating
        # bibliography nodes — ontology §2.4 does not require cited_in.
        # We only drop records that lack both container_work_id and any
        # identifying title (i.e. shapeless records).
        kept_recs: List[dict] = []
        dropped_shapeless = 0
        for r in ctx_records:
            if r["kind"] == "cited_work":
                p = r.get("payload", {})
                has_title = bool(
                    p.get("title_orig") or p.get("title_translation")
                    or p.get("title_en") or p.get("title_sl")
                )
                if not has_title:
                    dropped_shapeless += 1
                    continue
            kept_recs.append(r)

        log.info(f"      {ctx.origin}: {len(ctx_records)} raw records (retargeted: {retargeted_attr} attribution, {retargeted_smol} smol_payload; dropped {dropped_shapeless} shapeless cited_work; dominant={ctx.dominant})")
        all_records.extend(kept_recs)

    log.info(f"      {len(all_records)} records after orphan-citation drop")

    # Phase 7: bilingual enrichment retired with the VL stack. The
    # `--no-bilingual` flag is kept on the argparser for backward compat
    # but is now a no-op; Phase 11 will remove it entirely along with
    # the rest of this orchestrator.

    # Score and deduplicate
    log.info("[4/5] Aggregating signals, scoring, deduplicating …")
    aggregate_agent_signals(all_records)
    aggregate_institution_signals(all_records)
    scored = score_all(all_records)
    deduped = dedup_records(scored)
    re_scored = score_all(deduped)
    log.info(f"      after dedup: {len(re_scored)} records")

    tier_counts = Counter(r.get("tier") for r in re_scored)
    log.info(f"      tiers: direct_write={tier_counts.get('direct_write', 0)} review={tier_counts.get('review', 0)} drop={tier_counts.get('drop', 0)}")

    # Preview
    if args.preview_patterns:
        preview_path = args.output_dir / "extraction_pattern_preview.md"
        log.info(f"Writing pattern preview to {preview_path} …")
        preview_path.write_text(_build_preview(contexts, re_scored), encoding="utf-8")

    # Write review + dropped files
    review_path = args.output_dir / "extraction_review.json"
    dropped_path = args.output_dir / "extraction_dropped.jsonl"

    if args.dry_run:
        review = [r for r in re_scored if r.get("tier") == "review"]
        dropped = [r for r in re_scored if r.get("tier") == "drop"]
        if review:
            review_path.write_text(
                json.dumps(review, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
        if dropped:
            with open(dropped_path, "w", encoding="utf-8") as f:
                for r in dropped:
                    f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
        log.info("\nWrote:")
        if args.preview_patterns:
            log.info(f"  {preview_path}")
        if review:
            log.info(f"  {review_path} ({len(review)} records)")
        if dropped:
            log.info(f"  {dropped_path} ({len(dropped)} records)")
        log.info("\nNo KG writes performed (dry run).")
        return

    # Real write mode
    log.info("Writing direct-tier records to KG …")
    from translate_core.knowledge_graph import KnowledgeGraph
    if args.kg_path:
        # Ensure parent dir exists; KnowledgeGraph reads from this path on
        # construction (or starts empty if the file is absent).
        args.kg_path.parent.mkdir(parents=True, exist_ok=True)
        kg = KnowledgeGraph(db_path=args.kg_path)
        log.info(f"      writing to KG at: {args.kg_path}")
    else:
        kg = KnowledgeGraph()
        log.info("      writing to default KG (data/knowledge.db)")
    stats = write_to_kg(
        kg, re_scored,
        review_path=review_path,
        dropped_path=dropped_path,
        dry_run=False,
    )
    log.info(f"      direct-write: {stats.direct_write}")
    log.info(f"      review queue: {stats.review_queued}")
    log.info(f"      dropped:      {stats.dropped}")
    log.info("\nBy kind:")
    for kind, counts in stats.by_kind.items():
        log.info(f"  {kind:18s} direct={counts['direct_write']:5d}  review={counts['review']:5d}  drop={counts['dropped']:5d}")


# ── Shared helpers ─────────────────────────────────────────────────────────────

def _summarise_contexts(contexts: List[OriginContext]) -> str:
    out = []
    for c in contexts:
        out.append(f"### {c.origin}")
        out.append(f"  segments: {len(c.labels)}")
        out.append(f"  dominant: {c.dominant}")
        out.append(f"  profile:  {c.profile}")
    return "\n".join(out) + "\n"


def _format_example_record(r: dict, idx: int) -> str:
    lines = [f"### Example {idx}: `{r['kind']}` (confidence {r.get('confidence', 0):.2f}, tier {r.get('tier', '?')})"]
    p = r.get("payload", {})
    if r["kind"] == "agent_person":
        lines.append(f"  name:         {p.get('name')}")
        lines.append(f"  role:         {p.get('role')}")
        lines.append(f"  dedup_group:  {p.get('dedup_group')}")
        lines.append(f"  alt_spellings:{p.get('alt_spellings')}")
    elif r["kind"] == "institution":
        lines.append(f"  name:         {p.get('name')}")
        lines.append(f"  kind:         {p.get('kind')}")
        lines.append(f"  city:         {p.get('city')}")
    elif r["kind"] == "cited_work":
        lines.append(f"  author:       {p.get('author')}")
        lines.append(f"  title_en:     {p.get('title_en')}")
        lines.append(f"  title_sl:     {p.get('title_sl')}")
        lines.append(f"  year:         {p.get('year')}")
        lines.append(f"  project_type: {p.get('project_type')}")
        lines.append(f"  container:    {p.get('container_work_id')}")
    src = r.get("source", {})
    lines.append(f"  origin:       {src.get('origin')}")
    lines.append(f"  seg_idx:      {src.get('segment_idx')}")
    lines.append(f"  retargeted:   {src.get('retargeted_to', '(none)')}")
    return "\n".join(lines)


def _build_preview(
    contexts: List[OriginContext],
    records: List[dict],
) -> str:
    out = ["# Extraction Pattern Preview\n"]
    out.append("## Context Summary\n")
    out.append(_summarise_contexts(contexts))
    out.append("\n## Extracted Records\n")
    for kind in ("agent_person", "institution", "cited_work"):
        kind_records = [r for r in records if r.get("kind") == kind]
        out.append(f"\n### {kind} ({len(kind_records)})\n")
        for i, r in enumerate(kind_records[:20]):
            out.append(_format_example_record(r, i + 1))
            out.append("")
    return "\n".join(out)

# ── Phase C: Replay the live-extraction pending queue ────────────────────────

def replay_pending(args) -> None:
    """Drain data/extraction_pending.jsonl through extract_and_ingest.

    Each pending entry carries the bilingual pair + container_work_id captured
    at confirm time when the smol model was unavailable (or live extraction
    was disabled). We rebuild a CitationSnippet and run the same
    extract_and_ingest → write_to_kg chokepoint the live path uses, so
    cited_in / written_by / published_by edges are wired identically.

    Successful entries (extractor reachable: written>0 OR queued>0 OR
    extracted>0 with errors==0) are removed from the queue. Entries that
    still error (model down again) stay queued for the next replay.
    """
    entries = load_pending()
    if args.replay_limit:
        entries = entries[: args.replay_limit]
        log.info(f"  (--replay-limit: processing first {len(entries)} of the queue)")
    if not entries:
        log.info("No pending extraction entries to replay.")
        return
    log.info(f"Replaying {len(entries)} pending extraction entries …")

    kg = KnowledgeGraph(db_path=args.kg_path) if args.kg_path else KnowledgeGraph()
    nodes_before = kg.G.number_of_nodes()
    edges_before = kg.G.number_of_edges()

    done_keys: set[str] = set()
    total_written = 0
    total_queued = 0
    still_failing = 0

    from translate_core.entity_extraction.extracted_cache import (
        lookup as _extracted_lookup,
        record as _extracted_record,
    )
    from translate_core.citation_collector import (
        group_adjacent_apparatus,
        extract_and_ingest_batch,
    )

    # 1. Drop already-extracted entries (Fix B) before paying for any LLM call.
    skipped_cached = 0
    pending: list[dict] = []
    for e in entries:
        try:
            if _extracted_lookup(e["origin"], int(e.get("seg_idx", 0)),
                              e["src"], e.get("tgt") or ""):
                done_keys.add(e["_key"])
                skipped_cached += 1
                continue
        except Exception as _ce:
            log.warning(f"  cache lookup failed: {_ce} — will extract")
        pending.append(e)
    if skipped_cached:
        log.info(f"  {skipped_cached} already extracted — skipped")

    # 2. Build snippets for the remaining pending entries, paired with their
    #    queue entries so we can drain/keep per entry after the batched call.
    pairs: list[tuple[CitationSnippet, dict]] = []
    for e in pending:
        pairs.append((CitationSnippet(
            text=e["src"],
            origin=e["origin"],
            segment_idx=int(e.get("seg_idx", 0)),
            format=e.get("format", "body"),
            style_hint=detect_style(e["src"]),
            container_work_id=e.get("container_work_id") or None,
            target_text=e.get("tgt") or None,
        ), e))
    entry_by_snip = {id(s): e for s, e in pairs}

    # 3. Group adjacent apparatus so a multi-segment reference is sent to
    #    the model in one Ollama call (Fix C). Groups are capped at 8.
    groups = group_adjacent_apparatus([s for s, _ in pairs])

    if args.dry_run:
        for gi, g in enumerate(groups, 1):
            log.info(f"  [dry-run group {gi}/{len(groups)}] {len(g)} segment(s): "
                     f"{g[0].origin} segs={[s.segment_idx for s in g]}")
        log.info("[dry-run] No KG writes, no queue changes.")
        return

    # 4. Extract each group through the batched chokepoint (one Ollama call
    #    per group → all-or-nothing, so drain/keep maps cleanly per entry).
    for gi, g in enumerate(groups, 1):
        g_entries = [entry_by_snip[id(s)] for s in g]
        try:
            report = extract_and_ingest_batch(g, kg)
        except Exception as ex:
            log.warning(f"  [group {gi}/{len(groups)}] EXCEPTION {ex}")
            still_failing += len(g_entries)
            continue
        if report.errors > 0 and not report.written and not report.queued:
            # Model unavailable for this whole group — leave all its entries in queue.
            still_failing += len(g_entries)
            log.warning(
                f"  [group {gi}/{len(groups)}] {len(g_entries)} segment(s) "
                f"still unavailable (errors={report.errors}) — left in queue"
            )
            continue
        # Reachable (errors == 0, including "ran, found 0 entities"): record
        # every segment in the group into the cache + drain all entries.
        for s in g:
            e = entry_by_snip[id(s)]
            done_keys.add(e["_key"])
            if report.errors == 0:
                try:
                    _extracted_record(
                        e["origin"], int(e.get("seg_idx", 0)),
                        e["src"], e.get("tgt") or "",
                        written=report.written, queued=report.queued,
                    )
                except Exception as _ce:
                    log.warning(f"  cache record failed: {_ce}")
        total_written += report.written
        total_queued += report.queued
        log.info(
            f"  [group {gi}/{len(groups)}] {len(g)} segment(s) "
            f"fmt={g[0].format} written={report.written} queued={report.queued} dropped={report.dropped}"
        )

    if args.dry_run:
        log.info("[dry-run] No KG writes, no queue changes.")
        return

    removed = remove_pending(done_keys) if done_keys else 0
    kg.save()
    log.info(
        f"\nReplay complete: written={total_written} queued={total_queued} "
        f"drained={removed} still_failing={still_failing}"
    )
    log.info(f"  KG nodes: {nodes_before} → {kg.G.number_of_nodes()} "
             f"(+{kg.G.number_of_nodes() - nodes_before})")
    log.info(f"  KG edges: {edges_before} → {kg.G.number_of_edges()} "
             f"(+{kg.G.number_of_edges() - edges_before})")
    if still_failing:
        log.warning(f"  {still_failing} entries remain pending (model still down). Re-run when Ollama is back.")


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="Skip KG writes; only compute and report.")
    parser.add_argument("--preview-patterns", action="store_true",
                        help="Emit data/extraction_pattern_preview.md for review.")
    parser.add_argument("--origin", type=str, default=None,
                        help="Limit to a single TM origin (filename).")
    parser.add_argument("--output-dir", type=Path, default=Path("data"),
                        help="Where to write review / drop / preview files.")
    parser.add_argument("--no-bilingual", action="store_true",
                        help="Skip the bilingual title_sl fill pass.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Fire-test: process only the first N entries of the (filtered) TM.")
    parser.add_argument("--replay-pending", action="store_true",
                        help="Phase C: drain data/extraction_pending.jsonl — re-run live smol "
                             "extraction on segments that failed at confirm time (model was down) "
                             "or were queued while SMOL_LIVE_EXTRACTION was off. Wires cited_in / "
                             "written_by / published_by exactly as the live path. Combine with "
                             "--dry-run to preview without writing.")
    parser.add_argument("--replay-limit", type=int, default=None,
                        help="--replay-pending: process only the first N pending entries.")

    # Two-phase pipeline
    parser.add_argument("--export-segments", action="store_true",
                        help="Phase A: Export segments to JSON for OMP smol agent dispatch.")
    parser.add_argument("--ingest-extractions", action="store_true",
                        help="Phase B: Read smol agent results from data/smol_extractions.json, score, ingest.")
    parser.add_argument("--write", action="store_true",
                        help="Actually write to KG (otherwise dry-run unless --ingest-extractions alone).")
    parser.add_argument("--no-fallback", action="store_true",
                        help="Disable book_extractor regex fallback. Use ONLY smol extractions. "
                             "Recommended when smol coverage is complete.")
    parser.add_argument("--kg-path", type=Path, default=None,
                        help="Write to this KG path instead of data/knowledge.db. Use a fresh "
                             "path (e.g. data/knowledge_smol.db) to build a clean rebuilt graph "
                             "without contaminating the live KG.")
    args = parser.parse_args()

    # Phase C: replay the pending queue — independent of the TM-based phases,
    # short-circuit before any TM loading.
    if args.replay_pending:
        replay_pending(args)
        return
    # Gate: must pick exactly one of export/ingest
    if not args.export_segments and not args.ingest_extractions:
        # Default: export segments (first phase)
        args.export_segments = True
        log.info("[hint] No --export-segments or --ingest-extractions given; defaulting to export.")

    # Explicit gating for ingest phase
    if args.ingest_extractions:
        if args.write:
            args.dry_run = False
        elif not args.dry_run and not args.preview_patterns:
            log.info("[hint] --ingest-extractions without --write — defaulting to --dry-run.")
            args.dry_run = True
    else:
        # Export phase is always dry
        args.dry_run = True

    args.output_dir.mkdir(parents=True, exist_ok=True)

    # ── Load TM and build contexts (shared between both phases) ──
    log.info("[1/5] Loading TMs from data/tm/ …")
    tm = TranslationMemory()
    entries = tm.entries
    log.info(f"      {len(entries)} TM entries total")

    if args.origin:
        entries = [e for e in entries if e.get("origin") == args.origin]
        log.info(f"      filtered to origin={args.origin}: {len(entries)} entries")

    if args.limit:
        entries = entries[: args.limit]
        log.info(f"      [fire-test] limited to first {len(entries)} entries")

    log.info("[2/5] Building per-origin contexts (segment classification, profile derivation) …")
    contexts = build_origin_contexts(entries)
    for c in contexts:
        log.info(f"      origin={c.origin:24s} segments={len(c.labels):6d} dominant={c.dominant}")

    # ── Load attribution (curator + ngram → t_index anchors) ──
    log.info("[3a/5] Loading container attribution (curator + ngram) …")
    anchors = load_curator_anchors(tm_entries=entries)
    anchors += load_ngram_anchors(tm_entries=entries)
    attrib_result = attribute_segments_to_containers(anchors, entries)
    log.info(f"      attributed={len(attrib_result.attributed)} conflicts={len(attrib_result.conflicts)} unanchored={len(attrib_result.unanchored)}")
    if attrib_result.conflicts:
        log.warning(f"      WARNING: {len(attrib_result.conflicts)} attribution conflicts queued for review")

    # ── Build (origin, seg_idx) → t_index lookup for record retargeting ──
    # `entries` is `tm.entries`, already raw_index-sorted per-origin by
    # _build_compat_entries. Enumeration within each origin yields the seg_idx
    # contract used by export records, the curator file, and OMP smol callers.
    from collections import defaultdict as _dd
    _by_origin_seq: dict[str, list[dict]] = _dd(list)
    for _e in entries:
        _origin = _e.get("origin", "")
        if _origin:
            _by_origin_seq[_origin].append(_e)
    entries_by_t_index: dict[tuple[str, int], int] = {
        (origin, seg_idx): _e["t_index"]
        for origin, lst in _by_origin_seq.items()
        for seg_idx, _e in enumerate(lst)
        if "t_index" in _e
    }

    # ── Phase A or B ──
    if args.export_segments:
        export_segments(contexts, attrib_result, entries_by_t_index)
        return

    if args.ingest_extractions:
        entries_by_origin: dict[str, list[dict]] = {
            c.origin: [
                {"source": lbl.src, "target": lbl.tgt, "origin": lbl.origin}
                for lbl in c.labels
            ]
            for c in contexts
        }
        ingest_extractions(
            args, contexts, attrib_result, entries_by_t_index,
            entries_by_origin,
        )
        return


if __name__ == "__main__":
    main()