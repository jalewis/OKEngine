"""okengine#1163: restore_self_superseded repairs pages whose lifecycle fields name themselves.

Measured on live vaults: 117 tombstones superseded by themselves (the subject unreachable, no live
copy anywhere) and live pages carrying a loser's retirement fields, both from the pre-okengine#663
partition-dup merge. The repair restores a hidden subject, clears self-pointing debris, and only
REPORTS what records a decision: a live twin (dedup's job), a superseded record naming itself (the
producing lane's job) and a retirement nobody finished (curation).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts" / "cron"


def _load():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("restore_self_superseded",
                                                  SCRIPTS / "restore_self_superseded.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod():
    return _load()


def _page(vault: Path, key: str, fm: str, body: str = "Body text.") -> Path:
    path = vault / "wiki" / (key + ".md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{fm.strip()}\n---\n\n{body}\n", encoding="utf-8")
    return path


def _fm(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "wiki").mkdir()
    return tmp_path


HIDDEN = """
type: concept
id: concepts:topic
status: tombstoned
superseded_by: concepts:topic
redirect_to: concepts/t/o/topic
tombstone_reason: 'partition-dup: flat copy superseded by sharded canonical'
review_status: dropped-tombstoned
review_checked_at: '2026-08-31T02:47:24Z'
aliases: [topic alias]
"""


def test_a_hidden_subject_is_restored_live_and_flagged_for_review(mod, vault):
    page = _page(vault, "concepts/t/o/topic", HIDDEN, body="Seventeen hundred words of analysis.")
    assert mod.main(["--root", str(vault), "--apply"]) == 0
    fm = _fm(page)
    for gone in ("status", "superseded_by", "redirect_to", "tombstone_reason",
                 "review_status", "review_checked_at"):
        assert gone not in fm, f"{gone} must not survive a restore"
    assert fm["needs_review"] is True, "whoever retired it believed a canonical copy existed"
    assert fm["aliases"] == ["topic alias"] and fm["id"] == "concepts:topic"
    assert "Seventeen hundred words of analysis." in page.read_text(encoding="utf-8")


def test_a_review_status_that_is_not_the_retirement_stamp_is_kept(mod):
    new_fm, note = mod.repair("c/x", {"status": "tombstoned", "superseded_by": "c/x",
                                      "review_status": "auto-verified",
                                      "review_checked_at": "t"}, live_twin=False)
    assert note.startswith("restored:")
    assert (new_fm["review_status"], new_fm["review_checked_at"]) == ("auto-verified", "t")


def test_a_hidden_subject_with_a_live_twin_is_left_to_dedup(mod, vault):
    tomb = _page(vault, "concepts/t/o/topic", HIDDEN)
    _page(vault, "concepts/topic", "type: concept\nstatus: draft")
    before = tomb.read_text(encoding="utf-8")
    assert mod.main(["--root", str(vault), "--apply"]) == 0
    assert tomb.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(("fm", "expected"), [
    # self-pointing debris on a live page: cleared
    ({"status": "scored", "superseded_by": "sources/x", "redirect_to": "sources/x",
      "tombstone_reason": "same-story duplicate of sources/x"},
     ({"status": "scored"}, "cleared: redirect_to, superseded_by, tombstone_reason")),
    ({"status": "draft", "id": "sources:x", "superseded_by": "sources:x"},
     ({"status": "draft", "id": "sources:x"}, "cleared: superseded_by")),
    # an unfinished retirement records an intent: reported, never changed
    ({"status": "needs_review", "superseded_by": "sources/y", "tombstone_reason": "typo"},
     (None, "reported: unfinished retirement (superseded_by, tombstone_reason → sources/y)")),
    ({"status": "active", "tombstone_reason": "invalid placeholder"},
     (None, "reported: unfinished retirement (tombstone_reason)")),
    # a record superseded by itself: the producing lane decides
    ({"status": "superseded", "superseded_by": "sources/x"},
     (None, "reported: `superseded` record names itself as successor (lane decision)")),
    # legitimate shapes and placeholders: untouched, unreported
    ({"status": "superseded", "superseded_by": "sources/newer"}, (None, "")),
    ({"status": "tombstoned", "superseded_by": "sources/other"}, (None, "")),
    ({"status": "active", "superseded_by": "", "redirect_to": None, "tombstone_reason": None},
     (None, "")),
])
def test_repair_decides_each_lifecycle_shape(mod, fm, expected):
    assert mod.repair("sources/x", fm, live_twin=False) == expected


def test_dry_run_reports_and_writes_nothing(mod, vault, capsys):
    tomb = _page(vault, "concepts/t/o/topic", HIDDEN)
    stray = _page(vault, "sources/a", "status: scored\nsuperseded_by: sources/a")
    unfinished = _page(vault, "entities/r/o/royal", "superseded_by: entities/r/o/royal-x\n"
                                                    "tombstone_reason: duplicate")
    legit = _page(vault, "assessments/x/old", "status: superseded\nsuperseded_by: assessments/x/new")
    before = {p: p.read_text(encoding="utf-8") for p in (tomb, stray, unfinished, legit)}
    assert mod.main(["--root", str(vault)]) == 0
    out = capsys.readouterr().out
    assert all(p.read_text(encoding="utf-8") == text for p, text in before.items())
    assert "concepts/t/o/topic: restored: tombstone superseded by itself" in out
    assert "sources/a: cleared: superseded_by" in out
    assert "entities/r/o/royal: reported: unfinished retirement" in out
    assert "assessments/x/old" not in out, "a legitimate successor is neither written nor reported"
    summary = [line for line in out.splitlines() if line.startswith("restore-self-superseded:")]
    assert summary == ["restore-self-superseded: DRY-RUN — 2 page(s) to write "
                       "(1 hidden subject(s) restored), 0 blocked, 1 reported"]
    assert json.loads(out.strip().splitlines()[-1]) == {"wakeAgent": False}


def test_namespace_limits_the_scan_and_meta_pages_are_skipped(mod, vault, capsys):
    _page(vault, "concepts/t/o/topic", HIDDEN)
    other = _page(vault, "sources/a", "status: scored\nsuperseded_by: sources/a")
    _page(vault, "concepts/INDEX", "status: tombstoned\nsuperseded_by: concepts/INDEX")
    _page(vault, "_review/x", "status: tombstoned\nsuperseded_by: _review/x")
    (vault / "wiki" / "concepts" / "broken.md").write_text("no frontmatter\n", encoding="utf-8")
    (vault / "wiki" / "concepts" / "badyaml.md").write_text("---\n: [\n---\nx\n", encoding="utf-8")
    (vault / "wiki" / "concepts" / "list.md").write_text("---\n- a\n---\nx\n", encoding="utf-8")
    before = other.read_text(encoding="utf-8")
    assert mod.main(["--root", str(vault), "--namespace", "concepts", "--apply"]) == 0
    out = capsys.readouterr().out
    assert other.read_text(encoding="utf-8") == before, "--namespace must limit the repair"
    assert "INDEX" not in out and "_review" not in out
    assert "1 page(s) written (1 hidden subject(s) restored)" in out


def test_a_page_changed_after_the_scan_is_never_overwritten(mod, vault, capsys, monkeypatch):
    tomb = _page(vault, "concepts/t/o/topic", HIDDEN)
    other = _page(vault, "concepts/o/t/other", HIDDEN.replace("topic", "other"))
    real_plan = mod.plan

    def plan_then_concurrent_write(root, namespace):
        writes, report = real_plan(root, namespace)
        tomb.write_text(tomb.read_text(encoding="utf-8") + "\nA concurrent edit.\n", encoding="utf-8")
        return writes, report
    monkeypatch.setattr(mod, "plan", plan_then_concurrent_write)
    assert mod.main(["--root", str(vault), "--apply"]) == 1
    assert tomb.read_text(encoding="utf-8").endswith("A concurrent edit.\n")
    assert _fm(tomb)["status"] == "tombstoned"
    assert "status" not in _fm(other), "the unchanged page is still repaired"
    assert "1 changed during the run and left alone" in capsys.readouterr().out


def test_unreadable_pages_are_skipped(mod, vault):
    bad = vault / "wiki" / "concepts" / "bin.md"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"---\nstatus: tombstoned\n---\n\xff\xfe")
    writes, report = mod.plan(vault, None)
    assert (writes, report) == ({}, [])


def test_a_vault_without_wiki_is_refused(mod, tmp_path, capsys):
    assert mod.main(["--root", str(tmp_path)]) == 1
    assert "no wiki/" in capsys.readouterr().out


def test_render_keeps_the_body_verbatim(mod):
    assert mod._render({"a": 1}, "\nbody\n") == "---\na: 1\n---\n\nbody\n"


def test_current_is_none_for_a_missing_page(mod, tmp_path):
    assert mod._current(tmp_path / "missing.md") is None
    assert mod._digest(None) is None
