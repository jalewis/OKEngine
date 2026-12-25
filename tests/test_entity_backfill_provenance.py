"""Entity-backfill must not copy a source's document fields onto an entity, nor write an entity
its selected source never names.

Seen on a live vault (2026-11-15): after an operator rewrote a home-company page clean, the lane
processed a new source about that company and, within twelve minutes, put the source's `publisher`,
`source_channel`, `source_kind`, `language`, `published`, `fetched`, `content_state`, `reliability`,
`credibility` and `watch_lane` back on the entity. Eight of the twelve sources behind writes to
that page never mentioned the company; the lane's own receipts said so.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

from okengine.entity_grounding import entity_names, page_frontmatter

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "okengine-mcp" / "write_server.py"
SOURCE_REL = "2026/11/14/press-release.md"


def _load(tmp_path, monkeypatch):
    (tmp_path / "wiki" / "entities" / "c").mkdir(parents=True)
    (tmp_path / "schema.yaml").write_text(
        "types: {}\npartitioning: {namespaces: {entities: {}, concepts: {}}}\n")
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    name = "write_server_entity_provenance"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_safe", lambda p: tmp_path / "wiki" / str(p).removeprefix("wiki/"))
    monkeypatch.setattr(module, "_governing", lambda _p: {"types": {"vendor": {}, "publisher": {}}})
    monkeypatch.setattr(module.schema_lib, "canonical_types", lambda s: set(s.get("types", {})))
    monkeypatch.setattr(module, "_type_namespace_reject", lambda *_: None)
    return module


SOURCE_FM = {
    "type": "source", "title": "Acme Widgets raises $5M", "url": "https://news.example/acme",
    "publisher": "Example News", "source_feed": "Example Feed", "source_channel": "feed",
    "source_kind": "news", "language": "en", "published": "2026-11-14", "fetched": "2026-11-14",
    "content_state": "captured", "reliability": "B", "credibility": 3, "watch_lane": "market",
}


def _select(tmp_path, monkeypatch, body="Acme Widgets announced funding today.", fm=SOURCE_FM,
            rel=SOURCE_REL, entry=None):
    """Write one source page and a manifest selecting it, as the entity-backfill runner does."""
    page = tmp_path / "wiki" / "sources" / rel
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("---\n" + yaml.safe_dump(fm) + "---\n" + body + "\n")
    manifest = tmp_path / "selection.json"
    manifest.write_text(json.dumps({"api": 1, "selected": [entry or f"{rel}|sha256:abc"]}))
    monkeypatch.setenv("OKENGINE_SELECTION_MANIFEST", str(manifest))
    return page


def _payload(**extra):
    fm = {"type": "vendor", "name": "Acme Widgets"}
    fm.update(extra)
    return yaml.safe_dump(fm)


def _run(m, payload, path="entities/c/acme-widgets.md"):
    value, error = m._entity_backfill_frontmatter(path, payload)
    return (yaml.safe_load(value) if value else None), error


def test_source_labels_copied_onto_an_entity_are_dropped(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch)
    fm, error = _run(m, _payload(source_feed="Example Feed", source_kind="news",
                                 source_channel="operator", content_state="captured",
                                 raw=["raw/x.md"], content_hash="sha256:1", capture_object="o/1"))
    assert error is None
    leaked = set(fm) & {"source_feed", "source_kind", "source_channel", "content_state", "raw",
                        "content_hash", "capture_object"}
    assert not leaked, f"source labels survived on the entity: {sorted(leaked)}"
    assert fm["name"] == "Acme Widgets"


def test_labels_are_dropped_even_when_the_value_was_altered(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch)
    fm, error = _run(m, _payload(source_kind="vendor-announcement", source_feed="Acme"))
    assert error is None and "source_kind" not in fm and "source_feed" not in fm


def test_fields_equal_to_the_selected_sources_are_dropped(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch)
    fm, error = _run(m, _payload(**{k: SOURCE_FM[k] for k in (
        "url", "publisher", "language", "published", "fetched", "reliability", "credibility",
        "watch_lane")}))
    assert error is None
    assert not set(fm) & {"url", "publisher", "language", "published", "fetched", "reliability",
                          "credibility", "watch_lane"}, f"copied fields survived: {fm}"


def test_an_entitys_own_homepage_and_publisher_are_kept(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch)
    fm, error = _run(m, _payload(url="https://acme.example/", publisher="Acme Widgets"))
    assert error is None
    assert fm["url"] == "https://acme.example/" and fm["publisher"] == "Acme Widgets"


def test_a_source_that_does_not_name_the_entity_is_refused_as_skipped(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch, body="A story about fonts and playing cards.",
            fm={"type": "source", "title": "Show HN: fonts"})
    fm, error = _run(m, _payload())
    assert fm is None and error.startswith("rejected:")
    assert "skipped" in error and "do not retry" in error


def test_every_name_the_entity_answers_to_grounds_it(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch, body="The AW platform shipped. Acme Widgets Inc. said so.")
    for payload in (_payload(name="Acme Widgets Corporation"),   # corporate suffix stripped
                    _payload(name="Different Name", aliases=["AW platform"]),
                    _payload(name="Different Name", title="Acme Widgets")):
        fm, error = _run(m, payload)
        assert error is None, f"{payload!r} was refused: {error}"
    # a name only the slug carries
    fm, error = _run(m, yaml.safe_dump({"type": "vendor"}), path="entities/c/acme-widgets.md")
    assert error is None


def test_the_page_already_on_disk_supplies_its_names(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    (tmp_path / "wiki" / "entities" / "c" / "acme.md").write_text(
        "---\ntype: vendor\nname: Acme Widgets\naliases: [Acme]\n---\nbody\n")
    _select(tmp_path, monkeypatch, body="Acme Widgets announced funding today.")
    fm, error = _run(m, _payload(name="Completely Other", aliases=["x"]), path="entities/c/acme.md")
    assert error is None, error


def test_a_name_must_match_whole_words(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch, body="The coldharbor lighting was replaced.")
    fm, error = _run(m, _payload(name="Harbor Light"), path="entities/c/harbor-light.md")
    assert fm is None and "skipped" in error


def test_two_name_words_apart_do_not_ground_a_two_word_entity(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch, body="The harbor was dark until the light came on.")
    fm, error = _run(m, _payload(name="Harbor Light"), path="entities/c/harbor-light.md")
    assert fm is None and "skipped" in error


@pytest.mark.parametrize("setup", ["missing", "malformed", "not-a-mapping", "empty-selection",
                                   "source-gone"])
def test_an_unreadable_selection_changes_nothing(tmp_path, monkeypatch, setup):
    m = _load(tmp_path, monkeypatch)
    manifest = tmp_path / "selection.json"
    monkeypatch.setenv("OKENGINE_SELECTION_MANIFEST", str(manifest))
    if setup == "malformed":
        manifest.write_text("{not json")
    elif setup == "not-a-mapping":
        manifest.write_text("[1, 2]")
    elif setup == "empty-selection":
        manifest.write_text(json.dumps({"selected": []}))
    elif setup == "source-gone":
        manifest.write_text(json.dumps({"selected": ["2026/01/01/gone.md|sha256:1"]}))
    fm, error = _run(m, _payload(source_feed="Example Feed"))
    # cannot verify => never refuse; the unconditional label strip still applies
    assert error is None and fm["name"] == "Acme Widgets" and "source_feed" not in fm


def test_a_manifest_entry_cannot_reach_outside_the_sources_tree(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    (tmp_path / "wiki" / "secret.md").write_text("Acme Widgets is mentioned here.\n")
    manifest = tmp_path / "selection.json"
    manifest.write_text(json.dumps({"selected": ["../secret.md|sha256:1", 7, None]}))
    monkeypatch.setenv("OKENGINE_SELECTION_MANIFEST", str(manifest))
    assert m._selected_entity_sources() == []


def test_a_source_without_valid_frontmatter_still_grounds_by_text(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    page = tmp_path / "wiki" / "sources" / SOURCE_REL
    page.parent.mkdir(parents=True)
    page.write_text("no frontmatter, but Acme Widgets is named here\n")
    manifest = tmp_path / "selection.json"
    manifest.write_text(json.dumps({"selected": [SOURCE_REL]}))   # a bare path, no revision suffix
    monkeypatch.setenv("OKENGINE_SELECTION_MANIFEST", str(manifest))
    assert m._entity_backfill_frontmatter("entities/c/acme-widgets.md", _payload())[1] is None
    page.write_text("---\n: : bad: [yaml\n---\nAcme Widgets again\n")
    selected = m._selected_entity_sources()
    assert len(selected) == 1 and selected[0][0] == {}


def test_a_short_name_never_grounds_by_accident(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    assert entity_names({"name": "AB"}, "entities/c/zz.md") == set()
    assert m._entity_grounding_reject({"name": "AB"}, "entities/c/zz.md",
                                      [({}, "text")]) is None


def test_an_existing_page_that_is_not_utf8_supplies_no_names_instead_of_crashing(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    (tmp_path / "wiki" / "entities" / "c" / "acme-widgets.md").write_bytes(b"---\nname: \xff\xfe\n---\n")
    _select(tmp_path, monkeypatch)
    fm, error = _run(m, _payload())
    assert error is None and fm["name"] == "Acme Widgets"


# --- grounding: each name source must be able to ground the entity ON ITS OWN. The slug is made
# unrelated to every source below, so a pass proves the branch under test, not the slug fallback.
UNRELATED = "entities/c/zz-9.md"


def _grounds(m, tmp_path, monkeypatch, payload, body="Acme Widgets announced funding today.",
             path=UNRELATED, page=None):
    if page:
        (tmp_path / "wiki" / path).write_text(page)
    _select(tmp_path, monkeypatch, body=body, fm={"type": "source", "title": "Quarterly notes"})
    return _run(m, payload, path=path)


@pytest.mark.parametrize("payload", [
    {"type": "vendor", "name": "Acme Widgets"},
    {"type": "vendor", "title": "Acme Widgets"},
    {"type": "vendor", "name": "Other", "aliases": ["Acme Widgets"]},
    {"type": "vendor", "name": "Other", "aliases": ["Nope", "Acme Widgets"]},
])
def test_the_payloads_name_title_or_aliases_each_ground_the_entity_alone(tmp_path, monkeypatch, payload):
    m = _load(tmp_path, monkeypatch)
    fm, error = _grounds(m, tmp_path, monkeypatch, yaml.safe_dump(payload))
    assert error is None, error


def test_the_page_on_disk_alone_can_ground_the_entity(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    fm, error = _grounds(m, tmp_path, monkeypatch, _payload(name="Other"),
                         page="---\ntype: vendor\nname: Acme Widgets\n---\nx\n")
    assert error is None, error
    fm, error = _run(m, _payload(name="Other"), path="entities/c/qq-7.md")   # no such page: refused
    assert fm is None and "skipped" in error


def test_an_unresolvable_target_path_still_grounds_by_the_payload(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "_safe", lambda _p: None)
    _select(tmp_path, monkeypatch, fm={"type": "source", "title": "Quarterly notes"})
    assert _run(m, _payload(), path=UNRELATED)[1] is None
    assert entity_names({"name": "Acme Widgets"}, UNRELATED) == {"acme widgets", "zz 9"}


@pytest.mark.parametrize("name, body, grounded", [
    ("Acme Inc", "Acme shipped a thing.", True),                    # two words: the suffix is stripped
    ("Acme Corp Inc", "Acme shipped a thing.", True),               # both suffixes, one at a time
    ("Acme Widgets Inc", "Acme Widgets shipped.", True),
    ("Acme Widgets Inc", "Acme Gadgets shipped.", False),           # stripping removes exactly one word
    ("Zed Acme Inc", "Zed Acme shipped.", True),                    # the LAST word is the suffix
    ("Company", "Company news.", True),                             # a lone suffix word is itself
    ("IBM", "IBM reported.", True),                                 # three characters is long enough
    ("AB", "AB reported.", False),                                  # two is not
])
def test_corporate_suffixes_and_length_bounds(tmp_path, monkeypatch, name, body, grounded):
    m = _load(tmp_path, monkeypatch)
    fm, error = _grounds(m, tmp_path, monkeypatch, _payload(name=name), body=body)
    assert (error is None) is grounded, (name, error)


def test_the_refusal_names_the_longest_name_the_entity_answers_to(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    fm, error = _grounds(m, tmp_path, monkeypatch, _payload(name="Zorp Dynamics", aliases=["Zorp"]),
                         body="Nothing relevant.")
    assert fm is None and "'zorp dynamics'" in error


def test_one_unreadable_selected_source_does_not_hide_the_ones_after_it(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    good = tmp_path / "wiki" / "sources" / SOURCE_REL
    good.parent.mkdir(parents=True)
    good.write_text("Acme Widgets is named here.\n")
    manifest = tmp_path / "selection.json"
    manifest.write_text(json.dumps({"selected": ["../outside.md|sha256:1", "2026/01/01/gone.md", SOURCE_REL]}))
    monkeypatch.setenv("OKENGINE_SELECTION_MANIFEST", str(manifest))
    found = m._selected_entity_sources()
    assert len(found) == 1 and "Acme Widgets" in found[0][1]


def test_page_frontmatter_is_empty_for_no_page_a_directory_or_unreadable_bytes(tmp_path):
    assert page_frontmatter(None) == {} and page_frontmatter(tmp_path) == {}
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"---\nname: \xff\n---\n")
    assert page_frontmatter(bad) == {}
    good = tmp_path / "good.md"
    good.write_text("---\nname: Acme\n---\nbody\n")
    assert page_frontmatter(good) == {"name": "Acme"}


# --- v0.15.25: ground on what the source says, and treat the relevance verdict as a source label.

def test_a_tag_naming_the_entity_does_not_ground_it(tmp_path, monkeypatch):
    """A tag on a competitor's page (`acme-widgets-competitor`) used to ground the entity it names."""
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch, body="Example Rival manages renewals.",
            fm={"type": "source", "title": "Example Rival | renewals", "tags": ["acme-widgets-competitor"],
                "publisher": "Acme Widgets watchlist"})
    fm, error = _run(m, _payload(), path=UNRELATED)
    assert fm is None and "skipped" in error


@pytest.mark.parametrize("where", ["title", "body"])
def test_the_title_or_the_body_grounds_the_entity(tmp_path, monkeypatch, where):
    m = _load(tmp_path, monkeypatch)
    fm_src = {"type": "source", "title": "Acme Widgets raises $5M" if where == "title" else "Funding news"}
    body = "Acme Widgets closed a round." if where == "body" else "A round closed."
    _select(tmp_path, monkeypatch, body=body, fm=fm_src)
    assert _run(m, _payload(), path=UNRELATED)[1] is None


def test_searchable_text_is_title_plus_body_and_survives_bad_frontmatter():
    from okengine.entity_grounding import searchable_text
    text = "---\ntitle: T\ntags: [hidden-name]\n---\nThe body.\n"
    assert searchable_text({"title": "T", "tags": ["hidden-name"]}, text) == "T\nThe body.\n"
    assert searchable_text({}, "no frontmatter here") == "\nno frontmatter here"


def test_the_relevance_verdict_copied_from_a_source_is_dropped(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    _select(tmp_path, monkeypatch)
    fm, error = _run(m, _payload(off_scope=True, scope_reason="out-of-scope terms ['news']"))
    assert error is None and "off_scope" not in fm and "scope_reason" not in fm
