"""okengine#1163: lifecycle fields that point at the page itself, and live pages carrying them.

A partition-dup merge before okengine#663 left two shapes on live vaults: tombstones whose
`superseded_by`/`redirect_to` name the page itself (the subject is unreachable), and live pages
still carrying a loser's `tombstone_reason`/`redirect_to`. The entity-only tombstone-successor
check (okengine#101) saw neither: the measured cases were concepts and sources.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts" / "cron"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import corpus_audit_identity as ci  # noqa: E402


def _audit(*pages: tuple[str, dict], max_examples: int = 10) -> dict:
    audit = ci.IdentityAudit(max_examples)
    for key, fm in pages:
        audit.observe(key, fm)
    return audit.result()


@pytest.mark.parametrize("fm", [
    {"status": "tombstoned", "superseded_by": "concepts/a/b/topic"},
    {"status": "tombstoned", "superseded_by": "[[wiki/concepts/a/b/topic.md]]"},
    {"status": "tombstoned", "superseded_by": "[[concepts/a/b/topic|Topic]]"},
    {"status": "tombstoned", "superseded_by": "concepts:topic", "id": "concepts:topic"},
    {"status": "tombstoned", "redirect_to": "concepts/a/b/topic/"},
])
def test_a_tombstone_that_names_itself_hides_its_subject(fm):
    r = _audit(("concepts/a/b/topic", fm))
    assert r["self_superseding_pages"] == 1, "a tombstone redirecting to itself must be counted"
    assert r["self_superseding_tombstones"] == 1, "on a tombstone the subject is unreachable"
    assert r["self_superseding_examples"] == ["concepts/a/b/topic (tombstoned: subject hidden)"]
    assert r["half_tombstoned_pages"] == 0, "a real tombstone is not half-tombstoned"


def test_a_live_record_that_names_itself_is_counted_but_not_as_hidden():
    r = _audit(("assessments/x/y/claim", {"status": "superseded",
                                           "superseded_by": "assessments/x/y/claim.md"}))
    assert (r["self_superseding_pages"], r["self_superseding_tombstones"]) == (1, 0)
    assert r["self_superseding_examples"] == ["assessments/x/y/claim"]


@pytest.mark.parametrize("fm", [
    {"status": "tombstoned", "superseded_by": "concepts/a/b/other",
     "tombstone_reason": "merged into concepts/a/b/other"},     # a normal retirement
    {"status": "superseded", "superseded_by": "assessments/x/y/newer"},
    {"status": "retired", "superseded_by": "assessments/x/y/newer"},
    {"status": "active", "superseded_by": None, "redirect_to": None, "tombstone_reason": None},
    {"status": "active", "superseded_by": "", "redirect_to": "  ", "tombstone_reason": []},
    {"status": "active", "id": "", "title": "no lifecycle fields at all"},
])
def test_legitimate_lifecycle_shapes_are_not_flagged(fm):
    r = _audit(("concepts/a/b/topic", fm))
    assert r["self_superseding_pages"] == 0, f"flagged a legitimate shape: {fm}"
    assert r["half_tombstoned_pages"] == 0, f"flagged a legitimate shape: {fm}"


@pytest.mark.parametrize(("fm", "fields"), [
    ({"status": "active", "tombstone_reason": "partition-dup: flat copy superseded"},
     "tombstone_reason"),
    ({"status": "draft", "redirect_to": "concepts/a/b/topic"}, "redirect_to"),
    ({"status": "needs_review", "superseded_by": "concepts/a/b/other",
      "tombstone_reason": "typo in slug"}, "tombstone_reason, superseded_by"),
    ({"superseded_by": "entities/a/b/other", "tombstone_reason": "duplicate"},
     "tombstone_reason, superseded_by"),
])
def test_a_live_page_carrying_tombstone_fields_is_half_tombstoned(fm, fields):
    r = _audit(("concepts/a/b/topic", fm))
    assert r["half_tombstoned_pages"] == 1
    status = fm.get("status") or "no status"
    assert r["half_tombstoned_examples"] == [f"concepts/a/b/topic [{status}] → {fields}"]


def test_examples_are_capped_but_counts_are_not():
    pages = [(f"concepts/x/{i}", {"status": "tombstoned", "superseded_by": f"concepts/x/{i}"})
             for i in range(4)]
    pages += [(f"concepts/y/{i}", {"tombstone_reason": "stray"}) for i in range(3)]
    r = _audit(*pages, max_examples=2)
    assert r["self_superseding_pages"] == 4 and len(r["self_superseding_examples"]) == 2
    assert r["half_tombstoned_pages"] == 3 and len(r["half_tombstoned_examples"]) == 2


def test_result_returns_copies_of_the_example_lists():
    audit = ci.IdentityAudit(5)
    audit.observe("concepts/a", {"tombstone_reason": "x"})
    first = audit.result()
    first["half_tombstoned_examples"].append("mutated")
    assert audit.result()["half_tombstoned_examples"] == ["concepts/a [no status] → tombstone_reason"]


@pytest.mark.parametrize(("value", "key"), [
    ("[[wiki/a/b.md|B]]", "a/b"), ("  a/b/  ", "a/b"), (None, ""), ("[[x]]", "x"),
])
def test_lifecycle_ref_normalizes_every_reference_spelling(value, key):
    assert ci.lifecycle_ref(value) == key


@pytest.mark.parametrize(("value", "expected"), [
    (None, False), ("", False), ("   ", False), ([], False), ({}, False), ("x", True), (0, True),
])
def test_present_treats_null_and_blank_as_absent(value, expected):
    assert ci.present(value) is expected


# --- through the whole audit: wiring, dashboard row and summary line ------------------------

def _load_corpus_audit():
    spec = importlib.util.spec_from_file_location("corpus_audit_identity_cli", SCRIPTS / "corpus_audit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _page(vault: Path, rel: str, fm: str) -> None:
    path = vault / "wiki" / (rel + ".md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{fm}\n---\n\nBody.\n", encoding="utf-8")


def test_corpus_audit_reports_lifecycle_defects_in_state_dashboard_and_summary(
        tmp_path, capsys, monkeypatch):
    mod = _load_corpus_audit()
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "schema.yaml").write_text("types:\n  concept: {required: [type]}\n", encoding="utf-8")
    _page(vault, "concepts/a/hidden", "type: concept\nstatus: tombstoned\n"
                                      "superseded_by: concepts/a/hidden")
    _page(vault, "concepts/a/stray", "type: concept\nstatus: draft\ntombstone_reason: leftover")
    _page(vault, "concepts/a/fine", "type: concept\nstatus: draft")
    state = mod.audit(vault)
    integrity = state["body_integrity"]
    assert integrity["identity_audit"] is True
    assert (integrity["self_superseding_pages"], integrity["self_superseding_tombstones"],
            integrity["half_tombstoned_pages"]) == (1, 1, 1)
    page = mod.render(state, "2026-12-20")
    assert ("| Page whose `superseded_by`/`redirect_to` names itself | 1 | 1 tombstoned "
            "(subject hidden) | `concepts/a/hidden (tombstoned: subject hidden)` |") in page
    assert ("| Live page carrying tombstone fields | 1 | 1 | "
            "`concepts/a/stray [draft] → tombstone_reason` |") in page

    monkeypatch.setattr(mod, "VAULT", vault)
    monkeypatch.setattr(mod, "WIKI", vault / "wiki")
    monkeypatch.setattr(mod, "DASH_DIR", vault / "wiki" / "dashboards")
    assert mod.main(["--report-only"]) == 0
    assert "lifecycle: 1 self-superseding (1 hidden), 1 half-tombstoned" in capsys.readouterr().out


def test_dashboard_says_undetectable_when_the_lifecycle_audit_did_not_run(tmp_path):
    mod = _load_corpus_audit()
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "schema.yaml").write_text("types: {}\n", encoding="utf-8")
    state = mod.audit(vault)
    state["body_integrity"]["identity_audit"] = False
    rows = [line for line in mod.render(state, "2026-12-20").splitlines()
            if "names itself" in line or "carrying tombstone fields" in line]
    assert rows == ["| Page whose `superseded_by`/`redirect_to` names itself | **undetectable** | — | — |",
                    "| Live page carrying tombstone fields | **undetectable** | — | — |"]
    identity_rows = [line for line in mod.render(state, "2026-12-20").splitlines()
                     if "generic suffix" in line or "another type" in line]
    assert identity_rows == [
        "| Same-type entities differing only by a generic suffix | **undetectable** | — | — |",
        "| Entity alias naming a live entity of another type | **undetectable** | — | — |"]


def test_the_domain_audit_marks_the_lifecycle_check_undetectable_without_the_module(tmp_path):
    """A caller that wires no identity module gets `identity_audit: False`, never a vacuous 0."""
    mod = _load_corpus_audit()
    import corpus_audit_domain
    import dataclasses
    vault = tmp_path / "vault"
    (vault / "wiki" / "concepts").mkdir(parents=True)
    (vault / "schema.yaml").write_text("types: {}\n", encoding="utf-8")
    _page(vault, "concepts/x", "status: tombstoned\nsuperseded_by: concepts/x")
    _page(vault, "entities/y", "type: tool\nname: Y")
    captured = {}
    real = corpus_audit_domain.audit

    def spy(v, context):
        captured["state"] = real(v, dataclasses.replace(context, identity=None))
        return captured["state"]
    corpus_audit_domain.audit = spy
    try:
        mod.audit(vault)
    finally:
        corpus_audit_domain.audit = real
    integrity = captured["state"]["body_integrity"]
    assert integrity["identity_audit"] is False
    assert "self_superseding_pages" not in integrity and "suffix_twin_pairs" not in integrity


def test_a_status_other_than_tombstoned_is_never_treated_as_one():
    """`verified` sorts after `tombstoned`; only the exact status hides a subject or ends the check."""
    r = _audit(("concepts/a", {"status": "verified", "superseded_by": "concepts/a",
                               "tombstone_reason": "leftover"}))
    assert (r["self_superseding_pages"], r["self_superseding_tombstones"]) == (1, 0)
    assert r["half_tombstoned_pages"] == 1


def test_a_zero_example_cap_records_no_examples():
    r = _audit(("concepts/a", {"status": "tombstoned", "superseded_by": "concepts/a"}),
               ("concepts/b", {"tombstone_reason": "x"}), max_examples=0)
    assert r["self_superseding_examples"] == [] and r["half_tombstoned_examples"] == []
    assert (r["self_superseding_pages"], r["half_tombstoned_pages"]) == (1, 1)


# --- the run summary line (moved into corpus_audit_render beside the dashboard) ------------

def _summary_state(**integrity) -> dict:
    return {
        "pages": 7,
        "drift": {"f1": {"a": {"count": 2}, "b": {"count": 3}}},
        "novel": {"f2": {"x": {"count": 4}}},
        "candidates": {"fa": 1, "fb": 0, "fc": 2},
        "populated": {"fa": 0, "fb": 0, "fc": 1},
        "off_taxonomy": {"t1": {"count": 2}, "t2": {"count": None}},
        "fragmentation": [["a", "b"], ["c", "d"]],
        "raw_capture_health": {"vocabulary_checked": True,
                               "minted_vocabulary": {"v": {"a": {"count": 5}, "b": {"count": 1}}}},
        "body_integrity": {"malformed_heading_pages": 1, "derived_panel_pages": 2,
                           "leaked_frontmatter_pages": 3, **integrity},
        "parse_errors": 8,
    }


CONSUMED = {"fa": ("entities", "x"), "fb": ("entities", "y"), "fc": ("entities", "z")}


def test_summary_line_reports_every_measure_exactly():
    import corpus_audit_render
    line = corpus_audit_render.summary_line(
        _summary_state(self_superseding_pages=4, self_superseding_tombstones=5, half_tombstoned_pages=6),
        CONSUMED, report_only=False)
    assert line == (
        "corpus-audit | 7 pages | 5 drifted values across 1 fields | 4 novel extensible values | "
        "6 undeclared ingest value(s) | dead fields: fa | off-taxonomy: 2 page(s)/2 type(s) | "
        "fragmentation: 2 cluster(s) | body defects: 1 malformed-heading page(s), "
        "2 derived-panel page(s), 3 leaked-frontmatter page(s) | "
        "lifecycle: 4 self-superseding (5 hidden), 6 half-tombstoned | "
        "identity: 0 suffix twin(s), 0 cross-type alias page(s), 0 concept(s) named like an entity | "
        "8 parse errors")


def test_summary_line_defaults_and_report_only():
    import corpus_audit_render
    state = _summary_state()
    state.update(candidates={"fa": 0, "fb": 0, "fc": 0}, populated={"fa": 0, "fb": 0, "fc": 0})
    for key in ("off_taxonomy", "fragmentation"):
        del state[key]
    state["raw_capture_health"] = {"vocabulary_checked": False}
    line = corpus_audit_render.summary_line(state, CONSUMED, report_only=True)
    assert "| ingest vocabulary UNDETECTABLE |" in line
    assert "| dead fields: none | off-taxonomy: 0 page(s)/0 type(s) | fragmentation: 0 cluster(s) |" in line
    assert "lifecycle: 0 self-superseding (0 hidden), 0 half-tombstoned" in line
    assert line.endswith("8 parse errors | report-only: dashboard NOT written")


def test_dashboard_rows_default_to_zero_when_an_older_state_lacks_the_keys(tmp_path):
    mod = _load_corpus_audit()
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "schema.yaml").write_text("types: {}\n", encoding="utf-8")
    state = mod.audit(vault)
    for key in ("identity_audit", "self_superseding_pages", "self_superseding_tombstones",
                "half_tombstoned_pages", "suffix_twin_pairs", "cross_type_alias_pages",
                "concept_entity_name_pages", "concept_entity_name_by_type"):
        state["body_integrity"].pop(key)
    page = mod.render(state, "2026-12-20")
    assert "| Page whose `superseded_by`/`redirect_to` names itself | 0 | 0 tombstoned (subject hidden) |  |" in page
    assert "| Live page carrying tombstone fields | 0 | 0 |  |" in page
    assert "| Same-type entities differing only by a generic suffix | 0 pair(s) | 0 |  |" in page
    assert "| Entity alias naming a live entity of another type | 0 | 0 |  |" in page
    assert "| Concept named like a live entity | 0 | 0 |  |" in page
# --- okengine#1162: one subject split across a generic suffix or aliased onto another type ----

def _entities(*pages, suffixes=ci.DEFAULT_NAME_SUFFIXES, max_examples=10) -> dict:
    audit = ci.IdentityAudit(max_examples, suffixes)
    for key, fm, etype, *tomb in pages:
        audit.observe_entity(key, fm, etype, bool(tomb and tomb[0]))
    return audit.result()


def test_same_type_entities_differing_only_by_a_generic_suffix_are_paired():
    r = _entities(("entities/n/o/novacorp", {"name": "NovaCorp"}, "vendor"),
                  ("entities/n/o/novacorp-ai", {"name": "NovaCorp AI"}, "vendor"),
                  ("entities/q/u/quill", {"title": "Quill"}, "tool"),
                  ("entities/q/u/quill-framework", {"title": "Quill-Framework"}, "tool"))
    assert r["suffix_twin_pairs"] == 2
    assert r["suffix_twin_examples"] == [
        "entities/q/u/quill ↔ entities/q/u/quill-framework (tool)",
        "entities/n/o/novacorp ↔ entities/n/o/novacorp-ai (vendor)"]


@pytest.mark.parametrize("pages", [
    # different types are different subjects
    [("entities/a/stub", {"name": "Stub"}, "vendor"), ("entities/a/stub-ai", {"name": "Stub AI"}, "tool")],
    # a base with two suffixed variants is ambiguous
    [("entities/c/core", {"name": "Core"}, "tool"), ("entities/c/core-ai", {"name": "Core AI"}, "tool"),
     ("entities/c/core-kit", {"name": "Core Agent"}, "tool")],
    # a base that is itself a generic word pairs generic names, not one subject
    [("entities/a/ai", {"name": "AI"}, "tool"), ("entities/a/ai-agent", {"name": "AI Agent"}, "tool")],
    # a suffix word the audit does not know
    [("entities/o/orb", {"name": "Orb"}, "tool"), ("entities/o/orb-pro", {"name": "Orb Pro"}, "tool")],
    # a tombstone is already resolved, and an untyped page has no type to compare
    [("entities/l/lark", {"name": "Lark"}, "tool"), ("entities/l/lark-ai", {"name": "Lark AI"}, "tool", True)],
    [("entities/l/lark", {"name": "Lark"}, ""), ("entities/l/lark-ai", {"name": "Lark AI"}, "")],
])
def test_suffix_pairs_that_are_not_one_subject_are_not_reported(pages):
    assert _entities(*pages)["suffix_twin_pairs"] == 0


def test_pack_declared_suffixes_extend_the_neutral_defaults():
    pages = [("entities/o/orb", {"name": "Orb"}, "tool"), ("entities/o/orb-pro", {"name": "Orb Pro"}, "tool")]
    schema = {"identity_audit": {"generic_name_suffixes": ["Pro", "two words", 7, ""]}}
    suffixes = ci.name_suffixes(schema)
    assert "pro" in suffixes and "two words" not in suffixes and ci.DEFAULT_NAME_SUFFIXES <= suffixes
    assert _entities(*pages, suffixes=suffixes)["suffix_twin_pairs"] == 1


@pytest.mark.parametrize("schema", [None, [], {}, {"identity_audit": None},
                                    {"identity_audit": {"generic_name_suffixes": None}},
                                    {"identity_audit": ["pro"]}])
def test_a_missing_or_malformed_suffix_declaration_means_the_defaults(schema):
    assert ci.name_suffixes(schema) == ci.DEFAULT_NAME_SUFFIXES


def test_the_primary_name_falls_back_to_the_slug():
    r = _entities(("entities/z/zephyr", {}, "tool"), ("entities/z/zephyr-agent", {}, "tool"))
    assert r["suffix_twin_examples"] == ["entities/z/zephyr ↔ entities/z/zephyr-agent (tool)"]
    r = _entities(("entities/z/zephyr", {"name": None, "title": ""}, "tool"),
                  ("entities/z/zephyr-two", {"name": "Zephyr Agent"}, "tool"))
    assert r["suffix_twin_pairs"] == 1, "name, then title, then the slug names the entity"


def test_an_alias_naming_a_live_entity_of_another_type_is_reported():
    r = _entities(("entities/g/group-one", {"name": "Group One", "aliases": ["Widget", "G1", None, 3]}, "actor"),
                  ("entities/w/widget", {"name": "Widget"}, "malware"),
                  ("entities/g/g1", {"name": "G1"}, "actor"))           # same type: fragmentation, not this
    assert r["cross_type_alias_pages"] == 1
    assert r["cross_type_alias_examples"] == [
        "entities/g/group-one (actor) alias 'Widget' → entities/w/widget (malware)"]


def test_every_alias_field_is_read_and_a_repeated_alias_is_reported_once():
    r = _entities(("entities/t/tool-x", {"name": "Tool X", "aliases": ["Spark"], "aka": "spark",
                                          "also_known_as": ["SPARK"], "alias": "Ember"}, "tool"),
                  ("entities/s/spark", {"name": "Spark"}, "actor"),
                  ("entities/e/ember", {"name": "Ember"}, "campaign"))
    assert r["cross_type_alias_pages"] == 1
    assert r["cross_type_alias_examples"] == [
        "entities/t/tool-x (tool) alias 'Spark' → entities/s/spark (actor)",
        "entities/t/tool-x (tool) alias 'Ember' → entities/e/ember (campaign)"]


def test_a_shared_name_or_a_retired_target_is_not_a_misroute():
    r = _entities(("entities/m/mosaic", {"name": "Mosaic", "aliases": ["Mosaic"]}, "actor"),
                  ("entities/m/mosaic-malware", {"name": "Mosaic"}, "malware"),
                  ("entities/m/mosaic-tool", {"name": "Old Name", "aliases": ["Ghost"]}, "tool"),
                  ("entities/g/ghost", {"name": "Ghost"}, "actor", True))
    assert r["cross_type_alias_pages"] == 0


def test_a_page_with_several_misroutes_counts_once():
    r = _entities(("entities/a/alpha", {"name": "Alpha", "aliases": ["Beta", "Gamma"]}, "actor"),
                  ("entities/b/beta", {"name": "Beta"}, "malware"),
                  ("entities/g/gamma", {"name": "Gamma"}, "tool"), max_examples=1)
    assert r["cross_type_alias_pages"] == 1 and len(r["cross_type_alias_examples"]) == 1


@pytest.mark.parametrize(("value", "key"), [("Nova-Corp  AI!", "nova corp ai"), ("APT 1", "apt 1"), (7, "7")])
def test_name_key_folds_case_punctuation_and_spacing(value, key):
    assert ci.name_key(value) == key


def test_corpus_audit_reports_entity_identity_rows_and_summary(tmp_path, capsys, monkeypatch):
    mod = _load_corpus_audit()
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "schema.yaml").write_text(
        "types:\n  tool: {required: [type]}\n  actor: {required: [type]}\n"
        "identity_audit:\n  generic_name_suffixes: [pro]\n", encoding="utf-8")
    _page(vault, "entities/orb", "type: tool\nname: Orb")
    _page(vault, "entities/orb-pro", "type: tool\nname: Orb Pro")
    _page(vault, "entities/crew", "type: actor\nname: Crew\naliases: [Orb]")
    state = mod.audit(vault)
    integrity = state["body_integrity"]
    assert (integrity["suffix_twin_pairs"], integrity["cross_type_alias_pages"]) == (1, 1)
    page = mod.render(state, "2026-12-20")
    assert ("| Same-type entities differing only by a generic suffix | 1 pair(s) | 1 | "
            "`entities/orb ↔ entities/orb-pro (tool)` |") in page
    assert ("| Entity alias naming a live entity of another type | 1 | 1 | "
            "`entities/crew (actor) alias 'Orb' → entities/orb (tool)` |") in page
    monkeypatch.setattr(mod, "VAULT", vault)
    monkeypatch.setattr(mod, "WIKI", vault / "wiki")
    monkeypatch.setattr(mod, "DASH_DIR", vault / "wiki" / "dashboards")
    assert mod.main(["--report-only"]) == 0
    assert "identity: 1 suffix twin(s), 1 cross-type alias page(s)" in capsys.readouterr().out


def test_a_pack_redeclaring_a_default_word_keeps_it():
    assert "ai" in ci.name_suffixes({"identity_audit": {"generic_name_suffixes": ["AI"]}})


def test_a_non_string_alias_is_ignored_and_a_slashless_key_names_itself():
    r = _entities(("solo", {"aliases": [3]}, "actor"), ("entities/n/three", {"name": "3"}, "tool"),
                  ("solo-ai", {}, "actor"))
    assert r["cross_type_alias_pages"] == 0, "a non-string alias is no name"
    assert r["suffix_twin_examples"] == ["solo ↔ solo-ai (actor)"]


def test_a_shared_name_alias_does_not_hide_a_later_misroute():
    r = _entities(("entities/m/mosaic", {"name": "Mosaic", "aliases": ["Mosaic", "Ghost"]}, "actor"),
                  ("entities/g/ghost", {"name": "Ghost"}, "tool"))
    assert r["cross_type_alias_examples"] == [
        "entities/m/mosaic (actor) alias 'Ghost' → entities/g/ghost (tool)"]



# --- okengine#1204: a concept page whose name is a live entity's name or alias --------------

def _concepts(*concepts, entities=()):
    audit = ci.IdentityAudit(10)
    for key, fm, etype in entities:
        audit.observe_entity(key, fm, etype, False)
    for key, fm, tombstoned in concepts:
        audit.observe_concept(key, fm, tombstoned)
    return audit.result()


def test_a_concept_named_like_a_live_entity_is_counted_by_entity_type():
    r = _concepts(
        ("concepts/d/l/dll-sideloading", {"title": "DLL Side-Loading"}, False),
        ("concepts/o/owa", {}, False),                                   # slug only
        ("concepts/f/fortiweb-flaws", {"name": "FortiWeb"}, False),      # name, not slug
        ("concepts/p/penetration-testing", {"title": "Penetration Testing"}, False),
        ("concepts/m/msiis", {"title": "Microsoft IIS"}, True),          # retired: not counted
        ("concepts/i/iis-web-server", {"title": "Microsoft IIS"}, False),  # title, not slug
        entities=[
            ("entities/d/l/dll-sideloading", {"name": "DLL sideloading"}, "technique"),
            ("entities/o/outlook-web-access", {"name": "Outlook Web Access", "aliases": ["OWA"]}, "tool"),
            ("entities/f/fortinet-fortiweb", {"name": "Fortinet FortiWeb", "aka": "FortiWeb"}, "tool"),
            ("entities/m/microsoft-iis", {"name": "Microsoft IIS"}, "tool"),
        ])
    assert r["concept_entity_name_pages"] == 4
    assert r["concept_entity_name_by_type"] == {"technique": 1, "tool": 3}
    assert r["concept_entity_name_examples"] == [
        "concepts/d/l/dll-sideloading → entities/d/l/dll-sideloading (technique)",
        "concepts/f/fortiweb-flaws → entities/f/fortinet-fortiweb (tool)",
        "concepts/i/iis-web-server → entities/m/microsoft-iis (tool)",
        "concepts/o/owa → entities/o/outlook-web-access (tool)",
    ]


def test_no_entity_or_a_retired_entity_names_no_concept():
    assert _concepts(("concepts/x/topic", {"title": "Topic"}, False))["concept_entity_name_pages"] == 0
    audit = ci.IdentityAudit(10)
    audit.observe_entity("entities/t/topic", {"name": "Topic"}, "tool", True)
    audit.observe_concept("concepts/t/topic", {"title": "Topic"}, False)
    assert audit.result()["concept_entity_name_pages"] == 0
    audit = ci.IdentityAudit(1)
    for i in range(3):
        audit.observe_entity(f"entities/e{i}", {"name": f"E{i}"}, "identity", False)
        audit.observe_concept(f"concepts/e{i}" if i else "e0", {}, False)   # a slashless key names itself
    r = audit.result()
    assert (r["concept_entity_name_pages"], len(r["concept_entity_name_examples"])) == (3, 1)
    assert r["concept_entity_name_by_type"] == {"identity": 3}


def test_the_first_entity_claiming_a_name_is_reported():
    r = _concepts(("concepts/s/seal", {}, False), entities=[
        ("entities/s/seal-b", {"name": "Seal B", "aliases": ["Seal"]}, "tool"),
        ("entities/s/seal", {"name": "Seal"}, "actor")])
    assert r["concept_entity_name_examples"] == ["concepts/s/seal → entities/s/seal (actor)"]


def test_corpus_audit_counts_concepts_named_like_entities_through_type_aliases(tmp_path):
    """The audit resolves the entity's type through the pack's type_aliases, so a `product` page is
    reported as `tool`, and the dashboard row and summary carry the count."""
    mod = _load_corpus_audit()
    vault = tmp_path / "vault"
    (vault / "wiki" / "entities" / "f").mkdir(parents=True)
    (vault / "wiki" / "concepts" / "f").mkdir(parents=True)
    (vault / "schema.yaml").write_text(
        "types:\n  tool: {}\n  concept: {}\ntype_aliases:\n  product: tool\n", encoding="utf-8")
    (vault / "wiki" / "entities" / "f" / "fortiweb.md").write_text(
        "---\ntype: product\nname: FortiWeb\n---\n", encoding="utf-8")
    (vault / "wiki" / "concepts" / "f" / "fortiweb.md").write_text(
        "---\ntype: concept\ntitle: FortiWeb\n---\n", encoding="utf-8")
    for namespace in ("briefings", "trends"):   # namespaces either side of `concepts` are not concepts
        (vault / "wiki" / namespace).mkdir(parents=True)
        (vault / "wiki" / namespace / "fortiweb.md").write_text(
            f"---\ntype: {namespace[:-1]}\ntitle: FortiWeb\n---\n", encoding="utf-8")
    state = mod.audit(vault)
    integrity = state["body_integrity"]
    assert integrity["concept_entity_name_pages"] == 1
    assert integrity["concept_entity_name_by_type"] == {"tool": 1}
    page = mod.render(state, "2026-12-21")
    assert ("| Concept named like a live entity | 1 | 1 | by entity type: tool 1; "
            "`concepts/f/fortiweb → entities/f/fortiweb (tool)` |") in page
