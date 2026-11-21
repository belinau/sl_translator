"""Slovenian term lemmatization for the KG save path.

Problem: Slovenian declined (oblique-case) surface forms were being saved as
distinct ``term:sl:<surface>`` nodes — e.g. ``spoloma`` (instrumental of
``spol``) became its own node instead of folding into ``term:sl:spol`` with
``spoloma`` recorded as a ``variants`` entry. This module normalizes a Slovenian
surface form back to its glossary lemma *before* ``add_term_node`` keys the node
id, so the lemma becomes the id and the surface becomes ``display_form`` / ``variants``
(the shape the ontology §2.1 already intends).

Reliability: this uses ``sl_morph.generate_forms`` (pure-python declension
generator, no NLP dependency) to build a reverse index
``{declined_form: lemma}`` from the glossary's own Slovenian lemmas. It only
normalizes forms that are declined forms of a *known glossary lemma* — the common,
reliable case. Forms not covered (genuinely new terms, or declinated forms of
lemmas the glossary doesn't carry) are returned unchanged so they are still
saved as new term nodes; the existing ``sl_morph`` + glossary declined-form
matching in the keyword index keeps QA lookup working either way.

classla/stanza are NOT used here: the module docstring in ``sl_morph.py``
documents that stanza routinely mis-lemmatises Slovenian declined forms.
"""

from __future__ import annotations

import logging
from typing import Dict, Iterable, Optional

from .sl_morph import generate_forms

log = logging.getLogger(__name__)

# Process-wide reverse index, built lazily from the glossary on first use.
# Maps a declined surface form (lowercased) → its glossary lemma.
_reverse_index: Optional[Dict[str, str]] = None


def build_reverse_index(known_lemmas: Iterable[str]) -> Dict[str, str]:
    """Build {declined_form: lemma} from an iterable of glossary lemmas.

    Each lemma's full declension (``sl_morph.generate_forms``) is generated and
    every declined form maps back to the lemma. The lemma itself is included.
    """
    rev: Dict[str, str] = {}
    for lemma in known_lemmas:
        lemma = (lemma or "").strip().lower()
        if not lemma:
            continue
        rev.setdefault(lemma, lemma)
        try:
            for form in generate_forms(lemma):
                rev.setdefault(form, lemma)
        except Exception as e:  # unusual paradigm / OOV — skip silently
            log.debug("sl_lemma: generate_forms failed for %r: %s", lemma, e)
    return rev


def get_reverse_index() -> Dict[str, str]:
    """Lazily build and cache the reverse index from the live glossary."""
    global _reverse_index
    if _reverse_index is None:
        from .glossary import Glossary
        sl_lemmas = [
            e["target_term"] for e in Glossary().entries
            if e.get("target_lang") == "sl"
        ]
        _reverse_index = build_reverse_index(sl_lemmas)
        log.info("sl_lemma: built reverse index (%d declined forms → %d lemmas)",
                 len(_reverse_index), len(sl_lemmas))
    return _reverse_index


def reset_reverse_index() -> None:
    """Drop the cached index (call after the glossary changes)."""
    global _reverse_index
    _reverse_index = None


def lemmatize_sl(surface: str) -> str:
    """Return the glossary lemma for a Slovenian surface form.

    If ``surface`` is a declined form of a known glossary lemma, return that
    lemma. Otherwise return ``surface`` unchanged (it may be a genuinely new
    term, or a declined form of a lemma the glossary doesn't carry yet — adding
    the lemma to the glossary later and calling ``reset_reverse_index`` will
    start catching it).
    """
    surface = (surface or "").strip().lower()
    if not surface:
        return surface
    idx = get_reverse_index()
    return idx.get(surface, surface)
