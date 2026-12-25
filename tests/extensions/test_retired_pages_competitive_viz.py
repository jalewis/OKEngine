"""Retired pages and budgets in the competitive-analytics and viz lanes.

Seen on a live vault after it re-anchored on a new home company and retired its former framing:

- The Wardley map still drew the retired former-framing concepts: the builder read every concept
  file, and a retired page keeps its file (status: tombstoned).
- Competitor discovery proposed the former home company as a competitor; the watchlist had no way
  to exclude a company.
- Sector battle cards wrote nothing three runs running: six segments exhausted the run's twelve
  iterations gathering evidence before a single write.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
REPO = Path(__file__).resolve().parent.parent.parent
VIZ = REPO / "extensions" / "okengine.viz"
COMP = REPO / "extensions" / "okengine.competitive-analytics"


def _load(name, path, extra_path=None):
    if extra_path:
        sys.path.insert(0, str(extra_path))
    sys.modules.pop("comp_lib", None)
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


def _page(path: Path, fm: dict, body: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n" + body)


# --- the engine-wide spelling of "retired" -------------------------------------------------------

def _okf_is_tombstoned():
    sys.path.insert(0, str(REPO / "scripts" / "cron"))
    import okf_migrate
    return okf_migrate.is_tombstoned


@pytest.mark.parametrize("status", ["tombstoned", "Tombstoned", " tombstoned ", "open", "", None,
                                    "tombstoned-ish", "retired"])
def test_text_and_mapping_checks_agree_with_okf_migrate(status):
    canonical = _okf_is_tombstoned()({"status": status})
    comp = _load("comp_lib_under_test", COMP / "comp_lib.py")
    assert comp.is_tombstoned({"status": status}) == canonical
    wardley = _load("wardley_under_test", VIZ / "build_wardley_map.py")
    text = "---\nid: x\n" + (f"status: '{status}'\n" if status is not None else "") + "---\nbody\n"
    assert wardley._retired(text) == canonical


def test_a_body_line_saying_tombstoned_is_not_retirement():
    wardley = _load("wardley_under_test", VIZ / "build_wardley_map.py")
    assert not wardley._retired("---\nstatus: open\n---\nstatus: tombstoned\n---\n")
    assert not wardley._retired("no frontmatter\nstatus: tombstoned\n")


# --- Wardley map -----------------------------------------------------------------------------------

def _wardley_vault(tmp_path):
    w = tmp_path / "wiki"
    _page(w / "concepts" / "l" / "live-concept.md", {"type": "concept", "title": "Live concept"})
    _page(w / "concepts" / "o" / "old-frame.md",
          {"type": "concept", "title": "Old frame", "status": "tombstoned"},
          "[[concepts/o/old-sibling]]\n")
    _page(w / "concepts" / "o" / "old-sibling.md", {"type": "concept", "title": "Old sibling"})
    for i in range(3):
        _page(w / "entities" / "a" / f"e{i}.md", {"type": "entity"}, "[[concepts/l/live-concept]]\n")
    for i in range(4):  # retired referrers must not lift a live concept
        _page(w / "predictions" / f"p{i}.md", {"type": "prediction", "status": "tombstoned"},
              "[[concepts/o/old-sibling]]\n")
    return w


def test_wardley_never_draws_a_retired_concept(tmp_path, monkeypatch):
    w = _wardley_vault(tmp_path)
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    assert _load("wardley_under_test", VIZ / "build_wardley_map.py").main() == 0
    dash = (w / "dashboards" / "wardley.md").read_text()
    assert "live-concept" in dash
    assert "old-frame" not in dash, "a tombstoned concept was drawn on the map"


def test_wardley_ignores_links_from_retired_pages(tmp_path, monkeypatch):
    w = _wardley_vault(tmp_path)
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    assert _load("wardley_under_test", VIZ / "build_wardley_map.py").main() == 0
    fm = yaml.safe_load((w / "dashboards" / "wardley.md").read_text().split("---")[1])
    refs = {n["slug"]: n.get("refs") for n in fm["panel"]["nodes"]} if "panel" in fm else {}
    dash = (w / "dashboards" / "wardley.md").read_text()
    assert "old-sibling" not in dash or refs.get("old-sibling") in (0, None), refs
    assert ("old-frame", "old-sibling") not in {tuple(e) for e in fm.get("panel", {}).get("edges", [])}


def test_concept_enrich_skips_a_retired_concept(tmp_path, monkeypatch):
    c = tmp_path / "wiki" / "concepts"
    _page(c / "l" / "live.md", {"type": "concept", "title": "Live"}, "# live\n")
    _page(c / "o" / "old.md", {"type": "concept", "title": "Old", "status": "tombstoned"}, "# old\n")
    llm = types.ModuleType("llm_lib")

    class LLMError(Exception):
        pass
    llm.classify, llm.LLMError = (lambda text, labels, **kw: labels[0]), LLMError
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    monkeypatch.setenv("ENRICH_TIME_BUDGET", "300")
    monkeypatch.setitem(sys.modules, "llm_lib", llm)
    assert _load("enrich_under_test", VIZ / "enrich_concepts.py").main() == 0
    assert "viz_enriched" in (c / "l" / "live.md").read_text()
    assert "viz_enriched" not in (c / "o" / "old.md").read_text(), "a tombstoned concept was enriched"


# --- competitor discovery ---------------------------------------------------------------------------

def _discovery_vault(tmp_path, exclude=None):
    wl = {"home": "home-co", "segments": {"core": {"label": "Core", "competitors": ["tracked"],
                                                    "axes": {"x": "a", "y": "b"}}}}
    if exclude is not None:
        wl["exclude"] = exclude
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump(wl))
    e = tmp_path / "wiki" / "entities"
    _page(e / "home-co.md", {"type": "vendor", "sources": ["sources/s1"]})
    _page(e / "tracked.md", {"type": "vendor", "sources": ["sources/s1"]})
    _page(e / "acquired-co.md", {"type": "vendor", "title": "Acquired Co", "sources": ["sources/s1", "sources/s2"]})
    _page(e / "retired-co.md", {"type": "vendor", "status": "tombstoned", "sources": ["sources/s1"]})
    _page(e / "fresh-co.md", {"type": "vendor", "sources": ["sources/s1"]})
    _page(tmp_path / "wiki" / "sources" / "s1.md", {"type": "source"},
          "Top alternatives to Tracked: Acquired Co and Newbie Labs are popular choices.\n")


def _discover(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    m = _load("discover_under_test", COMP / "discover_competitors.py", COMP)
    assert m.main() == 0
    return (tmp_path / "wiki" / "dashboards" / "competitive" / "discovery.md").read_text()


def test_discovery_never_proposes_an_excluded_company(tmp_path, monkeypatch):
    _discovery_vault(tmp_path, exclude=["acquired-co"])
    d = _discover(tmp_path, monkeypatch)
    assert "entities/fresh-co" in d
    rows = [l for l in d.splitlines() if l.startswith("|")]
    assert not any("acquired-co" in l or l.startswith("| Acquired Co |") for l in rows), \
        "an excluded company was proposed"


def test_an_excluded_name_with_no_entity_is_not_mined(tmp_path, monkeypatch):
    _discovery_vault(tmp_path, exclude=["newbie-labs"])
    d = _discover(tmp_path, monkeypatch)
    assert "| Newbie Labs |" not in d, "an excluded company was proposed from source language"


def test_without_the_exclude_list_the_name_is_mined(tmp_path, monkeypatch):
    _discovery_vault(tmp_path)
    assert "| Newbie Labs |" in _discover(tmp_path, monkeypatch)


def test_without_the_exclude_list_the_company_is_proposed(tmp_path, monkeypatch):
    _discovery_vault(tmp_path)
    assert "entities/acquired-co" in _discover(tmp_path, monkeypatch)


def test_discovery_never_proposes_a_retired_entity(tmp_path, monkeypatch):
    _discovery_vault(tmp_path)
    assert "retired-co" not in _discover(tmp_path, monkeypatch)


# --- battle-card segment budget ---------------------------------------------------------------------

SEGS = {f"seg{i}": {"label": f"Seg {i}", "competitors": [f"c{i}"]} for i in range(6)}


def _cards(tmp_path, stamps: dict):
    d = tmp_path / "wiki" / "dashboards" / "competitive"
    for seg, fm in stamps.items():
        _page(d / f"battle-cards-{seg}.md", {"type": "dashboard", "title": seg, **fm}, "x\n")


def _comp(tmp_path, monkeypatch, per_run=None):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    if per_run is None:
        monkeypatch.delenv("BATTLE_CARD_SEGMENTS_PER_RUN", raising=False)
        monkeypatch.delenv("OKENGINE_COMPETITIVE_ANALYTICS_BATTLE_CARD_SEGMENTS_PER_RUN", raising=False)
    else:
        monkeypatch.setenv("OKENGINE_COMPETITIVE_ANALYTICS_BATTLE_CARD_SEGMENTS_PER_RUN", per_run)
    return _load("comp_lib_under_test", COMP / "comp_lib.py")


def test_missing_and_retired_cards_come_first_then_the_stalest(tmp_path, monkeypatch):
    _cards(tmp_path, {"seg0": {"last_updated": "2026-11-10T00:00:00Z"},
                      "seg1": {"last_updated": "2026-10-01T00:00:00Z"},
                      "seg2": {"last_updated": "2026-11-11T00:00:00Z", "status": "tombstoned"},
                      "seg3": {"updated": "2026-11-01"},
                      "seg5": {"last_updated": "2026-11-12T00:00:00Z"}})
    comp = _comp(tmp_path, monkeypatch)
    due, deferred = comp.segments_due(SEGS, "battle-cards", comp.segments_per_run())
    assert due == ["seg2", "seg4", "seg1"], due          # retired, missing, then the stalest
    assert deferred == ["seg3", "seg0", "seg5"], deferred


@pytest.mark.parametrize("raw,want", [(None, 3), ("6", 6), ("1", 1), ("0", 3), ("-2", 3), ("many", 3)])
def test_segments_per_run_config(tmp_path, monkeypatch, raw, want):
    assert _comp(tmp_path, monkeypatch, raw).segments_per_run() == want


def test_the_battle_card_gate_digests_only_the_due_segments(tmp_path, monkeypatch, capsys):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": SEGS}))
    _comp(tmp_path, monkeypatch, "2")
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    gate = _load("battle_gate_under_test", COMP / "select_sector_battle_cards.py", COMP)
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert "## segment `seg0`" in out and "## segment `seg1`" in out
    assert "## segment `seg2`" not in out, "the gate digested more segments than one run can write"
    assert "deferred to a later run" in out and '"wakeAgent": true' in out


def test_the_manifest_declares_the_budget():
    mani = yaml.safe_load((COMP / "extension.yaml").read_text())
    assert mani["config"]["battle_card_segments_per_run"]["default"] == "3"


def test_the_battle_card_gate_skips_without_segments(tmp_path, monkeypatch, capsys):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": {}}))
    _comp(tmp_path, monkeypatch)
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    gate = _load("battle_gate_under_test", COMP / "select_sector_battle_cards.py", COMP)
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert "SKIP" in out and '"wakeAgent": false' in out


def test_the_battle_card_gate_digests_every_segment_within_budget(tmp_path, monkeypatch, capsys):
    segs = {"core": {"label": "Core", "competitors": ["ghost", "acme"]}}   # missing first: it must not end the segment
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": segs}))
    _page(tmp_path / "wiki" / "entities" / "a" / "acme.md", {"type": "vendor"},
          "".join(f"- move {i}\n" for i in range(1, 6)) + "- shipped a pricing benchmark\n")
    _comp(tmp_path, monkeypatch)
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    gate = _load("battle_gate_under_test", COMP / "select_sector_battle_cards.py", COMP)
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert "deferred to a later run" not in out
    assert "## segment `core` — Core (2 competitors)" in out
    assert "[[entities/a/acme]]" in out
    assert [l.strip() for l in out.splitlines() if l.strip().startswith("· ")] == \
        [f"· move {i}" for i in range(1, 5)], "the digest carries exactly four activity lines"
    assert "`ghost` — no entity page yet" in out


def test_frontmatter_reader_tolerates_unreadable_and_non_mapping_pages(tmp_path, monkeypatch):
    comp = _comp(tmp_path, monkeypatch)
    (tmp_path / "dir.md").mkdir()
    assert comp.read_frontmatter(tmp_path / "dir.md") == {}
    (tmp_path / "list.md").write_text("---\n- a\n- b\n---\nbody\n")
    assert comp.read_frontmatter(tmp_path / "list.md") == {}
    (tmp_path / "none.md").write_text("no frontmatter\n")
    assert comp.read_frontmatter(tmp_path / "none.md") == {}


def test_an_unstamped_card_sorts_as_due(tmp_path, monkeypatch):
    _cards(tmp_path, {"seg0": {}})
    comp = _comp(tmp_path, monkeypatch)
    assert comp.dashboard_updated(tmp_path / "wiki" / "dashboards" / "competitive" / "battle-cards-seg0.md") == ""


def test_the_battle_card_gate_runs_as_a_script(tmp_path, monkeypatch, capsys):
    import runpy
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": {}}))
    _comp(tmp_path, monkeypatch)
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    sys.modules.pop("comp_lib", None)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(COMP / "select_sector_battle_cards.py"), run_name="__main__")
    assert exc.value.code == 0
    assert '"wakeAgent": false' in capsys.readouterr().out


def test_the_quadrant_gate_runs_as_a_script(tmp_path, monkeypatch, capsys):
    import runpy
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": {}}))
    _comp(tmp_path, monkeypatch)
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    sys.modules.pop("comp_lib", None)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(COMP / "select_competitor_quadrants.py"), run_name="__main__")
    assert exc.value.code == 0, "the script guard must run main() and exit with its status"
    assert '"wakeAgent": false' in capsys.readouterr().out


@pytest.mark.parametrize("exclude", [None, ["rc-holdings"]])
def test_a_retired_company_named_in_sources_is_never_proposed_by_mining(tmp_path, monkeypatch, exclude):
    """Re-verification of v0.15.23 (C1): dropping tombstoned entities also dropped their NAMES from
    the known set, so source-language mining proposed the retired company as a brand-new one —
    with or without an `exclude:` entry whose slug differs from the title. v0.15.22 did not."""
    _discovery_vault(tmp_path, exclude=exclude)
    e = tmp_path / "wiki" / "entities"
    _page(e / "rc-holdings.md", {"type": "vendor", "title": "Retired Cloud", "status": "tombstoned",
                                   "sources": ["sources/s1"]})
    _page(tmp_path / "wiki" / "sources" / "s3.md", {"type": "source"},
          "Top alternatives to Tracked: many teams switch to Retired Cloud or Newbie Labs.\n")
    d = _discover(tmp_path, monkeypatch)
    rows = [l for l in d.splitlines() if l.startswith("|")]
    assert any("Newbie Labs" in l for l in rows), "mining must still propose a genuinely new company"
    proposed = [l.split("|")[1].strip() for l in rows if l.count("|") > 2]
    assert "Retired Cloud" not in proposed, "a retired company was proposed from source language"
    assert not any("[[entities/rc-holdings" in l.split("|")[2] for l in rows if l.count("|") > 3), \
        "a retired company was proposed from the entity graph"


# --- quadrant segment budget ------------------------------------------------------------------------
# A live six-segment watchlist: the quadrant run rewrote one segment a week, and a segment's chart
# went three weeks without a refresh, so competitors added to it never appeared.

def _quadrant_gate(tmp_path, monkeypatch, per_run=None):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": SEGS}))
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    monkeypatch.delenv("QUADRANT_SEGMENTS_PER_RUN", raising=False)
    if per_run is None:
        monkeypatch.delenv("OKENGINE_COMPETITIVE_ANALYTICS_QUADRANT_SEGMENTS_PER_RUN", raising=False)
    else:
        monkeypatch.setenv("OKENGINE_COMPETITIVE_ANALYTICS_QUADRANT_SEGMENTS_PER_RUN", per_run)
    return _load("quadrant_gate_under_test", COMP / "select_competitor_quadrants.py", COMP)


def test_the_quadrant_gate_takes_the_stalest_segments_first(tmp_path, monkeypatch, capsys):
    d = tmp_path / "wiki" / "dashboards" / "competitive"
    for seg, stamp in {"seg0": "2026-12-14", "seg1": "2026-12-07", "seg2": "2026-11-23",
                       "seg3": "2026-12-14", "seg5": "2026-11-30"}.items():
        _page(d / f"quadrant-{seg}.md", {"type": "dashboard", "title": seg, "updated": stamp}, "x\n")
    _page(d / "battle-cards-seg0.md", {"type": "dashboard", "title": "old", "updated": "2020-01-01"}, "x\n")
    gate = _quadrant_gate(tmp_path, monkeypatch)
    assert gate.main() == 0
    out = capsys.readouterr().out
    digested = [s for s in SEGS if f"## segment `{s}`" in out]
    assert digested == ["seg2", "seg4", "seg5"], f"due segments were {digested}"   # by quadrant age, not card age
    assert "this run: 3 segment(s) — seg4, seg2, seg5" in out
    assert "deferred to a later run (fresher quadrants): seg1, seg0, seg3" in out
    assert '"wakeAgent": true' in out


def test_the_quadrant_budget_is_its_own_setting(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OKENGINE_COMPETITIVE_ANALYTICS_BATTLE_CARD_SEGMENTS_PER_RUN", "6")
    gate = _quadrant_gate(tmp_path, monkeypatch, "1")
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert sum(f"## segment `{s}`" in out for s in SEGS) == 1
    comp = _load("comp_lib_under_test", COMP / "comp_lib.py")
    assert comp.segments_per_run(lane="quadrant") == 1
    assert comp.segments_per_run() == 6, "the battle-card budget must not read the quadrant setting"
    monkeypatch.setenv("QUADRANT_SEGMENTS_PER_RUN", "2")
    assert comp.segments_per_run(lane="quadrant") == 2, "the short env name wins, as for battle cards"


def test_every_segment_fits_one_run_when_the_watchlist_is_small(tmp_path, monkeypatch, capsys):
    gate = _quadrant_gate(tmp_path, monkeypatch, "6")
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert all(f"## segment `{s}`" in out for s in SEGS)
    assert "deferred to a later run" not in out


def test_the_manifest_declares_the_quadrant_budget():
    mani = yaml.safe_load((COMP / "extension.yaml").read_text())
    assert mani["config"]["quadrant_segments_per_run"]["default"] == "3"


def test_the_quadrant_gate_skips_without_segments(tmp_path, monkeypatch, capsys):
    gate = _quadrant_gate(tmp_path, monkeypatch)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": {}}))
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert "SKIP" in out and '"wakeAgent": false' in out and "## segment" not in out


def test_the_quadrant_digest_places_known_competitors_and_flags_missing_ones(tmp_path, monkeypatch, capsys):
    gate = _quadrant_gate(tmp_path, monkeypatch)
    segs = {"core": {"label": "Core", "competitors": ["ghost", "acme"], "axes": {"x": "depth", "y": "reach"}}}
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump({"segments": segs}))
    _page(tmp_path / "wiki" / "entities" / "a" / "acme.md", {"type": "vendor", "updated": "2026-12-01"},
          "- shipped a pricing benchmark\n")
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert "## segment `core` — Core · axes: x=depth  y=reach (2 competitors)" in out
    assert "`ghost` — NO entity page yet" in out, "a missing page must be flagged, not positioned"
    assert "`[[entities/a/acme]]` (vendor) updated=2026-12-01" in out
    assert "· shipped a pricing benchmark" in out


# --- the home company on quadrants and battle cards (okengine#1142) --------------------------------
# A live watchlist named its home company, but only discovery read it: none of nine quadrant charts
# placed the company every segment is defined against, and battle cards had nothing to compare to.

def _home_gate(tmp_path, monkeypatch, script, wl):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "competitive-watchlist.yaml").write_text(yaml.safe_dump(wl))
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    monkeypatch.setenv("WATCHLIST_PATH", str(tmp_path / "config" / "competitive-watchlist.yaml"))
    for var in ("QUADRANT_SEGMENTS_PER_RUN", "OKENGINE_COMPETITIVE_ANALYTICS_QUADRANT_SEGMENTS_PER_RUN",
                "BATTLE_CARD_SEGMENTS_PER_RUN", "OKENGINE_COMPETITIVE_ANALYTICS_BATTLE_CARD_SEGMENTS_PER_RUN"):
        monkeypatch.delenv(var, raising=False)
    gate = _load(f"home_gate_{script}", COMP / script, COMP)
    assert gate.main() == 0
    return gate


HOME_WL = {"home": "vendor/h/home-co",
           "segments": {"core": {"label": "Core", "competitors": ["vendor/h/home-co", "vendor/a/acme"],
                                 "axes": {"x": "depth", "y": "reach"}}}}


def _home_pages(tmp_path):
    _page(tmp_path / "wiki" / "entities" / "h" / "o" / "home-co.md", {"type": "vendor", "updated": "2026-12-10"},
          "".join(f"- home move {i}\n" for i in range(1, 6)))
    _page(tmp_path / "wiki" / "entities" / "a" / "acme.md", {"type": "vendor", "updated": "2026-12-01"},
          "- shipped a pricing benchmark\n")


def test_the_quadrant_digest_plots_the_home_company_once(tmp_path, monkeypatch, capsys):
    _home_pages(tmp_path)
    _home_gate(tmp_path, monkeypatch, "select_competitor_quadrants.py", HOME_WL)
    out = capsys.readouterr().out
    assert "panel node with `home: true`" in out, "the agent is never told to plot the home company"
    assert out.count("## home company `[[entities/h/o/home-co]]` (vendor) updated=2026-12-10") == 1
    assert [l.strip() for l in out.splitlines() if l.strip().startswith("· home move")] == \
        [f"· home move {i}" for i in range(1, 4)], "the home digest carries three activity lines"
    assert "## segment `core` — Core · axes: x=depth  y=reach (1 competitors)" in out, \
        "a home company listed in a segment must not count as its competitor"
    assert "  - `[[entities/h/o/home-co]]`" not in out, "the home company was digested as a competitor"
    assert "  - `[[entities/a/acme]]` (vendor) updated=2026-12-01" in out
    assert out.index("## home company") < out.index("## segment `core`")


def test_the_battle_card_digest_compares_against_the_home_company(tmp_path, monkeypatch, capsys):
    _home_pages(tmp_path)
    _home_gate(tmp_path, monkeypatch, "select_sector_battle_cards.py", HOME_WL)
    out = capsys.readouterr().out
    assert "differentiator against it" in out and "Write no card for the home company itself" in out
    assert out.count("## home company `[[entities/h/o/home-co]]` (vendor) updated=2026-12-10") == 1
    assert [l.strip() for l in out.splitlines() if l.strip().startswith("· home move")] == \
        [f"· home move {i}" for i in range(1, 5)], "the battle-card home digest carries four activity lines"
    assert "## segment `core` — Core (1 competitors)" in out
    assert "  - `[[entities/h/o/home-co]]`" not in out


@pytest.mark.parametrize("script", ["select_competitor_quadrants.py", "select_sector_battle_cards.py"])
def test_a_home_company_without_a_page_is_a_gap_not_a_position(tmp_path, monkeypatch, capsys, script):
    wl = {"home": "vendor/g/ghost-home", "segments": {"core": {"label": "Core", "competitors": []}}}
    _home_gate(tmp_path, monkeypatch, script, wl)
    out = capsys.readouterr().out
    assert "## home company `vendor/g/ghost-home` — NO entity page yet (note the gap; don't place it)" in out
    assert "[[entities/" not in out


@pytest.mark.parametrize("script", ["select_competitor_quadrants.py", "select_sector_battle_cards.py"])
@pytest.mark.parametrize("home", [None, "", "   ", 42, ["vendor/h/home-co"]])
def test_without_a_home_company_the_digest_is_unchanged(tmp_path, monkeypatch, capsys, script, home):
    _home_pages(tmp_path)
    wl = {"segments": HOME_WL["segments"]} if home is None else {**HOME_WL, "home": home}
    _home_gate(tmp_path, monkeypatch, script, wl)
    out = capsys.readouterr().out
    assert "home company" not in out
    assert "(2 competitors)" in out and "  - `[[entities/h/o/home-co]]`" in out, \
        "without a home company every listed competitor stays a competitor"


@pytest.mark.parametrize("wl,want", [({"home": " vendor/h/home-co "}, "vendor/h/home-co"), ({"home": None}, ""),
                                     ({}, ""), (None, ""), (["home"], ""), ({"home": 7}, "")])
def test_home_entity_reads_only_a_named_company(tmp_path, monkeypatch, wl, want):
    assert _comp(tmp_path, monkeypatch).home_entity(wl) == want


def test_home_digest_is_empty_without_a_home_company(tmp_path, monkeypatch):
    assert _comp(tmp_path, monkeypatch).home_digest("") == []


def test_the_quadrant_prompt_asks_for_the_home_node():
    text = (COMP / "prompts" / "quadrants.md").read_text()
    assert "home: true" in text and "Mark no competitor `home`" in text


def test_activity_comes_from_the_page_body_not_its_frontmatter_lists(tmp_path, monkeypatch):
    """Live: every digest's "activity" for a company was its aliases and tags, because the bullet
    scan read the frontmatter's YAML lists before the body."""
    _page(tmp_path / "wiki" / "entities" / "a" / "acme.md",
          {"type": "vendor", "aliases": ["AcmeCo"], "tags": ["pricing", "renewals"]},
          "## Recent\n- launched renewal benchmarks\n* signed a reseller\n")
    s = _comp(tmp_path, monkeypatch).entity_summary("vendor/a/acme")
    assert s["activity"] == ["launched renewal benchmarks", "signed a reseller"], s["activity"]


def test_activity_of_a_page_without_frontmatter_is_its_bullets(tmp_path, monkeypatch):
    p = tmp_path / "wiki" / "entities" / "a" / "acme.md"
    p.parent.mkdir(parents=True)
    p.write_text("- launched renewal benchmarks\n")
    s = _comp(tmp_path, monkeypatch).entity_summary("vendor/a/acme")
    assert s["activity"] == ["launched renewal benchmarks"] and s["type"] is None


def test_quadrant_prompt_asks_for_cell_names_and_evidence_notes():
    """okengine#1151: the ECharts quadrant labels each cell from `panel.quadrants` and shows a node's
    `note` on hover. The chart module reads exactly these keys; a renamed key would draw unnamed
    cells and empty tooltips with no error anywhere."""
    text = (COMP / "prompts" / "quadrants.md").read_text()
    assert "quadrants: {top_left:" in text
    for key in ("top_right:", "bottom_left:", "bottom_right:"):
        assert key in text, key
    assert "note: <one line" in text
    charts = (Path(__file__).resolve().parents[2] / "okengine-charts" / "okengine-charts.js").read_text()
    for key in ("q.top_left", "q.top_right", "q.bottom_left", "q.bottom_right", "n.note"):
        assert key in charts, f"the chart module no longer reads {key}"
