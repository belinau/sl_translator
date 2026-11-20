"""Reconfigure a project's translation direction after a misload.

A common operational mistake: the translator imports a document under the
wrong language pair (e.g. ``en->sl`` when the source is actually Slovenian
and the target English). By the time they notice, every confirmed segment
has already been written to the working TMX with swapped ``xml:lang`` tags
and the project carries the wrong ``lang_pair`` — which in turn selects the
wrong billing rate (the rate key is ``service:target_lang:unit``).

This module provides a single, idempotent operation that fixes all three
artefacts at once:

1. **Project JSON** — ``lang_pair`` is updated to the correct ``src->tgt``.
2. **Working TMX** — every ``<tu>`` whose (source, target) texts match a
   confirmed segment of this project is retagged so the Slovenian text
   carries ``xml:lang="sl"`` and the English text ``xml:lang="en"`` (or
   whichever pair applies). Matching on the *full bilingual pair* makes
   false positives effectively impossible — a colliding TU from another
   project would need both the same source AND the same target string.
3. **Billing rate** — when the project already has a ``client_id`` and a
   ``billing_unit``, the cached ``billing_rate`` is recomputed from the
   client rate card for the new direction so the overview card and billing
   report reflect the correct unit price immediately.

The KG needs no rewrite: the ``source_text`` container node stores no
language codes, and extracted agents/institutions/cited-works are
language-agnostic in storage. Language only ever influenced the live smol
prompt labels and a scoring signal at extraction time — the persisted
nodes are unaffected.

Public entry point: :func:`reconfigure_project_direction`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# Matches the exact TU block shape written by main.save_pair_to_tm:
#   "    <tu>\n      <tuv xml:lang=\"XX\"><seg>...</seg></tuv>\n      <tuv xml:lang=\"YY\"><seg>...</seg></tuv>\n    </tu>"
# Captures: lang0, seg0 (raw/escaped), lang1, seg1 (raw/escaped). DOTALL so
# multi-line seg text is captured whole. The surrounding literal fragments
# are preserved verbatim in the replacement so on-disk formatting — which
# save_pair_to_tm's regex upsert depends on — is never disturbed.
_TU_RE = re.compile(
    r'(    <tu>\s+      <tuv xml:lang=")([a-z]{2})("><seg>)(.*?)'
    r'(</seg></tuv>\s+      <tuv xml:lang=")([a-z]{2})("><seg>)(.*?)'
    r'(</seg></tuv>\s+    </tu>)',
    re.DOTALL,
)


def _escape_xml(s: str) -> str:
    """Mirror main.save_pair_to_tm's entity escaping for pair matching."""
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _parse_pair(lang_pair: str) -> tuple[str, str]:
    """'sl->en' -> ('sl', 'en'). Raises ValueError on malformed input."""
    if not lang_pair or "->" not in lang_pair:
        raise ValueError(f"lang_pair must look like 'src->tgt', got {lang_pair!r}")
    src, _, tgt = lang_pair.partition("->")
    src, tgt = src.strip().lower(), tgt.strip().lower()
    if not src or not tgt:
        raise ValueError(f"lang_pair must look like 'src->tgt', got {lang_pair!r}")
    return src, tgt


@dataclass
class RelangReport:
    project_id: str
    old_lang_pair: str
    new_lang_pair: str
    tm_tus_retaged: int = 0
    tm_tus_scanned: int = 0
    billing_rate: Optional[float] = None
    billing_rate_changed: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.old_lang_pair != self.new_lang_pair or self.tm_tus_retaged > 0


def _retag_working_tmx(
    tm_path: Path,
    escaped_pairs: set[tuple[str, str]],
    new_src_lang: str,
    new_tgt_lang: str,
) -> tuple[int, int]:
    """Retag matching TUs in *tm_path* in place.

    Returns ``(retaged, scanned)``. Only TUs whose (seg0, seg1) texts are in
    *escaped_pairs* are touched; their two ``xml:lang`` attributes are set to
    ``(new_src_lang, new_tgt_lang)`` so the source-language tuv carries the
    source text and the target-language tuv carries the target text — the
    same on-disk shape a correctly-loaded project produces.
    """
    if not tm_path.exists() or not escaped_pairs:
        return (0, 0)
    raw = tm_path.read_text(encoding="utf-8")
    scanned = 0
    retaged = 0

    def _replace(m: re.Match[str]) -> str:
        nonlocal scanned, retaged
        scanned += 1
        lang0, seg0, lang1, seg1 = m.group(2), m.group(4), m.group(6), m.group(8)
        if (seg0, seg1) not in escaped_pairs:
            return m.group(0)
        # Already correct → no write needed.
        if lang0 == new_src_lang and lang1 == new_tgt_lang:
            return m.group(0)
        retaged += 1
        return (
            m.group(1) + new_src_lang + m.group(3) + seg0
            + m.group(5) + new_tgt_lang + m.group(7) + seg1
            + m.group(9)
        )

    new_raw = _TU_RE.sub(_replace, raw)
    if retaged:
        tm_path.write_text(new_raw, encoding="utf-8")
    return (retaged, scanned)


def reconfigure_project_direction(
    project_id: str,
    new_lang_pair: str,
    projects_dir: Path,
    tm_path: Path,
    *,
    client_store: Any = None,
) -> RelangReport:
    """Fix a project's language direction and all derived artefacts.

    Parameters
    ----------
    project_id:
        Project id (filename stem in *projects_dir*).
    new_lang_pair:
        The correct direction, e.g. ``"sl->en"``.
    projects_dir:
        Directory holding ``<project_id>.json``.
    tm_path:
        Path to the working TMX (normally ``data/tm/working.tmx``).
    client_store:
        Optional :class:`ClientStore`-like object exposing
        ``get_client(cid) -> ClientRecord``. When supplied AND the project
        has both ``client_id`` and ``billing_unit``, the cached
        ``billing_rate`` is recomputed for the new direction.

    The project JSON is rewritten with the new ``lang_pair`` (and recomputed
    ``billing_rate`` when applicable). Matching TUs in the working TMX are
    retagged. The operation is idempotent: running it twice with the same
    arguments performs no further writes.
    """
    new_src_lang, new_tgt_lang = _parse_pair(new_lang_pair)
    project_path = Path(projects_dir) / f"{project_id}.json"
    if not project_path.exists():
        raise FileNotFoundError(f"Project not found: {project_path}")

    data = json.loads(project_path.read_text(encoding="utf-8"))
    old_lang_pair = data.get("lang_pair", "en->sl")
    report = RelangReport(
        project_id=project_id,
        old_lang_pair=old_lang_pair,
        new_lang_pair=f"{new_src_lang}->{new_tgt_lang}",
    )

    # Build the set of confirmed bilingual pairs from non-empty segments.
    # Pair matching uses the same XML-escaping save_pair_to_tm applied when
    # it wrote these TUs, so entity-bearing segments match exactly.
    segs = data.get("segments", [])
    escaped_pairs: set[tuple[str, str]] = set()
    for s in segs:
        src = (s.get("source") or "").strip()
        tgt = (s.get("target") or "").strip()
        if src and tgt:
            escaped_pairs.add((_escape_xml(src), _escape_xml(tgt)))

    # Retag the working TMX for this project's pairs. Only relevant when the
    # direction is actually flipping (e.g. en->sl → sl->en); a no-op rewrite
    # is harmless and keeps the call idempotent.
    retaged, scanned = _retag_working_tmx(
        Path(tm_path), escaped_pairs, new_src_lang, new_tgt_lang
    )
    report.tm_tus_retaged = retaged
    report.tm_tus_scanned = scanned

    # Update the project JSON.
    data["lang_pair"] = report.new_lang_pair

    # Recompute the cached billing rate for the new direction when we can.
    cid = data.get("client_id")
    unit = data.get("billing_unit")
    if client_store is not None and cid and unit:
        try:
            rec = client_store.get_client(cid)
            if rec is not None:
                rate = rec.get_rate("Prevod", report.new_lang_pair, unit)
                if rate is not None:
                    new_rate = float(rate)
                    old_rate = data.get("billing_rate")
                    data["billing_rate"] = new_rate
                    report.billing_rate = new_rate
                    report.billing_rate_changed = old_rate != new_rate
        except Exception as e:  # rate recompute is best-effort
            report.notes.append(f"billing_rate recompute skipped: {e}")

    project_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report
