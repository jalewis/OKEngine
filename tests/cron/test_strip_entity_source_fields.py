"""strip_entity_source_fields: repair entity pages the entity-backfill lane polluted."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "cron"))
import strip_entity_source_fields as S  # noqa: E402

SRC = ("---\ntype: source\ntitle: Acme raises\nurl: https://news.example/a\npublisher: Example News\n"
       "source_feed: Example Feed\npublished: '2026-11-14'\n---\nAcme Widgets raised funds.\n")
POLLUTED = ("---\nid: entities:acme\ntype: vendor\nname: Acme Widgets\naliases:\n- Acme\n"
            "sources:\n- sources/2026/11/14/acme\nurl: https://news.example/a\n"
            "publisher: Example News\nsource_feed: Example Feed\nsource_kind: news\n"
            "tags:\n- vendor\nlast_updated: '2026-11-14T00:00:00Z'\n---\n# Acme Widgets\n\nBody stays.\n")


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "wiki" / "entities" / "a" / "c").mkdir(parents=True)
    (tmp_path / "wiki" / "sources" / "2026" / "11" / "14").mkdir(parents=True)
    (tmp_path / "wiki" / "sources" / "2026" / "11" / "14" / "acme.md").write_text(SRC)
    return tmp_path


def _page(vault, name="acme.md"):
    return vault / "wiki" / "entities" / "a" / "c" / name


def test_dry_run_reports_and_writes_nothing(vault):
    _page(vault).write_text(POLLUTED)
    report = S.run(vault)
    assert report["changed"] == 1 and report["applied"] is False
    assert _page(vault).read_text() == POLLUTED
    assert report["keys"] == {"publisher": 1, "source_feed": 1, "source_kind": 1, "url": 1}
    assert report["examples"][0]["page"] == "entities/a/c/acme.md"


def test_apply_removes_only_the_leaked_keys_and_keeps_everything_else_byte_for_byte(vault):
    _page(vault).write_text(POLLUTED)
    S.run(vault, apply=True)
    after = _page(vault).read_text()
    head, body = after.split("\n---\n", 1)
    assert yaml.safe_load(head.removeprefix("---\n")) == {
        "id": "entities:acme", "type": "vendor", "name": "Acme Widgets", "aliases": ["Acme"],
        "sources": ["sources/2026/11/14/acme"], "tags": ["vendor"],
        "last_updated": "2026-11-14T00:00:00Z"}
    assert body == "# Acme Widgets\n\nBody stays.\n"
    assert "aliases:\n- Acme\n" in after and "sources:\n- sources/2026/11/14/acme\n" in after


def test_a_second_run_changes_nothing(vault):
    _page(vault).write_text(POLLUTED)
    S.run(vault, apply=True)
    once = _page(vault).read_text()
    assert S.run(vault, apply=True)["changed"] == 0 and _page(vault).read_text() == once


def test_an_entitys_own_homepage_survives(vault):
    page = POLLUTED.replace("url: https://news.example/a", "url: https://acme.example/")
    _page(vault).write_text(page)
    S.run(vault, apply=True)
    assert "url: https://acme.example/" in _page(vault).read_text()


def test_block_valued_keys_are_removed_with_their_continuation_lines(vault):
    page = POLLUTED.replace(
        "source_kind: news",
        "raw:\n- raw/x.md\n- raw/y.md\ncontent_hash: >\n  sha256:abc\n  def\ncapture_object:\n  - o/1")
    _page(vault).write_text(page)
    S.run(vault, apply=True)
    after = _page(vault).read_text()
    assert not {"raw/x.md", "raw/y.md", "sha256:abc", "o/1", "raw:", "capture_object"} & set(after.split())
    assert "tags:\n- vendor" in after and "last_updated:" in after


def test_a_copy_key_with_a_list_value_is_removed_only_when_a_cited_source_has_it(vault):
    (vault / "wiki" / "sources" / "2026" / "11" / "14" / "acme.md").write_text(
        SRC.replace("source_feed", "authors:\n- A. Writer\nsource_feed"))
    page = POLLUTED.replace("source_kind: news", "authors:\n- A. Writer")
    _page(vault).write_text(page)
    S.run(vault, apply=True)
    assert "Writer" not in _page(vault).read_text()
    _page(vault).write_text(page.replace("A. Writer", "Someone Else"))
    S.run(vault, apply=True)
    assert "Someone Else" in _page(vault).read_text()


@pytest.mark.parametrize("text", [
    "no frontmatter at all\n",
    "---\n: : [bad yaml\n---\nbody\n",
    "---\n- a\n- list\n---\nbody\n",
    "---\ntype: source\nsource_feed: x\n---\nbody\n",
    "---\ntype: vendor\nstatus: tombstoned\nsource_feed: x\n---\nbody\n",
])
def test_pages_that_are_not_live_entities_are_never_touched(vault, text):
    _page(vault).write_text(text)
    assert S.run(vault, apply=True)["changed"] == 0 and _page(vault).read_text() == text


def test_a_clean_page_and_an_index_are_left_alone(vault):
    clean = "---\ntype: vendor\nname: Acme\n---\nbody\n"
    _page(vault).write_text(clean)
    (vault / "wiki" / "entities" / "a" / "INDEX.md").write_text(POLLUTED)
    report = S.run(vault, apply=True)
    assert report["changed"] == 0 and report["pages"] == 1


def test_a_rewrite_that_would_not_verify_is_left_untouched_and_counted(vault, monkeypatch):
    _page(vault).write_text(POLLUTED)
    monkeypatch.setattr(S, "_without_keys", lambda head, drop: head.replace("name: Acme Widgets", "name: X"))
    report = S.run(vault, apply=True)
    assert report["mismatch"] == 1 and report["changed"] == 0 and _page(vault).read_text() == POLLUTED
    monkeypatch.setattr(S, "_without_keys", lambda head, drop: ": : [bad")
    assert S.run(vault, apply=True)["mismatch"] == 1


def test_a_missing_or_malformed_cited_source_just_means_no_copy_evidence(vault):
    page = POLLUTED.replace("sources/2026/11/14/acme", "sources/2026/11/14/gone")
    _page(vault).write_text(page)
    (vault / "wiki" / "sources" / "2026" / "11" / "14" / "bad.md").write_text("---\n: [x\n---\nb\n")
    (vault / "wiki" / "sources" / "2026" / "11" / "14" / "plain.md").write_text("no frontmatter")
    for ref in ("sources/2026/11/14/bad", "sources/2026/11/14/plain", "sources:url-abc",
                "concepts/x", "sources/2026/11/14/gone.md"):
        found = S._cited_sources(vault / "wiki", {"sources": [ref]})
        assert found == []
    S.run(vault, apply=True)
    after = _page(vault).read_text()
    # labels leak regardless; url/publisher are kept without a source proving they were copied
    assert "source_feed" not in after and "url: https://news.example/a" in after


def test_an_unreadable_page_is_counted_not_fatal(vault):
    _page(vault).write_bytes(b"---\n\xff\xfe\n---\n")
    assert S.run(vault)["unreadable"] == 1


def test_file_mode_is_preserved_and_no_temp_file_is_left(vault):
    _page(vault).write_text(POLLUTED)
    os.chmod(_page(vault), 0o640)
    S.run(vault, apply=True)
    assert (_page(vault).stat().st_mode & 0o7777) == 0o640
    assert [p.name for p in _page(vault).parent.iterdir()] == ["acme.md"]


def test_a_failed_write_leaves_the_page_and_no_temp_file(vault, monkeypatch):
    _page(vault).write_text(POLLUTED)
    monkeypatch.setattr(S.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        S.run(vault, apply=True)
    assert _page(vault).read_text() == POLLUTED
    assert [p.name for p in _page(vault).parent.iterdir()] == ["acme.md"]


def test_cli_defaults_to_dry_run_and_reports_json(vault, capsys):
    _page(vault).write_text(POLLUTED)
    assert S.main(["--vault", str(vault)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["changed"] == 1 and report["applied"] is False
    assert _page(vault).read_text() == POLLUTED
    assert S.main(["--vault", str(vault), "--apply"]) == 0
    assert "source_feed" not in _page(vault).read_text()


def test_cli_refuses_a_directory_that_is_not_a_vault(tmp_path, capsys):
    assert S.main(["--vault", str(tmp_path)]) == 2
    assert "no wiki/entities" in capsys.readouterr().err


def test_cli_exits_nonzero_when_a_page_failed_verification(vault, monkeypatch, capsys):
    _page(vault).write_text(POLLUTED)
    monkeypatch.setattr(S, "_without_keys", lambda head, drop: ": : [bad")
    assert S.main(["--vault", str(vault), "--apply"]) == 1


def test_default_vault_comes_from_wiki_path(vault, monkeypatch, capsys):
    monkeypatch.setenv("WIKI_PATH", str(vault))
    _page(vault).write_text(POLLUTED)
    assert S.main([]) == 0 and json.loads(capsys.readouterr().out)["vault"] == str(vault)


def test_the_report_lists_at_most_a_few_examples_but_counts_every_page(vault):
    for n in range(8):
        (vault / "wiki" / "entities" / "a" / "c" / f"acme-{n}.md").write_text(POLLUTED)
    report = S.run(vault, max_examples=3)
    assert report["changed"] == 8 and len(report["examples"]) == 3


def test_a_cited_source_that_is_not_utf8_is_ignored_not_fatal(vault):
    (vault / "wiki" / "sources" / "2026" / "11" / "14" / "acme.md").write_bytes(b"---\nurl: \xff\n---\n")
    _page(vault).write_text(POLLUTED)
    report = S.run(vault, apply=True)
    assert report["changed"] == 1 and "source_feed" not in _page(vault).read_text()


def test_the_repair_removes_a_copied_relevance_verdict(vault):
    _page(vault).write_text(POLLUTED.replace("source_kind: news", "off_scope: true\nscope_reason: >\n  out-of-scope terms\n  ['news']"))
    S.run(vault, apply=True)
    after = _page(vault).read_text()
    assert "off_scope" not in after and "scope_reason" not in after and "out-of-scope" not in after
