"""School lookup for agents at extraction time.

When smol quotes a theorist (agent_person), the extraction pipeline consults this module to
tag the agent's intellectual tradition (school) on the record's ``signals`` so it appears
next to the agent in the extraction output / review queue — and the ingest chokepoint
persists it to ``data/lineage_schools.json`` so V5/V6 reach the concept with no post-hoc hunt.

Schools come from two authoritative sources, matched by the agent's display name:
  1. ``data/lineage_schools.json`` (roster) — keyed by display name; matched via the same
     NFKD + non-alphanumeric→``-`` normalization the V5 roster matcher uses.
  2. ``data/dbpedia_all_matches.json`` — keyed by ``agent:<slug>``; matched by
     slugifying the display name.

Only authoritative matches are returned (never a guess). Unmatched names (partial
extraction, slug leaks, genuinely unknown theorists) return ``None`` so the user
curates them later — but smol has already flagged them in the output as "no school".
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Dict, Optional

log = logging.getLogger(__name__)

ROSTER_PATH = Path("data/lineage_schools.json")
DBPEDIA_PATH = Path("data/dbpedia_all_matches.json")

# Process-wide caches (loaded lazily, rebuilt if the source files change).
_roster: Optional[Dict[str, str]] = None
_roster_mtime: float = -1.0
_roster_by_norm: Dict[str, str] = {}
_dbpedia: Optional[dict] = None
_dbpedia_mtime: float = -1.0


def _norm_name(name: str) -> str:
    """Same normalization the V5 roster matcher uses (visualise_kg.py)."""
    nfkd = unicodedata.normalize("NFKD", (name or "").lower())
    s = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def _load_roster() -> Dict[str, str]:
    global _roster, _roster_mtime, _roster_by_norm
    if not ROSTER_PATH.exists():
        _roster = {}
        _roster_by_norm = {}
        return {}
    mt = ROSTER_PATH.stat().st_mtime
    if _roster is None or mt != _roster_mtime:
        _roster = json.loads(ROSTER_PATH.read_text(encoding="utf-8"))
        _roster_mtime = mt
        _roster_by_norm = {_norm_name(k): v for k, v in _roster.items()}
    return _roster


def _load_dbpedia() -> dict:
    global _dbpedia, _dbpedia_mtime
    if not DBPEDIA_PATH.exists():
        _dbpedia = {}
        return {}
    mt = DBPEDIA_PATH.stat().st_mtime
    if _dbpedia is None or mt != _dbpedia_mtime:
        _dbpedia = json.loads(DBPEDIA_PATH.read_text(encoding="utf-8"))
        _dbpedia_mtime = mt
    return _dbpedia


def reset_caches() -> None:
    """Drop cached rosters (call after editing the source files)."""
    global _roster, _roster_mtime, _roster_by_norm, _dbpedia, _dbpedia_mtime
    _roster = None
    _roster_mtime = -1.0
    _roster_by_norm = {}
    _dbpedia = None
    _dbpedia_mtime = -1.0


def lookup_school(display_name: str) -> Optional[str]:
    """Return the school for an agent's display name, or None if no authoritative match.

    Tries the roster (by normalized display name) first, then DBpedia
    (by ``agent:<slug of name>``). Authoritative only — never guesses.
    """
    name = (display_name or "").strip()
    if not name:
        return None
    _load_roster()  # prime the cache + normalized-name index
    rn = _norm_name(name)
    if rn in _roster_by_norm:
        return _roster_by_norm[rn]
    dbpedia = _load_dbpedia()
    if dbpedia:
        from ._slug import _slugify
        aid = f"agent:{_slugify(name)}"
        m = dbpedia.get(aid)
        if m:
            schools = m.get("schools") or []
            if schools:
                return schools[0]
    return None


def persist_school(display_name: str, school: str) -> bool:
    """Append a theorist→school mapping to data/lineage_schools.json if not already present.

    Called from the ingest chokepoint when an extracted agent carries an
    authoritative ``signals["school"]``. Guarded: skip slug-like / partial
    display names, skip when the key already exists (never overwrite an
    existing mapping with a different school), atomic rewrite. Resets the
    roster cache so the next lookup sees the new entry. Returns True if written.
    """
    name = (display_name or "").strip()
    if not name or not school:
        return False
    # Skip slug-like names (a leaked slug, not a display name) — these are
    # data-quality issues to fix at the source, not via the roster.
    slug = _norm_name(name)
    if not slug or slug.replace("-", "").isdigit() or len(slug) < 3:
        return False
    roster = _load_roster()
    if name in roster:
        return False  # already mapped; never overwrite
    roster[name] = school
    tmp = ROSTER_PATH.with_suffix(ROSTER_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(roster, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(ROSTER_PATH)
    # Refresh the cache so subsequent lookups in this process see the new entry.
    global _roster, _roster_mtime, _roster_by_norm
    _roster = roster
    _roster_mtime = ROSTER_PATH.stat().st_mtime
    _roster_by_norm[_norm_name(name)] = school
    return True
