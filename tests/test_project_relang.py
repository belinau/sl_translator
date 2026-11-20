"""Tests for translate_core.project_relang.reconfigure_project_direction.

Covers the operational "wrong language direction on import" remediation:
the project JSON lang_pair flip, the working-TMX retag of this project's
TUs (and ONLY this project's), rate recompute, and idempotency.
"""
from __future__ import annotations


import json
import pytest

from translate_core.project_relang import reconfigure_project_direction


def _project_json(pid: str, lang_pair: str, segs: list[dict]) -> dict:
    return {
        "id": pid,
        "filename": f"{pid}.docx",
        "lang_pair": lang_pair,
        "saved_at": "2026-11-19T22:33:19",
        "total": len(segs),
        "done": len(segs),
        "segments": segs,
    }


def _tu(src_lang: str, src: str, tgt_lang: str, tgt: str) -> str:
    return (
        '    <tu>\n'
        f'      <tuv xml:lang="{src_lang}"><seg>{src}</seg></tuv>\n'
        f'      <tuv xml:lang="{tgt_lang}"><seg>{tgt}</seg></tuv>\n'
        '    </tu>\n'
    )


@pytest.fixture
def relang_env(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    tm_dir = tmp_path / "tm"
    tm_dir.mkdir()

    # Project loaded as en->sl but actually Slovenian source -> English target.
    segs = [
        {"source": "To je slovenski vir.", "target": "This is a Slovenian source.", "status": "done"},
        {"source": "Druga poved.", "target": "Second sentence.", "status": "done"},
    ]
    pid = "relang-demo"
    (projects / f"{pid}.json").write_text(
        json.dumps(_project_json(pid, "en->sl", segs), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # working.tmx: TU 1+2 belong to the buggy project (en-tuv holds Slovenian,
    # sl-tuv holds English). TU 3 is a genuine en->sl pair from another project
    # and must NOT be touched.
    tmx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<tmx version="1.4">\n'
        '  <header creationtool="ZenTranslator" srclang="en"/>\n'
        '  <body>\n'
        + _tu("en", "To je slovenski vir.", "sl", "This is a Slovenian source.")
        + _tu("en", "Druga poved.", "sl", "Second sentence.")
        + _tu("en", "A genuine English source.", "sl", "Pravi angleški vir.")
        + '  </body>\n'
        '</tmx>\n'
    )
    tm_path = tm_dir / "working.tmx"
    tm_path.write_text(tmx, encoding="utf-8")
    return pid, projects, tm_path


def test_relang_flips_project_pair_and_retags_only_project_tus(relang_env):
    pid, projects, tm_path = relang_env
    report = reconfigure_project_direction(pid, "sl->en", projects, tm_path)

    assert report.old_lang_pair == "en->sl"
    assert report.new_lang_pair == "sl->en"
    assert report.tm_tus_retaged == 2
    assert report.tm_tus_scanned == 3

    data = json.loads((projects / f"{pid}.json").read_text(encoding="utf-8"))
    assert data["lang_pair"] == "sl->en"

    raw = tm_path.read_text(encoding="utf-8")
    # Project TU 1: Slovenian text now under sl, English under en.
    assert '<tuv xml:lang="sl"><seg>To je slovenski vir.</seg></tuv>' in raw
    assert '<tuv xml:lang="en"><seg>This is a Slovenian source.</seg></tuv>' in raw
    # Project TU 2 likewise.
    assert '<tuv xml:lang="sl"><seg>Druga poved.</seg></tuv>' in raw
    assert '<tuv xml:lang="en"><seg>Second sentence.</seg></tuv>' in raw
    # The genuine en->sl TU is untouched.
    assert '<tuv xml:lang="en"><seg>A genuine English source.</seg></tuv>' in raw
    assert '<tuv xml:lang="sl"><seg>Pravi angleški vir.</seg></tuv>' in raw
    assert '<tuv xml:lang="en"><seg>To je slovenski vir.</seg></tuv>' not in raw


def test_relang_is_idempotent(relang_env):
    pid, projects, tm_path = relang_env
    reconfigure_project_direction(pid, "sl->en", projects, tm_path)
    second = reconfigure_project_direction(pid, "sl->en", projects, tm_path)
    assert second.tm_tus_retaged == 0
    assert json.loads((projects / f"{pid}.json").read_text(encoding="utf-8"))["lang_pair"] == "sl->en"


def test_relang_recomputes_billing_rate(relang_env, monkeypatch):
    pid, projects, tm_path = relang_env
    # Give the project a client + unit so the rate recompute path runs.
    data = json.loads((projects / f"{pid}.json").read_text(encoding="utf-8"))
    data["client_id"] = "cid"
    data["billing_unit"] = "stran"
    (projects / f"{pid}.json").write_text(json.dumps(data), encoding="utf-8")

    class _Rec:
        def get_rate(self, service_type, lang_pair, unit):
            assert lang_pair == "sl->en"
            return 28.0

    class _Store:
        def get_client(self, cid):
            return _Rec()

    report = reconfigure_project_direction(
        pid, "sl->en", projects, tm_path, client_store=_Store()
    )
    assert report.billing_rate == 28.0
    assert report.billing_rate_changed is True
    out = json.loads((projects / f"{pid}.json").read_text(encoding="utf-8"))
    assert out["billing_rate"] == 28.0


def test_relang_rejects_malformed_pair(relang_env):
    pid, projects, tm_path = relang_env
    with pytest.raises(ValueError):
        reconfigure_project_direction(pid, "nonsense", projects, tm_path)
