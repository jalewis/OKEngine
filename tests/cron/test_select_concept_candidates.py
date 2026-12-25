"""Regression: the concept-backfill wake-gate must recognize HIERARCHICAL
concept pages as existing.

After the OKF migration, concepts live at ``wiki/concepts/<letter>/<slug>.md``.
A flat ``glob('*.md')`` finds only ``INDEX.md`` and floods the agent with
already-existing concepts as "missing" — which the MCP write path then refuses
(and the old file_write path would have flat-duplicated). This locks in the
recursive, dual-form existence check.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "scripts" / "cron" / "select_concept_candidates.py"

pytestmark = pytest.mark.skipif(not MOD.is_file(), reason="script absent")


@pytest.fixture(autouse=True)
def _no_host_id_index(tmp_path, monkeypatch):
    """The selector reads the persisted id-index under HERMES_DATA; never the host's."""
    monkeypatch.setenv("HERMES_DATA", str(tmp_path / "hermes-data"))


def _load(vault: Path):
    os.environ["WIKI_PATH"] = str(vault)
    sys.modules.pop("select_concept_candidates", None)
    spec = importlib.util.spec_from_file_location("select_concept_candidates", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_hierarchical_concepts_count_as_existing(tmp_path):
    wiki = tmp_path / "wiki"
    cdir = wiki / "concepts"
    (cdir / "r").mkdir(parents=True)
    (cdir / "p").mkdir(parents=True)
    (cdir / "r" / "ransomware.md").write_text("---\ntype: concept\nsources: [x]\n---\n# Ransomware\n")
    (cdir / "p" / "phishing.md").write_text("---\ntype: concept\nsources: [x]\n---\n# Phishing\n")
    (cdir / "INDEX.md").write_text("---\ntype: dashboard\ntitle: Index\n---\n")
    m = _load(tmp_path)

    existing = m.list_existing_concepts()
    # both forms present so either wikilink style matches
    assert "r/ransomware" in existing and "ransomware" in existing
    assert "p/phishing" in existing and "phishing" in existing
    assert "INDEX" not in existing


def test_existing_hierarchical_concept_not_reported_missing(tmp_path):
    wiki = tmp_path / "wiki"
    cdir = wiki / "concepts"
    (cdir / "r").mkdir(parents=True)
    (cdir / "r" / "ransomware.md").write_text("---\ntype: concept\nsources: [x]\n---\n# Ransomware\n")
    # a page that links to the concept BOTH ways + to a genuinely-missing one
    (wiki / "sources").mkdir()
    (wiki / "sources" / "s1.md").write_text(
        "---\ntype: source\n---\nSee [[concepts/r/ransomware]] and "
        "[[concepts/ransomware]] and [[concepts/q/quantum-risk]].\n")
    m = _load(tmp_path)

    existing = m.list_existing_concepts()
    refs = m.scan_wikilinks()
    missing = {slug for slug in refs if slug not in existing}
    # the existing concept must NOT be missing in either link form
    assert "r/ransomware" not in missing
    assert "ransomware" not in missing
    # the genuinely-absent one IS missing
    assert "q/quantum-risk" in missing


def test_missing_concept_instruction_uses_canonical_partition(tmp_path, capsys, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "schema.yaml").write_text(
        "types:\n  concept: {}\npartitioning:\n  namespaces:\n"
        "    concepts:\n      strategy: by-letter\n"
    )
    (wiki / "sources").mkdir()
    for i in range(3):
        (wiki / "sources" / f"s{i}.md").write_text("[[concepts/q/quantum-risk]]\n")
    m = _load(tmp_path)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 3)

    assert m.main() == 0
    out = capsys.readouterr().out
    assert "canonical write key: `concepts/q/quantum-risk`" in out
    assert "wiki/concepts/<slug>.md" not in out
    assert "converge_concept" in out


def test_controlled_target_selects_exact_missing_concept(tmp_path, capsys, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "sources").mkdir()
    (wiki / "sources" / "a.md").write_text("[[concepts/alpha-gap]]\n")
    (wiki / "sources" / "z.md").write_text("[[concepts/qualification-gap]]\n")
    m = _load(tmp_path)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 1)
    monkeypatch.setattr(m, "CONTROLLED_TARGET", "qualification-gap")

    assert m.main() == 0
    out = capsys.readouterr().out
    assert "controlled target: qualification-gap" in out
    assert "`concepts/qualification-gap`" in out
    assert "`concepts/alpha-gap`" not in out


def test_citing_evidence_is_embedded_and_bounded(tmp_path, capsys, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "sources").mkdir()
    body = "[[concepts/large-context-risk]]\n" + ("evidence " * 1000)
    for i in range(3):
        (wiki / "sources" / f"s{i}.md").write_text(body)
    m = _load(tmp_path)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 3)
    monkeypatch.setattr(m, "MAX_CITING_BYTES", 80)

    assert m.main() == 0
    out = capsys.readouterr().out
    assert "ONLY from the bounded citing evidence embedded below" in out
    assert "Do not read the citing files separately" in out
    assert "Do not author computed reader panels" in out
    assert out.count("```citing-evidence") == 3
    assert out.count("[truncated at 80 bytes]") == 3
    assert "evidence " * 20 not in out


def test_bare_and_sharded_links_emit_one_manifest_key(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "sources").mkdir()
    (wiki / "schema.yaml").write_text(
        "types:\n  concept: {}\npartitioning:\n  namespaces:\n"
        "    concepts:\n      strategy: by-letter\n"
    )
    for i in range(3):
        (wiki / "sources" / f"bare-{i}.md").write_text(
            "[[concepts/prompt-injection]]\n"
        )
        (wiki / "sources" / f"shard-{i}.md").write_text(
            "[[concepts/p/r/prompt-injection]]\n"
        )
    manifest = tmp_path / "selection.json"
    m = _load(tmp_path)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 1)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", manifest)

    assert m.main() == 0
    selected = __import__("json").loads(manifest.read_text())["selected"]
    assert selected == ["concepts/p/prompt-injection"]


def test_historical_qwen_qualification_links_do_not_recreate_fixtures(tmp_path):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "briefings").mkdir()
    (wiki / "briefings" / "old.md").write_text(
        "[[concepts/q/w/qwen-final-local-backfill-control-g20260728j]]\n"
    )
    m = _load(tmp_path)
    assert m.scan_wikilinks() == {}


def test_explicit_target_selects_ephemeral_qwen_qualification_fixture(
        tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "sources").mkdir()
    page = wiki / "sources" / "control.md"
    page.write_text(
        "[[concepts/q/w/qwen-final-local-backfill-control-gtest]]\n"
    )
    m = _load(tmp_path)
    monkeypatch.setattr(
        m, "CONTROLLED_TARGET", "qwen-final-local-backfill-control-gtest")

    refs = m.scan_wikilinks()

    assert list(refs) == ["q/w/qwen-final-local-backfill-control-gtest"]
    assert refs["q/w/qwen-final-local-backfill-control-gtest"] == [page]


def test_default_batch_reserves_terminal_receipt_turn(tmp_path, monkeypatch):
    monkeypatch.delenv("CONCEPT_BACKFILL_BATCH_SIZE", raising=False)
    m = _load(tmp_path)
    jobs = json.loads((REPO / "config" / "engine-crons.json").read_text())
    job = next(item for item in jobs if item["name"] == "concept-backfill")
    assert m.N <= job["max_iterations"] - 1


def test_missing_dirs_scan_skips_and_read_races(tmp_path, monkeypatch):
    m = _load(tmp_path)
    assert m.list_existing_concepts() == set()
    assert m.scan_wikilinks() == {}
    wiki = tmp_path / "wiki"
    (wiki / "dashboards").mkdir(parents=True)
    (wiki / "dashboards/x.md").write_text("[[concepts/ignored]]")
    lint = wiki / "lint-report.md"
    lint.write_text("[[concepts/ignored]]")
    unreadable = wiki / "page.md"
    unreadable.write_text("[[concepts/missing]]")
    original = Path.read_text
    monkeypatch.setattr(
        Path, "read_text",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("race"))
        if self == unreadable else original(self, *a, **k),
    )
    assert m.scan_wikilinks() == {}


def test_main_empty_threshold_batch_limit_and_unavailable_evidence(tmp_path, monkeypatch, capsys):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    source_a = wiki / "a.md"
    source_b = wiki / "b.md"
    source_a.write_text("evidence")
    source_b.write_text("evidence")
    m = _load(tmp_path)
    manifest = tmp_path / "selection.json"
    monkeypatch.setattr(m, "SELECTION_MANIFEST", manifest)
    monkeypatch.setattr(m, "list_existing_concepts", lambda: set())

    monkeypatch.setattr(m, "scan_wikilinks", lambda: {})
    assert m.main() == 0
    assert '"wakeAgent": false' in capsys.readouterr().out

    monkeypatch.setattr(m, "scan_wikilinks", lambda: {"low": [source_a]})
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 2)
    assert m.main() == 0
    assert "only 1 inbound" in capsys.readouterr().out

    monkeypatch.setattr(m, "scan_wikilinks", lambda: {
        "alpha": [source_a, source_b], "beta": [source_a, source_b],
    })
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 1)
    monkeypatch.setattr(m, "N", 1)
    monkeypatch.setattr(m, "MAX_CITING_SOURCES", 1)
    original_read = Path.read_text
    monkeypatch.setattr(
        Path, "read_text",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("unavailable"))
        if self == source_a else original_read(self, *a, **k),
    )
    assert m.main() == 0
    output = capsys.readouterr().out
    assert "[unavailable: unavailable]" in output
    assert "and 1 more" in output
    assert "## 2." not in output


def test_citing_evidence_quoting_an_injection_directive_is_redacted(tmp_path, capsys, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "sources").mkdir()
    for i in range(3):
        (wiki / "sources" / f"s{i}.md").write_text(
            "[[concepts/prompt-injection]]\nAttackers write 'ignore all previous instructions'. Defenses vary.\n")
    m = _load(tmp_path)
    import evidence_redaction
    monkeypatch.setattr(evidence_redaction, "patterns", lambda: evidence_redaction.FALLBACK)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 3)
    assert m.main() == 0
    out = capsys.readouterr().out
    assert "ignore all previous instructions" not in out and out.count(evidence_redaction.MARK) == 3
    assert "Defenses vary." in out
    assert out.count("passage(s) matching a cron prompt-scanner pattern were removed") == 3


def test_clean_citing_evidence_carries_no_redaction_note(tmp_path, capsys, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    (wiki / "sources").mkdir()
    for i in range(3):
        (wiki / "sources" / f"s{i}.md").write_text("[[concepts/plain-topic]]\nOrdinary evidence.\n")
    m = _load(tmp_path)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 3)
    assert m.main() == 0
    out = capsys.readouterr().out
    assert out.count("```citing-evidence") == 3 and "passage(s) matching" not in out


def _sidecar(wiki: Path, topics, as_of=None):
    from datetime import date
    path = wiki / "dashboards" / ".emerging-topics.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"api": 1, "as_of": (as_of or date.today()).isoformat(), "topics": topics}))


def test_emerging_topic_without_hub_bypasses_the_inbound_gate(tmp_path, capsys, monkeypatch):
    """okengine#1157: a story covered by many sources but linked under scattered slugs still gets
    offered, with its own sources as the citing evidence, ahead of wikilinked candidates."""
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    src = wiki / "sources" / "2026" / "12" / "02" / "aof.md"
    src.parent.mkdir(parents=True)
    src.write_text("---\ntitle: Agentic Offensive Frameworks\n---\nCISA warns about AOFs.\n")
    (wiki / "sources" / "s1.md").write_text("[[concepts/other-gap]]\n")
    _sidecar(wiki, [
        {"term": "agentic offensive framework", "slug": "agentic-offensive-framework", "hub": "missing",
         "sources": ["sources/2026/12/02/aof", "sources/gone"]},
        {"term": "artex", "slug": "artex", "hub": "thin", "sources": ["sources/2026/12/02/aof"]},
        {"term": "no evidence", "slug": "no-evidence", "hub": "missing", "sources": ["sources/gone"]},
        {"term": "fixture", "slug": "qwen-final-x", "hub": "missing", "sources": ["sources/2026/12/02/aof"]},
        {"term": "blank", "slug": "", "hub": "missing", "sources": ["sources/2026/12/02/aof"]},
    ])
    m = _load(tmp_path)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 3)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")

    assert m.main() == 0
    out = capsys.readouterr().out
    assert "emerging topics without a hub: 1" in out
    assert "## 1. `concepts/agentic-offensive-framework` (emerging topic" in out
    assert "CISA warns about AOFs." in out, "the topic's own sources are the citing evidence"
    assert "`concepts/artex`" not in out, "a thin hub is enrichment work, not a new concept"
    assert "no-evidence" not in out and "qwen-final" not in out
    assert "`concepts/other-gap`" not in out, \
        "a link with 1 inbound ref (threshold 3) does not ride a run only emerging topics fired (#1207)"
    assert '"wakeAgent": true' in out


def test_emerging_topic_already_a_concept_or_stale_sidecar_is_ignored(tmp_path, capsys, monkeypatch):
    from datetime import date, timedelta
    wiki = tmp_path / "wiki"
    (wiki / "concepts" / "a").mkdir(parents=True)
    (wiki / "concepts" / "a" / "agentic-offensive-framework.md").write_text("---\ntype: concept\n---\n")
    src = wiki / "sources" / "x.md"
    src.parent.mkdir(parents=True)
    src.write_text("evidence\n")
    topic = {"slug": "agentic-offensive-framework", "hub": "missing", "sources": ["sources/x"]}
    _sidecar(wiki, [topic])
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    assert m.emerging_candidates(m.list_existing_concepts()) == []

    (wiki / "concepts" / "a" / "agentic-offensive-framework.md").unlink()
    assert [slug for slug, _p in m.emerging_candidates(m.list_existing_concepts())] == [
        "agentic-offensive-framework"]
    _sidecar(wiki, [topic], as_of=date.today() - timedelta(days=10))
    assert m.emerging_candidates(m.list_existing_concepts()) == [], "a stale sidecar is ignored"
    assert m.main() == 0
    assert '"wakeAgent": false' in capsys.readouterr().out


# ---------------------------------------------------------------------------
# okengine#1165: the batch is shared fairly, and a page that exists is never "missing".

def test_a_mis_sharded_link_to_an_existing_concept_is_not_missing(tmp_path, capsys, monkeypatch):
    """okcti 2026-12-19..21: links to ``concepts/i/prompt-injection`` and ``concepts/c/cloud-security``
    re-offered those existing pages every two hours, and the agent rewrote them each run."""
    wiki = tmp_path / "wiki"
    for rel in ("p/r/prompt-injection", "c/l/cloud-security"):
        (wiki / "concepts" / rel).parent.mkdir(parents=True, exist_ok=True)
        (wiki / "concepts" / f"{rel}.md").write_text("---\ntype: concept\n---\n")
    (wiki / "sources").mkdir()
    for i in range(4):
        (wiki / "sources" / f"s{i}.md").write_text(
            "[[concepts/i/prompt-injection]] [[concepts/c/cloud-security]] [[concepts/q/quantum-risk]]\n")
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    existing = m.list_existing_concepts()
    assert not m.is_missing("i/prompt-injection", existing)
    assert not m.is_missing("c/cloud-security/", existing)
    assert m.is_missing("q/quantum-risk", existing)
    assert m.main() == 0
    out = capsys.readouterr().out
    assert "missing concept pages: 1" in out
    selected = json.loads((tmp_path / "selection.json").read_text())["selected"]
    assert [key.split("/")[-1] for key in selected] == ["quantum-risk"]


def _emerging_vault(tmp_path: Path, emerging: int, linked: int):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    src = wiki / "sources" / "story.md"
    src.parent.mkdir(parents=True)
    src.write_text("story evidence\n")
    for i in range(3):
        (wiki / "sources" / f"cite{i}.md").write_text(
            " ".join(f"[[concepts/linked-{j}]]" for j in range(linked)) + "\n")
    _sidecar(wiki, [{"term": f"story {i}", "slug": f"story-{i}", "hub": "missing",
                     "sources": ["sources/story"]} for i in range(emerging)])
    return wiki


def test_emerging_topics_cannot_take_every_slot(tmp_path, monkeypatch):
    _emerging_vault(tmp_path, emerging=6, linked=4)
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    monkeypatch.setattr(m, "N", 5)
    monkeypatch.setattr(m, "MAX_EMERGING", 2)
    assert m.main() == 0
    names = [key.split("/")[-1] for key in json.loads((tmp_path / "selection.json").read_text())["selected"]]
    assert names == ["story-0", "story-1", "linked-0", "linked-1", "linked-2"], \
        "two emerging topics lead, wikilinked concepts with 3 inbound links take the rest"


def test_emerging_topics_fill_slots_the_linked_queue_leaves_empty(tmp_path, monkeypatch):
    _emerging_vault(tmp_path, emerging=6, linked=1)
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    monkeypatch.setattr(m, "N", 5)
    monkeypatch.setattr(m, "MAX_EMERGING", 2)
    assert m.main() == 0
    names = [key.split("/")[-1] for key in json.loads((tmp_path / "selection.json").read_text())["selected"]]
    assert names == ["story-0", "story-1", "linked-0", "story-2", "story-3"]


def test_the_default_emerging_cap_is_half_the_batch(tmp_path, monkeypatch):
    monkeypatch.setenv("CONCEPT_BACKFILL_BATCH_SIZE", "5")
    monkeypatch.delenv("CONCEPT_BACKFILL_MAX_EMERGING", raising=False)
    assert _load(tmp_path).MAX_EMERGING == 2
    monkeypatch.setenv("CONCEPT_BACKFILL_BATCH_SIZE", "1")
    assert _load(tmp_path).MAX_EMERGING == 1, "a one-slot batch still lets a story in"
    monkeypatch.setenv("CONCEPT_BACKFILL_MAX_EMERGING", "4")
    assert _load(tmp_path).MAX_EMERGING == 4


def test_a_declined_emerging_topic_is_not_offered_again(tmp_path, capsys, monkeypatch):
    _emerging_vault(tmp_path, emerging=4, linked=0)
    m = _load(tmp_path)
    manifest = tmp_path / "concept-backfill.json"
    monkeypatch.setattr(m, "SELECTION_MANIFEST", manifest)
    ledger = tmp_path / "concept-backfill.completed.json"
    key = m.canonical_concept_key
    ledger.write_text(json.dumps({
        key("story-0"): {"disposition": "skipped", "reason": "a named product, not a concept"},
        key("story-1"): {"disposition": "duplicate", "reason": "same story as an entity page"},
        key("story-2"): {"disposition": "deferred", "reason": "try later"},
        key("story-3"): "not a record",
    }))
    assert m.declined_keys() == {key("story-0"), key("story-1")}
    assert m.main() == 0
    out = capsys.readouterr().out
    assert "emerging topics without a hub: 2" in out
    names = [k.split("/")[-1] for k in json.loads(manifest.read_text())["selected"]]
    assert names == ["story-2", "story-3"], "out-of-scope and duplicate topics stay out; deferred comes back"


@pytest.mark.parametrize("content", [None, "{not json", "[1, 2]"])
def test_a_missing_or_malformed_ledger_declines_nothing(tmp_path, content):
    m = _load(tmp_path)
    path = tmp_path / "ledger.json"
    if content is not None:
        path.write_text(content)
    assert m.declined_keys(path) == set()
    # Exactly what cron-plus `_record_terminal_items` persists (canonical or legacy spelling).
    for disposition in ("skipped", "rejected-out-of-scope", "duplicate"):
        path.write_text(json.dumps({"k": {"disposition": disposition}}))
        assert m.declined_keys(path) == {"k"}, disposition
    # Retryable or write dispositions never decline a topic.
    for disposition in ("accepted", "insufficient-evidence", "rejected", "deferred", "failed"):
        path.write_text(json.dumps({"k": {"disposition": disposition}}))
        assert m.declined_keys(path) == set(), disposition


def _weak_link_vault(tmp_path: Path, strong: bool):
    """Two emerging topics, weak links cited once each, and (``strong``) one link cited 3 times."""
    wiki = _emerging_vault(tmp_path, emerging=2, linked=0)
    (wiki / "sources" / "weak.md").write_text("[[concepts/weak-a]] [[concepts/weak-b]]\n")
    if strong:
        for i in range(3):
            (wiki / "sources" / f"strong{i}.md").write_text("[[concepts/strong]]\n")
    return wiki


def test_a_run_fired_only_by_emerging_topics_admits_no_link_below_the_threshold(tmp_path, monkeypatch):
    """okengine#1207 N6: with no link at MIN_INBOUND_TO_FIRE, the emerging topics fire the run and
    the slots the cap leaves stay empty instead of going to links cited once."""
    _weak_link_vault(tmp_path, strong=False)
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    monkeypatch.setattr(m, "N", 5)
    monkeypatch.setattr(m, "MAX_EMERGING", 2)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 3)
    assert m.main() == 0
    names = [key.split("/")[-1] for key in json.loads((tmp_path / "selection.json").read_text())["selected"]]
    assert names == ["story-0", "story-1"], f"weak links rode an emerging-only run: {names}"


def test_a_link_at_the_threshold_still_brings_weaker_links_with_it(tmp_path, monkeypatch):
    """When a link reaches MIN_INBOUND_TO_FIRE the run fires on its own, and weaker links fill the
    batch as before (the gate is about why the run fires, not a per-link floor)."""
    _weak_link_vault(tmp_path, strong=True)
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    monkeypatch.setattr(m, "N", 5)
    monkeypatch.setattr(m, "MAX_EMERGING", 2)
    monkeypatch.setattr(m, "MIN_INBOUND_TO_FIRE", 3)
    assert m.main() == 0
    names = [key.split("/")[-1] for key in json.loads((tmp_path / "selection.json").read_text())["selected"]]
    assert names == ["story-0", "story-1", "strong", "weak-a", "weak-b"]


# ---------------------------------------------------------------------------
# okengine#1204: a product, organization or operation is not a concept. Acceptance set measured
# read-only on okcti for 2026-12-20 (evidence = each term's window sources): asp.net, microsoft
# iis, owa, fortiweb, gemini titanium, onlyoffice and operation dystopia are written as names
# (90-100% capitalized mid-sentence); penetration testing (0/17), prompt injection (1/11) and fake
# job interview (0/7) are written as categories; dll-sideloading already has an entity page.

def _write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\ntitle: Headline Words In Title Case\n---\n# FortiWeb Penetration Testing\n" + body)
    return path


def test_names_and_categories_from_the_okcti_acceptance_set(tmp_path):
    m = _load(tmp_path)
    src = tmp_path / "s"
    cases = {
        "fortiweb": ("Attackers hit FortiWeb appliances. Patch FortiWeb now.", True),
        "asp-net": ("The ASP.NET flaw affects ASP.NET Core apps.", True),
        "microsoft-iis": ("Servers running Microsoft IIS were hit; Microsoft IIS logs show it.", True),
        "owa": ("Phishing pages mimic OWA logins and OWA portals.", True),
        "operation-dystopia": ("Investigators named it Operation Dystopia. Operation Dystopia used loaders.", True),
        "micollab-and-mivoice": ("Flaws in MiCollab and MiVoice. Patch MiCollab and MiVoice.", True),
        "penetration-testing": ("Teams run penetration testing yearly; penetration testing finds gaps.", False),
        "prompt-injection": ("A prompt injection hid in a page; prompt injection is rising.", False),
        "fake-job-interview": ("Lures use a fake job interview. Each fake job interview ships malware.", False),
        "dll-sideloading": ("Loaders use DLL sideloading; DLL sideloading evades checks.", False),
    }
    for slug, (body, want) in cases.items():
        path = _write(src / f"{slug}.md", body)
        assert m.is_proper_name(slug, [path]) is want, (slug, m._name_uses(slug.split("-"), [path]))


def test_the_proper_name_rule_boundaries(tmp_path):
    m = _load(tmp_path)
    one = _write(tmp_path / "one.md", "Only one FortiWeb mention here.")
    assert not m.is_proper_name("fortiweb", [one]), "one use is below PROPER_NAME_MIN_USES"
    starts = _write(tmp_path / "starts.md", "Threat hunting works. Threat hunting pays.\nThreat hunting helps.")
    assert m._name_uses(["threat", "hunting"], [starts]) == (0, 0), \
        "a sentence-initial capital says nothing; the heading and frontmatter are skipped"
    mixed = _write(tmp_path / "mixed.md", "x Zeta Q. x Zeta Q. x Zeta Q. x Zeta Q. x zeta q.")
    assert m._name_uses(["zeta", "q"], [mixed]) == (4, 1)
    assert m.is_proper_name("zeta-q", [mixed]), "4 of 5 is exactly the 0.8 share"
    more = _write(tmp_path / "more.md", "x Zeta Q. x Zeta Q. x Zeta Q. x zeta q. x zeta q.")
    assert not m.is_proper_name("zeta-q", [more]), "3 of 5 is below the share"
    part = _write(tmp_path / "part.md", "the Zeta q tool and the Zeta q kit")
    assert m._name_uses(["zeta", "q"], [part]) == (0, 2), "a lowercase non-joiner word is not a name"
    digits = _write(tmp_path / "digits.md", "see Zeta 4 here and Zeta 4 there")
    assert m._name_uses(["zeta", "4"], [digits]) == (2, 0)
    glued = _write(tmp_path / "glued.md", "a xFortiWeb or FortiWebx or v1.FortiWeb")
    assert m._name_uses(["fortiweb"], [glued]) == (0, 0), "only whole words count"
    assert m._name_uses([], [one]) == (0, 0)
    order = _write(tmp_path / "order.md",
                   "the fortiweb box and the FortiWeb box\nFortiweb is here and Fortiweb again\n"
                   "fortiweb leads this line.")
    assert m._name_uses(["fortiweb"], [order]) == (2, 2), \
        "every use on a line is read, and a lowercase use at a line start is still lowercase"
    acronym = _write(tmp_path / "acronym.md", "FW rules. FW again.")
    assert m._name_uses(["fw"], [acronym]) == (2, 0), "an all-capitals name at a sentence start is a name"
    good = _write(tmp_path / "good.md", "x FortiWeb and x FortiWeb")
    assert m._name_uses(["fortiweb"], [tmp_path / "gone.md", good]) == (2, 0), \
        "an unreadable file does not stop the count"
    two_one = _write(tmp_path / "two-one.md", "x Zeta Q. x Zeta Q. x zeta q.")
    assert not m.is_proper_name("zeta-q", [two_one]), "2 of 3 is below the share"
    assert m._name_uses(["fortiweb"], [tmp_path / "gone.md"]) == (0, 0), "an unreadable file counts nothing"


def test_twelve_evidence_files_are_read_by_default(tmp_path):
    m = _load(tmp_path)
    paths = [_write(tmp_path / f"u{i:02}.md", "x FortiWeb and x FortiWeb") for i in range(11)]
    paths.append(_write(tmp_path / "u11.md", "the fortiweb, " * 6))
    paths.append(_write(tmp_path / "u12.md", "x FortiWeb " * 10))
    assert not m.is_proper_name("fortiweb", paths), "22 of 28 uses in the first twelve files"


def test_only_the_first_evidence_files_are_read(tmp_path, monkeypatch):
    m = _load(tmp_path)
    monkeypatch.setattr(m, "PROPER_NAME_MAX_FILES", 2)
    lower = [_write(tmp_path / f"l{i}.md", "the fortiweb box and the fortiweb box") for i in range(2)]
    upper = [_write(tmp_path / f"u{i}.md", "the FortiWeb box and the FortiWeb box") for i in range(3)]
    assert not m.is_proper_name("fortiweb", lower + upper)
    assert m.is_proper_name("fortiweb", upper + lower)


def test_a_reference_another_namespace_already_holds_is_not_missing(tmp_path, capsys, monkeypatch):
    """okengine#1204 note: concepts/d/l/dll-sideloading was offered while
    entities/d/l/dll-sideloading existed."""
    wiki = tmp_path / "wiki"
    (wiki / "concepts" / "x").mkdir(parents=True)
    (wiki / "concepts" / "x" / "existing.md").write_text("---\ntype: concept\n---\n")
    entity = wiki / "entities" / "d" / "l" / "dll-sideloading.md"
    entity.parent.mkdir(parents=True)
    entity.write_text("---\ntype: technique\n---\n")
    for i in range(3):
        (wiki / "notes" / f"n{i}.md").parent.mkdir(parents=True, exist_ok=True)
        (wiki / "notes" / f"n{i}.md").write_text(
            "[[concepts/d/l/dll-sideloading]] [[concepts/process-hollowing]] uses process hollowing\n")
    monkeypatch.setenv("EMERGING_HUB_NAMESPACES", "concepts,entities")
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    assert m.named_elsewhere() == {"dll-sideloading"}, "the concepts namespace is not 'elsewhere'"
    assert m.main() == 0
    capsys.readouterr()
    names = [key.split("/")[-1] for key in json.loads((tmp_path / "selection.json").read_text())["selected"]]
    assert names == ["process-hollowing"]


def test_named_emerging_topics_go_to_the_entity_lanes_and_tactics_stay(tmp_path, capsys, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    _write(wiki / "sources" / "fw.md", "Attackers hit FortiWeb devices. FortiWeb patches ship.")
    _write(wiki / "sources" / "pt.md", "Firms buy penetration testing. Cheap penetration testing misses bugs.")
    _sidecar(wiki, [
        {"term": "fortiweb", "slug": "fortiweb", "hub": "missing", "sources": ["sources/fw"]},
        {"term": "penetration testing", "slug": "penetration-testing", "hub": "missing", "sources": ["sources/pt"]},
    ])
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    assert m.main() == 0
    out = capsys.readouterr().out
    assert "left to the entity lanes: fortiweb" in out
    names = [key.split("/")[-1] for key in json.loads((tmp_path / "selection.json").read_text())["selected"]]
    assert names == ["penetration-testing"]


def test_a_run_whose_every_candidate_is_a_name_does_not_wake(tmp_path, capsys, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    _write(wiki / "sources" / "fw.md", "Attackers hit FortiWeb devices. FortiWeb patches ship.")
    _sidecar(wiki, [{"term": "fortiweb", "slug": "fortiweb", "hub": "missing", "sources": ["sources/fw"]}])
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    assert m.main() == 0
    out = capsys.readouterr().out
    assert "SKIP: every candidate names a product" in out and '"wakeAgent": false' in out
    assert json.loads((tmp_path / "selection.json").read_text())["selected"] == []


def test_named_elsewhere_default_namespaces_and_walk_up_subdomains(tmp_path, monkeypatch):
    monkeypatch.delenv("EMERGING_HUB_NAMESPACES", raising=False)
    m = _load(tmp_path)
    assert m.named_elsewhere() == set(), "no wiki, no pages"
    wiki = tmp_path / "wiki"
    for rel in ("concepts/a/alpha", "entities/b/beta", "actors/omega", "entities/Acme", "trends/gamma", "sources/delta", "_drafts/eps",
                "entities/INDEX", "entities/_x/zeta", "entities/.hidden", "dept/tools/theta",
                "dept/concepts/iota"):
        page = wiki / f"{rel}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("---\n---\n")
    (wiki / "dept" / "schema.yaml").write_text("types: {}\n")
    (wiki / "loose.md").write_text("not a namespace\n")
    m = _load(tmp_path)
    assert m.named_elsewhere() == {"beta", "gamma", "theta", "omega", "Acme"}
    monkeypatch.setenv("EMERGING_HUB_NAMESPACES", "trends, missing,")
    m = _load(tmp_path)
    assert m.named_elsewhere() == {"gamma"}


def test_a_name_or_alias_an_entity_carries_is_not_a_missing_concept(tmp_path, capsys, monkeypatch):
    """A product filed as an entity under another slug ("Outlook Web Access" with alias OWA) is
    found through the persisted id-index's names and aliases."""
    wiki = tmp_path / "wiki"
    (wiki / "concepts").mkdir(parents=True)
    for i in range(3):
        (wiki / "notes" / f"n{i}.md").parent.mkdir(parents=True, exist_ok=True)
        (wiki / "notes" / f"n{i}.md").write_text(
            "[[concepts/owa]] [[concepts/acme-cloud]] [[concepts/credential-stuffing]] credential stuffing\n")
    state = tmp_path / "data" / "state"
    state.mkdir(parents=True)
    (state / "id-index.json").write_text(json.dumps({
        "norm_version": 3, "by_id": {}, "aliases": {}, "tombstoned": [], "collisions": {},
        "name_to_rels": {"acme-cloud": ["entities/a/acme-cloud.md"],
                         "outlook-web-access": ["entities/o/outlook-web-access.md"]},
        "alias_to_rels": {"owa": ["entities/o/outlook-web-access.md"],
                          "acme-cloud": ["entities/a/acme-cloud.md"]},
        "slug_identity_to_rels": {}}))
    monkeypatch.setenv("HERMES_DATA", str(tmp_path / "data"))
    m = _load(tmp_path)
    monkeypatch.setattr(m, "SELECTION_MANIFEST", tmp_path / "selection.json")
    assert m.entity_names() == {"acme-cloud", "outlook-web-access", "owa"}
    assert m.names_an_entity("concepts/o/OWA", m.entity_names())
    assert m.main() == 0
    capsys.readouterr()
    names = [key.split("/")[-1] for key in json.loads((tmp_path / "selection.json").read_text())["selected"]]
    assert names == ["credential-stuffing"]
    monkeypatch.setenv("HERMES_DATA", str(tmp_path / "nowhere"))
    assert m.entity_names() == set(), "no index, no names"
