"""corpus_indexer writes its JSONL views under the HERMES_DATA it runs under (okengine#1078)."""
from __future__ import annotations

import importlib.util
import json
from datetime import date, datetime
from pathlib import Path

import pytest

pytest.importorskip("yaml")

CRON = Path(__file__).resolve().parents[2] / "scripts" / "cron"


def _load():
    spec = importlib.util.spec_from_file_location("corpus_indexer_test", CRON / "corpus_indexer.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_main_writes_under_the_hermes_data_of_the_run_not_of_the_import(tmp_path, monkeypatch,
                                                                         capsys):
    """INDEX_DIR was bound at import: a module imported under one HERMES_DATA wrote its views there
    for every later run, whatever the environment said by then."""
    monkeypatch.setenv("HERMES_DATA", str(tmp_path / "import-time"))
    module = _load()
    vault = tmp_path / "vault"
    page = vault / "wiki" / "entities" / "a" / "alpha.md"
    page.parent.mkdir(parents=True)
    page.write_text("---\ntitle: Alpha\n---\nbody\n", encoding="utf-8")
    monkeypatch.setattr(module, "VAULT", vault)
    run_data = tmp_path / "run-time"
    monkeypatch.setenv("HERMES_DATA", str(run_data))

    assert module.main() == 0
    out = run_data / "state" / "corpus-index"
    assert module.index_dir() == out
    rows = [json.loads(line) for line in (out / "entities.jsonl").read_text().splitlines()]
    assert [row["rel_path"] for row in rows] == ["entities/a/alpha.md"]
    summary = json.loads((out / "index-summary.json").read_text())
    assert summary["by_type"]["entities"]["n_rows"] == 1
    assert not (tmp_path / "import-time").exists(), "wrote under the import-time HERMES_DATA"
    assert "state/corpus-index/entities.jsonl" in capsys.readouterr().out
    assert module.main() == 0, "a daily re-run must reuse the existing index directory"


def test_with_no_declared_namespaces_main_indexes_the_visible_top_level_wiki_dirs(tmp_path,
                                                                                  monkeypatch):
    """The fallback reads the on-disk wiki: dot, underscore and excluded dirs, and plain files, are
    not namespaces."""
    module = _load()
    wiki = tmp_path / "vault" / "wiki"
    for name in ("alpha", ".hidden", "_private", "operational"):
        (wiki / name).mkdir(parents=True)
    (wiki / "README.md").write_text("not a namespace\n", encoding="utf-8")
    monkeypatch.setattr(module, "VAULT", tmp_path / "vault")
    monkeypatch.setattr(module.schema_lib, "knowledge_namespaces", lambda schema: set())

    assert module.indexed_namespaces() == {"alpha": ("wiki/alpha", "alpha.jsonl")}


def test_with_no_declared_namespaces_and_no_wiki_dir_nothing_is_indexed(tmp_path, monkeypatch):
    module = _load()
    monkeypatch.setattr(module, "VAULT", tmp_path / "vault")
    monkeypatch.setattr(module.schema_lib, "knowledge_namespaces", lambda schema: set())

    assert module.indexed_namespaces() == {}


@pytest.mark.parametrize(("text", "expected_fm", "expected_body"), [
    ("no frontmatter here\n", None, "no frontmatter here\n"),
    ("---\ntitle: [unclosed\n---\nbody\n", None, "body\n"),
    ("---\n- a\n- b\n---\nbody\n", None, "body\n"),
    ("---\ntitle: A\n---\nbody\n", {"title": "A"}, "body\n"),
], ids=["absent", "malformed-yaml", "not-a-mapping", "mapping"])
def test_parse_fm_returns_a_mapping_only_for_well_formed_mapping_frontmatter(text, expected_fm,
                                                                             expected_body):
    assert _load().parse_fm(text) == (expected_fm, expected_body)


@pytest.mark.parametrize(("value", "expected"), [
    (date(2026, 10, 25), "2026-10-25"),
    (datetime(2026, 10, 25, 1, 2, 3), "2026-10-25T01:02:03"),
    ({3, 1, 2}, [1, 2, 3]),
    ({"k": [date(2026, 1, 2)]}, {"k": ["2026-01-02"]}),
    (["a", 1, 2.5, True, None], ["a", 1, 2.5, True, None]),
    (b"raw", "b'raw'"),
], ids=["date", "datetime", "sortable-set", "nested", "scalars", "other"])
def test_yaml_safe_makes_frontmatter_json_serializable(value, expected):
    result = _load()._yaml_safe(value)
    assert result == expected
    json.dumps(result)


def test_yaml_safe_keeps_an_unsortable_set_unsorted():
    result = _load()._yaml_safe({1, "a"})
    assert sorted(result, key=str) == [1, "a"]


def test_index_subdir_skips_index_underscore_backup_and_unreadable_pages(tmp_path, monkeypatch):
    module = _load()
    base = tmp_path / "vault" / "wiki" / "entities"
    (base / "a").mkdir(parents=True)
    (base / "a" / "alpha.md").write_text("---\ntitle: Alpha\n---\nbody\n", encoding="utf-8")
    (base / "INDEX.md").write_text("generated\n", encoding="utf-8")
    (base / "_draft.md").write_text("draft\n", encoding="utf-8")
    (base / "old.bak.1").mkdir()
    (base / "old.bak.1" / "beta.md").write_text("backup\n", encoding="utf-8")
    (base / "unreadable.md").mkdir()  # rglob matches it; reading a directory raises OSError
    monkeypatch.setattr(module, "VAULT", tmp_path / "vault")

    rows = module.index_subdir("wiki/entities", "entities")

    assert [row["rel_path"] for row in rows] == ["entities/a/alpha.md"]
    assert rows[0]["frontmatter"] == {"title": "Alpha"}


def test_index_subdir_of_a_missing_namespace_is_empty(tmp_path, monkeypatch):
    module = _load()
    monkeypatch.setattr(module, "VAULT", tmp_path / "vault")

    assert module.index_subdir("wiki/entities", "entities") == []
