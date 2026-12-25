"""emerging_topics: surface stories the corpus covers that the wiki has no hub for (okengine#1157).

The fixture vault reproduces the production cases from okcti's 2026-12-19 replay:

* a new story ("Agentic Offensive Frameworks") carried by many publishers in the last week, with no
  hub page, must be flagged ``missing`` and ``surge``;
* a named tool ("ARTEX") with a one-line entity page, covered steadily all month, must be flagged
  ``thin`` and ``sustained``;
* everyday vocabulary that is common in the background ("public sector"), a story with a substantial
  hub, a story contained in a concept alias, and one publisher's many pages must NOT be flagged.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "scripts" / "cron" / "emerging_topics.py"
AS_OF = date(2026, 12, 5)


def _load(vault: Path, monkeypatch, **env):
    monkeypatch.setenv("WIKI_PATH", str(vault))
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    sys.path.insert(0, str(MOD.parent))
    sys.modules.pop("emerging_topics_t", None)
    spec = importlib.util.spec_from_file_location("emerging_topics_t", MOD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _source(wiki: Path, day: date, slug: str, title: str, publisher: str, body: str = "") -> Path:
    path = wiki / "sources" / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: source\ntitle: '{title}'\npublisher: {publisher}\n---\n# {title}\n\n{body}\n",
                    encoding="utf-8")
    return path


def _page(wiki: Path, rel: str, text: str) -> None:
    path = wiki / f"{rel}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _vault(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    # Background (31-120 days before AS_OF): everyday vocabulary from many outlets, so words like
    # "public", "budgets" or "critical" are common in this vault's own corpus, as in production.
    everyday = ("public sector budgets tighten as critical infrastructure providers reach new "
                "returns while variants multiply and intrusions spread across every sector")
    for i in range(80):
        day = AS_OF - timedelta(days=31 + i)
        _source(wiki, day, f"bg-{i}", f"Public sector agencies update policy {i}", f"outlet{i % 20}",
                everyday)
    # A story: many publishers in the last week, nothing earlier, no hub.
    for i in range(6):
        _source(wiki, AS_OF - timedelta(days=i), f"aof-{i}",
                "Agentic Offensive Frameworks reach critical infrastructure", f"press{i}",
                "agentic offensive frameworks automate intrusions")
    # A named tool: steady all month from 13 publishers; its entity page is one line.
    for i in range(13):
        _source(wiki, AS_OF - timedelta(days=2 * i + 1), f"artex-{i}",
                f"ARTEX intrusions spread to new sector {i}", f"wire{i}", "ARTEX framework abuse")
    _page(wiki, "entities/a/r/artex", "---\ntype: tool\ntitle: ARTEX\n---\nAn agentic framework.\n")
    # Everyday words surging in the window: common in the background, so not a story.
    for i in range(6):
        _source(wiki, AS_OF - timedelta(days=i), f"ps-{i}", "Public sector budgets tighten",
                f"daily{i}", "public sector")
    # A story with a substantial hub: dropped.
    for i in range(6):
        _source(wiki, AS_OF - timedelta(days=i), f"zl-{i}", "ZetaLocker ransomware returns",
                f"mag{i}", "zetalocker")
    _page(wiki, "concepts/z/e/zetalocker", "---\ntype: concept\ntitle: ZetaLocker\n---\n" + "Detail. " * 80)
    # A story whose name is inside a concept alias: covered, dropped.
    for i in range(6):
        _source(wiki, AS_OF - timedelta(days=i), f"qs-{i}", "Quasar Stealer variants multiply",
                f"blog{i}", "quasar stealer")
    _page(wiki, "concepts/i/n/infostealer-families", "---\ntype: concept\ntitle: Infostealer families\n"
          "aliases: [Quasar Stealer]\n---\n" + "Detail. " * 80)
    # One publisher's many pages: never a surge.
    for i in range(10):
        _source(wiki, AS_OF - timedelta(days=i % 5), f"ob-{i}", f"OmegaBotnet grows again {i}",
                "single-wire", "omegabotnet")
    # Hostile layout: an impossible date partition and an undated page.
    _page(wiki, "sources/2024/12/00/bad-day", "---\ntitle: 'Agentic Offensive Frameworks'\n---\n")
    _page(wiki, "sources/loose/undated", "---\ntitle: 'Agentic Offensive Frameworks'\n---\nno date\n")
    return tmp_path


def test_flags_new_story_without_hub_and_thin_named_tool(tmp_path, monkeypatch):
    m = _load(_vault(tmp_path), monkeypatch)
    rows = {row["term"]: row for row in m.detect(AS_OF)}

    aof = rows.get("agentic offensive framework")
    assert aof, f"the new story must be flagged; got {sorted(rows)}"
    assert aof["hub"] == "missing" and "surge" in aof["signals"]
    assert aof["publishers_recent"] == 6 and aof["publishers_background"] == 0
    assert aof["slug"] == "agentic-offensive-framework"
    assert aof["sources"] and all(rel.startswith("sources/2026/12/") for rel in aof["sources"])

    artex = rows.get("artex")
    assert artex, f"a thin hub carried by 13 publishers must be flagged; got {sorted(rows)}"
    assert artex["hub"] == "thin" and artex["hub_path"] == "entities/a/r/artex"
    assert "sustained" in artex["signals"]


def test_does_not_flag_background_words_real_hubs_aliases_or_one_publisher(tmp_path, monkeypatch):
    m = _load(_vault(tmp_path), monkeypatch)
    terms = {row["term"] for row in m.detect(AS_OF)}
    assert "public sector" not in terms, "everyday background vocabulary is not a story"
    assert "zetalocker" not in terms, "a substantial hub page covers it"
    assert "quasar stealer" not in terms, "a concept alias covers it"
    assert "omegabotnet" not in terms, "one publisher's pages never make a surge"
    assert not any(("offensive" in t or "artex" in t) and t not in ("agentic offensive framework", "artex")
                   for t in terms), f"other phrasings of a flagged story are folded into it: {terms}"
    assert not any(t.startswith(("zetalocker ", "quasar ")) for t in terms), \
        "a term that extends a distinctive hub name is that hub's story"


def test_title_terms_keep_names_and_drop_noise(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    terms = m.title_terms("Hackers Use ARTEX and HexStrike in November 2026 Attacks on FortiWeb")
    assert {"artex", "hexstrike", "fortiweb"} <= terms
    assert "hacker" not in terms and "november" not in terms and "2026" not in terms
    assert not any(t.endswith(" attack") or t.startswith("hacker ") for t in terms)
    assert "akamai 2026 outage" not in m.title_terms("Akamai 2026 Outage"), "a date inside a run is noise"
    assert m.stem("frameworks") == "framework" and m.stem("access") == "access" and m.stem("bus") == "bus"
    assert m.stem("nemesiis") == "nemesiis" and m.stem("analysis") == "analysis" and m.stem("virus") == "virus"


def test_dates_publishers_and_pruning(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    assert m._path_date(("2026", "12", "05")) == date(2026, 12, 5)
    assert m._path_date(("2024", "12", "00")) is None
    assert m._path_date(("loose",)) is None
    assert m._path_date(("feed", "2026", "12", "05")) == date(2026, 12, 5), "partition below a prefix"
    from datetime import datetime
    assert m._as_date(datetime(2026, 3, 4, 5, 6)) == date(2026, 3, 4)
    assert m._as_date("2026-11-30T10:00:00Z") == date(2026, 11, 30)
    assert m._as_date(date(2026, 1, 2)) == date(2026, 1, 2)
    assert m._as_date("not a date") is None
    assert m._prunable(("2025",), date(2026, 8, 1)) is True
    assert m._prunable(("2026",), date(2026, 8, 1)) is False
    assert m._prunable(("2026", "07"), date(2026, 8, 1)) is True
    assert m._prunable(("2026", "08"), date(2026, 8, 1)) is False
    assert m._prunable(("2026", "07", "31"), date(2026, 8, 1)) is False, "day dirs are filtered per file"
    assert m._prunable(("loose",), date(2026, 8, 1)) is False
    assert m._publisher({"publisher": " CISA "}, "x") == "cisa"
    assert m._publisher({"url": "https://www.example.org/a/b"}, "x") == "www.example.org"
    assert m._publisher({}, "sources/x") == "unknown:sources/x"


def test_undated_source_uses_frontmatter_published(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    _page(wiki, "sources/flat/item", "---\ntitle: T\npublisher: p\npublished: 2026-12-04\n---\nbody\n")
    _page(wiki, "sources/flat/old", "---\ntitle: T\npublisher: p\npublished: 2025-01-01\n---\nbody\n")
    _page(wiki, "sources/flat/INDEX", "---\ntitle: Index\npublished: 2026-12-04\n---\n")
    (wiki / "sources" / "flat" / "notes.txt").write_text("not a page")
    (wiki / "sub").mkdir()
    (wiki / "sub" / "schema.yaml").write_text("types: {}\n")
    _page(wiki, "sub/sources/2026/12/03/guest", "---\ntitle: Guest\npublisher: g\n---\nbody\n")
    m = _load(tmp_path, monkeypatch)
    rels = sorted(s["rel"] for s in m.collect_sources(AS_OF))
    assert rels == ["sources/flat/item", "sub/sources/2026/12/03/guest"], \
        "INDEX pages, non-pages and old pages are skipped; a sub-domain's sources count"


def test_rare_word_and_fragment_rules(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    df = {"public": 50, "sector": 40, "artex": 0}
    assert m._has_rare_word("artex", df, 100) is True
    assert m._has_rare_word("public sector", df, 100) is False
    assert m._has_rare_word("anything", {}, 0) is True, "no background yet: nothing is common"
    rows = [{"term": "alto network", "publishers": ["a", "b", "c"], "rare_words": 1, "publishers_window": 3},
            {"term": "palo alto network", "publishers": ["a", "b", "c"], "rare_words": 2,
             "publishers_window": 3},
            {"term": "alto", "publishers": ["a", "x", "y", "z"], "rare_words": 1, "publishers_window": 4},
            {"term": "zeta", "publishers": ["a", "b", "c"], "rare_words": 1, "publishers_window": 3}]
    kept = [row["term"] for row in m._merge_stories(rows)]
    assert kept == ["palo alto network", "alto", "zeta"], \
        "same publishers + a shared word = one story; disjoint words or publishers stay separate"


def test_hub_status_rules(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    _page(wiki, "cves/2026/12/00/CVE-2026-142748", "---\ntype: cve\n---\nshort\n")
    _page(wiki, "entities/m/i/microsoft", "---\ntype: org\n---\n" + "Detail. " * 80)
    _page(wiki, "entities/a/k/akira-ransomware", "---\ntype: actor\n---\n" + "Detail. " * 80)
    _page(wiki, "concepts/INDEX", "---\ntitle: Index Of Things\n---\n")
    _page(wiki, "concepts/_archive/old-thing", "---\ntitle: Retired Thing\n---\n")
    _page(wiki, "concepts/n/u/null-alias", "---\ntitle: '!!!'\naliases: [null, Nullish]\n---\n")
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="concepts,entities,cves,absent")
    exact, covered, _word_hubs = m.hub_index()
    assert "index of thing" not in exact and "retired thing" not in exact, "INDEX and _archive are not hubs"
    assert "nullish" in exact, "a null alias is skipped, the rest still index"
    rare = lambda word: word != "microsoft"  # noqa: E731 — "microsoft" is common in this corpus
    status, path = m.hub_status("cve-2026-142748", exact, covered, rare)
    assert status == "thin" and path.name == "CVE-2026-142748.md", "hyphenated ids match their page"
    assert m.hub_status("microsoft iis", exact, covered, rare) == ("missing", None), \
        "a common word's page does not cover a longer story"
    assert m.hub_status("akira ransomware", exact, covered, rare)[0] == "hub"
    assert m.hub_status("akira ransomware gang", exact, covered, rare) == ("covered", None)
    assert m.hub_status("ransomware", exact, covered, rare) == ("covered", None), "inside a hub name"


def test_hub_namespaces_default_and_override(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    for ns in ("entities", "cves", "sources", "dashboards", "_archive", "sub"):
        (wiki / ns).mkdir(parents=True)
    (wiki / "sub" / "schema.yaml").write_text("types: {}\n")
    m = _load(tmp_path, monkeypatch)
    assert m.hub_namespaces() == ["cves", "entities"]
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="concepts, entities")
    assert m.hub_namespaces() == ["concepts", "entities"]


def test_main_writes_dashboard_and_sidecar_and_never_wakes(tmp_path, monkeypatch, capsys):
    m = _load(_vault(tmp_path), monkeypatch, EMERGING_AS_OF=AS_OF.isoformat())
    assert m.main([]) == 0
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1]) == {"wakeAgent": False}
    dashboard = (tmp_path / "wiki" / "dashboards" / "emerging-topics.md").read_text()
    assert "type: dashboard" in dashboard and "| agentic offensive framework | missing |" in dashboard
    assert "thin: [[entities/a/r/artex]]" in dashboard
    payload = json.loads((tmp_path / "wiki" / "dashboards" / ".emerging-topics.json").read_text())
    assert payload["api"] == 1 and payload["as_of"] == AS_OF.isoformat()
    assert {row["term"] for row in payload["topics"]} >= {"agentic offensive framework", "artex"}


def test_empty_vault_renders_a_quiet_dashboard(tmp_path, monkeypatch, capsys):
    m = _load(tmp_path, monkeypatch, EMERGING_AS_OF=AS_OF.isoformat())
    assert m.main([]) == 0
    dashboard = (tmp_path / "wiki" / "dashboards" / "emerging-topics.md").read_text()
    assert "No surging or sustained topic lacks a hub." in dashboard


def test_load_sidecar_rejects_stale_malformed_and_foreign(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    path = tmp_path / "side.json"
    assert m.load_sidecar(path, AS_OF) == [], "absent"
    path.write_text("{not json")
    assert m.load_sidecar(path, AS_OF) == [], "malformed"
    path.write_text(json.dumps({"api": 2, "as_of": AS_OF.isoformat(), "topics": [{}]}))
    assert m.load_sidecar(path, AS_OF) == [], "unknown api"
    path.write_text(json.dumps({"api": 1, "as_of": "2026-11-01", "topics": [{"term": "x"}]}))
    assert m.load_sidecar(path, AS_OF) == [], "stale"
    path.write_text(json.dumps({"api": 1, "as_of": AS_OF.isoformat(), "topics": "x"}))
    assert m.load_sidecar(path, AS_OF) == [], "topics not a list"
    path.write_text(json.dumps({"api": 1, "as_of": AS_OF.isoformat(), "topics": [{"term": "x"}, 3]}))
    assert m.load_sidecar(path, AS_OF) == [{"term": "x"}]
    path.write_text(json.dumps(["x"]))
    assert m.load_sidecar(path, AS_OF) == []


def test_unreadable_pages_are_skipped(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    hub = wiki / "concepts" / "x" / "broken.md"
    _page(wiki, "concepts/x/broken", "---\ntype: concept\n---\nbody\n")
    src = _source(wiki, AS_OF, "s", "Title", "p")
    m = _load(tmp_path, monkeypatch)
    original_open, original_read = Path.open, Path.read_text

    def deny_open(self, *a, **k):
        if self == src:
            raise OSError("denied")
        return original_open(self, *a, **k)

    def deny_read(self, *a, **k):
        if self == hub:
            raise OSError("denied")
        return original_read(self, *a, **k)

    monkeypatch.setattr(Path, "open", deny_open)
    monkeypatch.setattr(Path, "read_text", deny_read)
    assert m.collect_sources(AS_OF) == []
    exact, _covered, _word_hubs = m.hub_index()
    assert exact.get("broken") == hub, "slug still indexes when the head is unreadable"
    assert m.body_chars(hub) == 0
    assert m.parse_frontmatter("---\n: [\n---\n") == {}
    assert m.parse_frontmatter("no frontmatter") == {}
    assert m.parse_frontmatter("---\n- a\n---\n") == {}


@pytest.mark.parametrize("bad", ["", "not-a-date"])
def test_as_of_falls_back_to_today(tmp_path, monkeypatch, capsys, bad):
    m = _load(tmp_path, monkeypatch, EMERGING_AS_OF=bad)
    assert m.main([]) == 0
    assert f"as of {date.today().isoformat()}" in capsys.readouterr().out


def test_as_of_argument_and_unknown_argument(tmp_path, monkeypatch, capsys):
    m = _load(tmp_path, monkeypatch)
    assert m.main(["--as-of", "2026-12-01"]) == 0
    assert "as of 2026-12-01" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        m.main(["--bogus"])
    assert exc.value.code == 2


def test_top_stories_include_hubbed_stories_and_reuse_one_scan(tmp_path, monkeypatch):
    """okengine#1158 reads the period's biggest stories whatever their hub status."""
    m = _load(_vault(tmp_path), monkeypatch)
    stories = [row["term"] for row in m.top_stories(AS_OF, 10)]
    assert "zetalocker" in stories, "a story with a full hub page is still a top story"
    assert "agentic offensive framework" in stories and "artex" in stories
    assert "quasar stealer" in stories, "an alias-named hub is a hub, not a fragment"
    assert not any(t.startswith("zetalocker ") for t in stories), "fragments of a hub story fold in"
    assert m.top_stories(AS_OF, 1)[0]["publishers_recent"] >= 6

    wide = m.collect_sources(AS_OF)
    later = AS_OF + timedelta(days=3)
    assert [r["term"] for r in m.detect(AS_OF, wide)] == [r["term"] for r in m.detect(AS_OF)]
    assert all(r["publishers_recent"] <= 6 for r in m.top_stories(later, 10, wide)), \
        "ages are recomputed for the requested day"
    assert m.top_stories(AS_OF - timedelta(days=200), 5, wide) == [], "nothing before the corpus"


# ---------------------------------------------------------------------------
# Boundary contracts (main's mutation run, okengine#1157 follow-up).
# Synthetic corpora go straight to score(): ages 0-1 are recent, 2-3 earlier in the window and
# 4-11 background, under the BAND settings, so every threshold can be hit exactly.

BAND = {"EMERGING_RECENT_DAYS": 2, "EMERGING_WINDOW_DAYS": 4, "EMERGING_BACKGROUND_DAYS": 8,
        "EMERGING_RARE_TOKEN_PCT": 101, "EMERGING_SURGE_MIN_PUBLISHERS": 2, "EMERGING_SURGE_RATIO": 2,
        "EMERGING_SURGE_NOVELTY": 2, "EMERGING_SUSTAINED_MIN_PUBLISHERS": 3,
        "EMERGING_SUSTAINED_NOVELTY": 3, "EMERGING_MIN_TITLES": 2}


def _src(age: int, publisher: str, word: str = "zorblax", title: str | None = None) -> dict:
    return {"date": (AS_OF - timedelta(days=age)).isoformat(), "publisher": publisher,
            "title": word.upper() if title is None else title, "text": f" {word} ",
            "rel": f"sources/{publisher}-{age}-{word}"}


def _corpus(recent=(), earlier=(), background=(), word="zorblax") -> list[dict]:
    """Recent sources sit at age 1, earlier at exactly RECENT_DAYS, background at exactly WINDOW_DAYS."""
    return ([_src(1, p, word) for p in recent] + [_src(2, p, word) for p in earlier]
            + [_src(4, p, word) for p in background])


def _row(tmp_path, monkeypatch, sources, **overrides):
    m = _load(tmp_path, monkeypatch, **{**BAND, **overrides})
    rows = [row for row in m.score(AS_OF, sources) if row["term"] == "zorblax"]
    return rows[0] if rows else None


def test_documented_defaults_match_the_code(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    import re
    documented = {name: float(value) for name, value in re.findall(r"(EMERGING_[A-Z_]+) \(([\d.]+)\)", m.__doc__)}
    constants = {"EMERGING_RECENT_DAYS": m.RECENT_DAYS, "EMERGING_WINDOW_DAYS": m.WINDOW_DAYS,
                 "EMERGING_BACKGROUND_DAYS": m.BACKGROUND_DAYS, "EMERGING_SURGE_MIN_PUBLISHERS": m.SURGE_MIN,
                 "EMERGING_SURGE_RATIO": m.SURGE_RATIO, "EMERGING_SURGE_NOVELTY": m.SURGE_NOVELTY,
                 "EMERGING_SUSTAINED_MIN_PUBLISHERS": m.SUSTAINED_MIN,
                 "EMERGING_SUSTAINED_NOVELTY": m.SUSTAINED_NOVELTY, "EMERGING_MIN_TITLES": m.MIN_TITLES,
                 "EMERGING_THIN_HUB_CHARS": m.THIN_HUB_CHARS, "EMERGING_TOP_N": m.TOP_N,
                 "EMERGING_RARE_TOKEN_PCT": m.RARE_TOKEN_PCT, "EMERGING_HUB_WORD_MAX": m.HUB_WORD_MAX}
    assert documented == constants, "the module docstring documents each tunable's default"


def test_surge_fires_at_each_threshold_exactly(tmp_path, monkeypatch):
    row = _row(tmp_path, monkeypatch, _corpus(recent="ab", background="z"))
    assert row is not None and row["signals"] == ["surge"], \
        "2 recent publishers, ratio 2.0 and novelty 2.0 meet SURGE_MIN, SURGE_RATIO and SURGE_NOVELTY"
    assert (row["surge_ratio"], row["novelty"], row["publishers_recent"]) == (2.0, 2.0, 2)


@pytest.mark.parametrize("case, sources, overrides", [
    ("too few recent publishers", _corpus(recent="aa"), {"EMERGING_SURGE_RATIO": 1}),
    ("ratio below SURGE_RATIO", _corpus(recent="ab", earlier="c"), {"EMERGING_SUSTAINED_MIN_PUBLISHERS": 10}),
    ("novelty below SURGE_NOVELTY", _corpus(recent="ab", background="xy"), {}),
    ("window below SUSTAINED_MIN", _corpus(earlier="ab"), {}),
    ("novelty below SUSTAINED_NOVELTY", _corpus(earlier="abc", background="xy"), {}),
])
def test_one_unmet_threshold_drops_the_term(tmp_path, monkeypatch, case, sources, overrides):
    assert _row(tmp_path, monkeypatch, sources, **overrides) is None, case


def test_sustained_fires_at_each_threshold_exactly(tmp_path, monkeypatch):
    row = _row(tmp_path, monkeypatch, _corpus(earlier="abc", background="z"))
    assert row is not None and row["signals"] == ["sustained"], \
        "3 window publishers and novelty 3.0 meet SUSTAINED_MIN and SUSTAINED_NOVELTY"
    assert (row["publishers_recent"], row["publishers_window"], row["publishers_background"]) == (0, 3, 1)


def test_rates_rounding_age_edges_and_evidence_cap(tmp_path, monkeypatch):
    sources = _corpus(recent=[f"p{i}" for i in range(7)], earlier=["p0", "q1"],
                      background=[f"b{i}" for i in range(5)])
    sources += [_src(0, "p6"), _src(11, "edge"), _src(12, "gone"), _src(-1, "future")]
    row = _row(tmp_path, monkeypatch, sources)
    assert row is not None and row["signals"] == ["surge"]
    assert (row["publishers_recent"], row["publishers_window"], row["publishers_background"]) == (7, 8, 6), \
        "a publisher in both bands counts once; the oldest background day counts, older and future ones do not"
    assert (row["surge_ratio"], row["novelty"]) == (2.3, 2.3), "ratio 7/3 and novelty 16/7, to one decimal"
    assert len(row["sources"]) == 5 and row["sources"][0].startswith("sources/p"), \
        "the five newest window sources are the evidence"


def test_titles_count_only_inside_the_window(tmp_path, monkeypatch):
    loose = {"EMERGING_SURGE_MIN_PUBLISHERS": 1, "EMERGING_SURGE_RATIO": 1, "EMERGING_SURGE_NOVELTY": 1}
    assert _row(tmp_path, monkeypatch, _corpus(recent="a", background="b"), **loose) is None, \
        "a background headline does not make a window candidate"
    row = _row(tmp_path, monkeypatch, _corpus(recent="aa", background="b"), **loose)
    assert row is not None and row["signals"] == ["surge"], "two window headlines meet MIN_TITLES"


@pytest.mark.parametrize("fillers, flagged", [(100, True), (99, False)])
def test_rarity_is_measured_against_the_background(tmp_path, monkeypatch, fillers, flagged):
    sources = _corpus(recent="ab", background="z") + [_src(5, f"f{i}", "filler") for i in range(fillers)]
    row = _row(tmp_path, monkeypatch, sources, EMERGING_RARE_TOKEN_PCT=1.0)
    assert (row is not None) is flagged, \
        f"one background mention in {fillers + 1} sources is {'under' if flagged else 'at'} the 1.0% cut"


def test_has_rare_word_boundaries(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch, EMERGING_RARE_TOKEN_PCT=1.0)
    assert m._has_rare_word("w", {"w": 1}, 101) is True
    assert m._has_rare_word("w", {"w": 1}, 100) is False, "exactly the cut is not rare"
    assert m._has_rare_word("w", {"w": 2}, 300) is True
    assert m._has_rare_word("absent", {}, 100) is True, "a word never seen is rare"
    m = _load(tmp_path, monkeypatch, EMERGING_RARE_TOKEN_PCT=1.2)
    assert m._has_rare_word("w", {"w": 3}, 200) is False, "1.5% is over 1.2%"


def test_detect_and_top_stories_order_and_limits(tmp_path, monkeypatch):
    sources = (_corpus(recent="ab", earlier="c", word="alphax") + _corpus(recent="abc", word="betax")
               + _corpus(recent="a", earlier="bcd", word="gammax") + _corpus(recent="ab", earlier="c", word="deltax"))
    env = {**BAND, "EMERGING_MIN_TITLES": 1, "EMERGING_SUSTAINED_MIN_PUBLISHERS": 1,
           "EMERGING_SUSTAINED_NOVELTY": 0, "EMERGING_TOP_N": 3}
    m = _load(tmp_path, monkeypatch, **env)
    detected = m.detect(AS_OF, sources)
    assert [row["term"] for row in detected] == ["gammax", "betax", "alphax"], \
        "most window publishers first, then most recent, then by name; TOP_N caps the list"
    assert all("rare_words" not in row for row in detected), "the merge-only field is dropped"
    assert [row["term"] for row in m.top_stories(AS_OF, 10, sources)] == ["betax", "alphax", "deltax", "gammax"], \
        "top stories rank recent attention first"


def test_merge_threshold_is_inclusive(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    first = {"term": "alpha beta", "publishers": list("abcdefghij"), "rare_words": 2, "publishers_window": 10}
    second = {"term": "beta gamma", "publishers": list("abcdefgxyz"), "rare_words": 1, "publishers_window": 10}
    assert [row["term"] for row in m._merge_stories([first, second])] == ["alpha beta"], \
        "7 of 10 shared publishers is the 70% threshold: one story"


def test_title_terms_exact_sets(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    assert m.title_terms("zorblax quuxor frobnitz") == {
        "zorblax quuxor", "quuxor frobnitz", "zorblax quuxor frobnitz"}
    assert m.title_terms("The zorblax quuxor") == {"zorblax quuxor"}, "a dull edge skips that gram only"
    assert m.title_terms("zorblax 2026 quuxor frob") == {"quuxor frob"}, "a number inside a run skips it only"
    assert m.title_terms("Hackers zorblax quuxor") == {"zorblax quuxor"}, "a generic edge skips that gram only"
    assert m.title_terms("zorblax quuxor hackers") == {"zorblax quuxor"}
    assert m.title_terms("zorblax x") == set() and m.title_terms("zorblax ab") == {"zorblax ab"}, \
        "one-letter words are dull, two-letter words are not"
    assert m.title_terms("AB ABC HACKERS") == {"abc", "ab abc"}, "acronyms need three letters; a generic word is never one"
    assert m.title_terms("2026 ABC") == {"abc"}
    assert m.title_terms("FooBar") == {"foobar"}
    assert m.stem("bots") == "bots" and m.stem("hacks") == "hack", "only words over four letters are stemmed"


def test_hub_status_sub_runs(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch, EMERGING_THIN_HUB_CHARS=10)
    page = tmp_path / "hub.md"
    term = "alpha beta gamma delta"
    for name in ("gamma delta", "beta gamma delta", "alpha beta gamma", "alpha", "delta", "beta"):
        assert m.hub_status(term, {name: page}, set()) == ("covered", None), name
    assert m.hub_status(term, {"beta delta": page}, set()) == ("missing", None), "runs are contiguous"
    assert m.hub_status(term, {"beta": page}, set(), lambda word: word != "beta") == ("missing", None)
    page.write_text("---\ntitle: x\n---\nabcde fghij\n")
    assert m.hub_status("alpha", {"alpha": page}, set()) == ("hub", page), "THIN_HUB_CHARS itself is enough"
    page.write_text("---\ntitle: x\n---\nabcde fghi\n")
    assert m.hub_status("alpha", {"alpha": page}, set())[0] == "thin"


def test_path_date_and_pruning_edges(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    assert m._path_date(("feed", "x")) is None
    assert m._path_date(("a", "b", "2026", "12", "05")) == date(2026, 12, 5)
    assert m._path_date(("12345", "2026", "12", "05")) == date(2026, 12, 5), "a five-digit name is not a year"
    assert m._path_date(("026", "2026", "12", "05")) == date(2026, 12, 5), "a three-digit name is not a year"
    assert m._prunable(("2027",), date(2026, 8, 1)) is False, "a later year is never pruned"


def test_collect_sources_walk_edges(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "sub").mkdir(parents=True)
    (wiki / "sub" / "schema.yaml").write_text("types: {}\n")

    def dated(rel: str, age: int) -> None:
        day = (AS_OF - timedelta(days=age)).isoformat()
        _page(wiki, rel, f"---\ntitle: T\npublisher: p\npublished: {day}\n---\nbody\n")

    dated("sub/sources/flat/a-old", 120)
    dated("sub/sources/flat/b-edge", 119)
    dated("sub/sources/flat/c-future", -1)
    dated("sub/sources/flat/ALPHA", 1)
    dated("sub/sources/_drafts/draft", 1)
    dated("other/sources/flat/stray", 1)
    m = _load(tmp_path, monkeypatch)
    assert sorted(s["rel"] for s in m.collect_sources(AS_OF)) == [
        "sub/sources/flat/ALPHA", "sub/sources/flat/b-edge"], \
        "without top-level sources a sub-domain still counts; the 120-day edge, future, _drafts and " \
        "non-sub-domain directories do not"


def test_load_sidecar_age_and_api_edges(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    path = tmp_path / "side.json"
    for age, expected in ((3, [{"term": "x"}]), (4, [])):
        day = (AS_OF - timedelta(days=age)).isoformat()
        path.write_text(json.dumps({"api": 1, "as_of": day, "topics": [{"term": "x"}]}))
        assert m.load_sidecar(path, AS_OF) == expected, f"{age} days old"
    path.write_text(json.dumps({"api": 0, "as_of": AS_OF.isoformat(), "topics": [{"term": "x"}]}))
    assert m.load_sidecar(path, AS_OF) == [], "an older api is foreign too"


def test_sidecar_is_stable_json_and_render_caps_links(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    path = tmp_path / "side.json"
    m.write_sidecar([{"term": "x", "hub": "missing"}], AS_OF, path)
    raw = path.read_text()
    assert raw == json.dumps(json.loads(raw), indent=1, sort_keys=True) + "\n", "sorted, indented, newline-ended"
    row = {"term": "x", "hub": "missing", "signals": ["surge"], "publishers_recent": 1,
           "publishers_window": 1, "publishers_background": 0, "sources": [f"sources/s{i}" for i in range(4)]}
    assert m.render([row], AS_OF).count("[[sources/") == 3, "the table links the three newest sources"


def test_main_summarizes_missing_and_thin(tmp_path, monkeypatch, capsys):
    m = _load(_vault(tmp_path), monkeypatch, EMERGING_AS_OF=AS_OF.isoformat())
    assert m.main([]) == 0
    out = capsys.readouterr().out
    topics = json.loads((tmp_path / "wiki" / "dashboards" / ".emerging-topics.json").read_text())["topics"]
    missing = sum(topic["hub"] == "missing" for topic in topics)
    assert missing and len(topics) - missing, "the fixture has both kinds"
    assert f"({missing} without a hub, {len(topics) - missing} thin)" in out
    assert "  - artex: thin, sustained, 13 publishers/30d" in out


# ---------------------------------------------------------------------------
# okengine#1166: a flagged term beside an existing hub. The labeled set is okcti's 2026-12-20
# sidecar, checked against the hubs okcti had before the concept-backfill lane turned those terms
# into concept pages. Rarity is okcti's background measurement (percent of background sources):
# "exploitation" 15.5, "microsoft" 12.6 and "testing" 3.7 are common, everything else is rare.
OKCTI_COMMON = {"exploitation", "microsoft", "testing", "fake"}
OKCTI_HUBS = {
    "entities/m/i/mitel-micollab": ("type: product\nname: Mitel MiCollab\naliases: [MiCollab]\n"
                                    "sources:\n- sources/2026/12/18/hackers-exploit-eight-mitel-micollab-and-mivoice-flaws\n"),
    "entities/m/i/mitel": "type: org\nname: Mitel\n",
    "trends/nemesiis-aspnet-iis-mass-exploitation-wave-dec-2026": "type: trend\ntitle: NemesIIS wave\n",
    "entities/c/r/critical-asp-net-nemesiis-flaw": "type: vulnerability\nname: Critical ASP.NET NemesIIS flaw\n",
    # okcti's CVE concept lists the flaw's name as an alias, which is how okcti resolves the story.
    "concepts/c/v/cve-2026-142748": "type: concept\nname: CVE-2026-142748\naliases: [NemesIIS, NemesIIS Autohunt]\n",
    # okengine#1207: a concept carrying "blockchain" that is not the fake-blockchain-firm story.
    "concepts/b/l/blockchain-c2-infrastructure": "type: concept\ntitle: Blockchain C2 Infrastructure\naliases: []\n",
    "entities/g/e/gemini-4-carbon": ("type: org\nname: Google\nsources:\n"
                                     "- sources/2026/10/29/gemini-4-carbon-leads-benchmarks\n"),
    "entities/o/w/owaauth": "type: malware\nname: OwaAuth\n",
    "entities/f/o/fortinet": "type: org\nname: Fortinet\n",
    "entities/a/k/akira-ransomware": "type: actor\nname: Akira\n",
    "entities/z/_/z-pentest": "type: actor\nname: Z-Pentest\n",
    # "iis" sits in many campaign names, so it names none of them.
    "entities/a/t/attacks-on-korean-iis-linux-servers": "type: campaign\n",
    "entities/d/r/dragonrank-targeting-iis-web-servers": "type: campaign\n",
    "entities/i/n/in-memory-iis-attacks-via-view-state-deserialization": "type: campaign\n",
    "entities/c/r/critical-asp-net-and-iis-vulnerabilities": "type: vulnerability\n",
    "entities/l/a/larva-25003-iis-native-module-malware": "type: malware\n",
}
# term -> (expected status, expected hub or None, evidence sources the sidecar listed)
OKCTI_LABELED = {
    "micollab and mivoice": ("covered", "entities/m/i/mitel-micollab",
                             ["sources/2026/12/18/hackers-exploit-eight-mitel-micollab-and-mivoice-flaws"]),
    # The CVE concept's alias names the story, so a hub's own row carries it (okengine#1207 probe of
    # okcti as of 2026-12-20: "nemesiis" was on four hubs, so no single one was distinctive).
    "nemesiis exploitation": ("covered", None, []),
    # One rare word on a hub that neither names it nor cites the term's sources (okcti 2026-12-21).
    "fake blockchain": ("missing", None, [
        "sources/2026/12/21/fbi-exposes-north-korea-linked-fake-blockchain-firm-linked-to-6-3-billion-binanc-7a9ba1d8",
        "sources/2026/12/19/binance-6-3-billion-crypto-heist-north-korean-hackers-cita-lab-08b7cdd9"]),
    "microsoft iis": ("missing", None, []),
    "asp.net": ("missing", None, []),
    "owa": ("missing", None, []),
    "fortiweb": ("missing", None, []),
    "onlyoffice": ("missing", None, []),
    "gemini titanium": ("missing", None, ["sources/2026/12/19/google-ships-gemini-titanium"]),
    "penetration testing": ("missing", None, []),
    "seal": ("missing", None, []),
}


def test_okcti_labeled_terms_resolve_to_their_hub(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    for rel, head in OKCTI_HUBS.items():
        _page(wiki, rel, f"---\n{head}---\n" + "Detail. " * 80)
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="concepts,entities,trends")
    exact, covered, word_hubs = m.hub_index()
    rare = lambda word: word not in OKCTI_COMMON  # noqa: E731
    got = {}
    for term, (_status, _hub, evidence) in OKCTI_LABELED.items():
        status, path = m.hub_status(term, exact, covered, rare, word_hubs, evidence)
        got[term] = (status, path.relative_to(wiki).with_suffix("").as_posix() if path else None)
    want = {term: (status, hub) for term, (status, hub, _e) in OKCTI_LABELED.items()}
    for term, (status, hub) in got.items():
        allowed = want[term][1] if isinstance(want[term][1], tuple) else (want[term][1],)
        assert status == want[term][0] and hub in allowed, f"{term}: got {(status, hub)}, want {want[term]}"


def test_a_distinctive_word_alone_names_a_hub_only_when_the_hub_claims_it(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    _page(wiki, "entities/z/e/zeta-suite", "---\nname: Zeta Suite\n---\nbody\n")
    hub = wiki / "entities" / "z" / "e" / "zeta-suite.md"
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="entities")
    exact, covered, word_hubs = m.hub_index()
    assert m.hub_status("zeta omega", exact, covered, word_hubs=word_hubs) == ("missing", None), \
        "omega is on no hub, and the zeta hub neither names nor cites the story"
    assert m.hub_status("zeta omega", exact, covered, lambda w: w == "zeta", word_hubs) == ("missing", None), \
        "a term's only rare word on one hub does not name it without a claim (okengine#1207)"
    _page(wiki, "entities/z/e/zeta-suite", "---\nname: Zeta Suite\naliases: zeta\n---\nbody\n")
    assert m.hub_status("zeta omega", exact, covered, word_hubs=word_hubs) == ("covered", hub), \
        "a hub whose alias is the word names the story"
    _page(wiki, "entities/z/e/zeta-suite", "---\nname: Zeta Suite\nsources: sources/x/omega-launch.md\n---\nb\n")
    assert m.hub_status("zeta omega", exact, covered, word_hubs=word_hubs,
                        evidence=["sources/y/omega-launch"]) == ("covered", hub), \
        "a hub citing one of the term's sources names it"
    assert m.hub_status("zeta omega", exact, covered, word_hubs=word_hubs,
                        evidence=["sources/y/other"]) == ("missing", None)
    _page(wiki, "entities/z/e/zeta-suite", "---\nname: Alpha\ntitle: Zeta Suite\naliases: [zeta x]\n---\nb\n")
    assert m.hub_status("zeta omega", exact, covered, word_hubs=word_hubs) == ("missing", None), \
        "only a name or alias that is exactly the word claims it"
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(OSError("denied")))
    assert m._hub_claims(hub, "zeta", {"omega-launch"}) is False, "an unreadable hub claims nothing"


def test_word_hubs_stop_growing_past_the_limit(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    for i in range(6):
        _page(wiki, f"entities/k/{i}/kappa-{i}", "---\nname: x\n---\nb\n")
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="entities", EMERGING_HUB_WORD_MAX=2)
    _exact, _covered, word_hubs = m.hub_index()
    assert len(word_hubs["kappa"]) == 3, "one past the limit is enough to know the word names no hub"
    exact, covered, word_hubs = m.hub_index()
    assert m.hub_status("kappa lambda", exact, covered, lambda w: w == "kappa", word_hubs) == ("missing", None)
    pair = set(sorted(word_hubs["kappa"])[:2])
    two = {"kappa": pair, "lambda": pair}
    assert m.hub_status("kappa lambda", exact, covered, word_hubs=two)[0] == "covered", \
        "words on exactly HUB_WORD_MAX hubs still name them"
    three = {"kappa": set(word_hubs["kappa"]), "lambda": set(word_hubs["kappa"])}
    assert m.hub_status("kappa lambda", exact, covered, word_hubs=three) == ("missing", None), \
        "one hub past HUB_WORD_MAX names none"


# ---------------------------------------------------------------------------
# okengine#1168: crash and skip edge cases.

def test_a_malformed_tunable_falls_back_instead_of_breaking_importers(tmp_path, monkeypatch, capsys):
    m = _load(tmp_path, monkeypatch, EMERGING_TOP_N="twenty", EMERGING_SURGE_RATIO="3x",
              EMERGING_RECENT_DAYS=" ")
    assert (m.TOP_N, m.SURGE_RATIO, m.RECENT_DAYS) == (20, 3.0, 7)
    err = capsys.readouterr().err
    assert "EMERGING_TOP_N='twenty'" in err and "EMERGING_SURGE_RATIO='3x'" in err
    assert "EMERGING_RECENT_DAYS" not in err, "a blank value is unset, not malformed"
    m = _load(tmp_path, monkeypatch, EMERGING_TOP_N="5", EMERGING_SURGE_RATIO="2.5")
    assert (m.TOP_N, m.SURGE_RATIO) == (5, 2.5)


def test_two_digit_directories_are_scanned_not_pruned_as_years(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    oldest = date(2026, 8, 1)
    assert m._prunable(("06",), oldest) is False and m._prunable(("00",), oldest) is False
    assert m._prunable(("06", "01"), oldest) is False
    assert m._prunable(("2025", "1"), oldest) is False, "a month is two digits"
    assert m._prunable(("2025", "x"), oldest) is False
    assert m._prunable((), oldest) is False
    assert m._prunable(("2025", "12"), oldest) is True
    wiki = tmp_path / "wiki"
    _page(wiki, "sources/06/misfiled", f"---\ntitle: T\npublisher: p\npublished: {AS_OF}\n---\nb\n")
    assert [s["rel"] for s in m.collect_sources(AS_OF)] == ["sources/06/misfiled"]


def test_dot_named_pages_are_skipped(tmp_path, monkeypatch):
    """``PurePosixPath("..md").with_suffix("")`` raises on Python 3.13 (the gateway's), not 3.14."""
    wiki = tmp_path / "wiki"
    _page(wiki, f"sources/{AS_OF:%Y/%m/%d}/.", f"---\ntitle: T\npublisher: p\n---\nb\n")
    _page(wiki, f"sources/{AS_OF:%Y/%m/%d}/kept", "---\ntitle: T\npublisher: p\n---\nb\n")
    _page(wiki, "entities/x/.", "---\nname: dot\n---\nb\n")
    _page(wiki, "entities/x/real", "---\nname: real\n---\nb\n")
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="entities")
    assert [s["rel"] for s in m.collect_sources(AS_OF)] == [f"sources/{AS_OF:%Y/%m/%d}/kept"]
    assert [p.name for p in m._page_files(wiki / "entities")] == ["real.md"]


def test_main_reports_collect_and_score_time(tmp_path, monkeypatch, capsys):
    m = _load(tmp_path, monkeypatch, EMERGING_AS_OF=AS_OF.isoformat())
    _source(tmp_path / "wiki", AS_OF, "s", "Title", "p")
    assert m.main([]) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines() if "timing:" in ln]
    assert len(line) == 1 and "collect " in line[0] and "(1 sources), score " in line[0]
    from types import SimpleNamespace
    clock = iter([2.0, 7.5, 20.0])  # start, sources collected, scored
    monkeypatch.setattr(m, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert m.main([]) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines() if "timing:" in ln]
    assert line == ["  timing: collect 5.5s (1 sources), score 12.5s"]


def test_emerging_topics_lane_declares_a_timeout():
    jobs = json.loads((REPO / "config" / "engine-crons.json").read_text())
    job = next(job for job in jobs if job["name"] == "emerging-topics")
    assert job["timeout"] >= 1200, "one scan plus one scoring cannot checkpoint (okengine#1169)"


def test_two_rare_words_on_the_same_few_hubs_still_name_that_hub(tmp_path, monkeypatch):
    """okengine#1207 keeps the #1166 intersection for terms with two or more rare words."""
    wiki = tmp_path / "wiki"
    _page(wiki, "entities/z/e/zeta-suite-omega", "---\nname: Zeta Suite Omega\n---\nbody\n")
    hub = wiki / "entities" / "z" / "e" / "zeta-suite-omega.md"
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="entities")
    exact, covered, word_hubs = m.hub_index()
    assert m.hub_status("zeta omega", exact, covered, word_hubs=word_hubs) == ("covered", hub)
    assert m.hub_status("zeta omega", exact, covered, lambda w: w == "omega", word_hubs) == ("missing", None), \
        "with one rare word the same hub needs a claim"
    assert m.hub_status("zeta omega", exact, covered, lambda w: False, word_hubs) == ("missing", None), \
        "a term with no rare word names no hub (and must not intersect an empty set of hubs)"


def test_top_stories_keep_a_story_resolved_to_a_hub_through_a_rare_word(tmp_path, monkeypatch):
    """okengine#1207 N3: a term covered through a rare word keeps its row (with ``hub_path``) so
    brief coverage checks it; a term that only sits inside a hub's name is still left out."""
    wiki = tmp_path / "wiki"
    _page(wiki, "trends/zorblax-wave", "---\ntitle: Zorblax wave\naliases: [Zorblax]\n---\n" + "D. " * 80)
    m = _load(tmp_path, monkeypatch, **{**BAND, "EMERGING_HUB_NAMESPACES": "trends",
                                       "EMERGING_RARE_TOKEN_PCT": 50})
    sources = []
    for p in ("a", "b", "c"):
        src = _src(1, p, "zorblax qux", title="Zorblax Qux")
        src["text"] = " zorblax qux "
        sources.append(src)
    sources += [dict(_src(6, f"bg{i}", "qux"), text=" qux ") for i in range(4)]
    rows = {row["term"]: row for row in m.score(AS_OF, sources)}
    assert rows["zorblax qux"]["hub"] == "covered" and rows["zorblax qux"]["hub_path"] == "trends/zorblax-wave"
    top = {row["term"]: row for row in m.top_stories(AS_OF, 10, sources)}
    assert top.get("zorblax qux", {}).get("hub_path") == "trends/zorblax-wave", \
        f"a rare-word-resolved story dropped out of top stories: {sorted(top)}"
    assert "zorblax" not in top or top["zorblax"]["hub"] != "covered"


# ---------------------------------------------------------------------------
# okengine#1203: scoring cost on the largest deployment.

def test_runs_are_every_contiguous_one_to_three_word_run(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    assert m._runs(["a", "b", "c", "d"]) == {"a", "b", "c", "d", "a b", "b c", "c d", "a b c", "b c d"}
    assert m._runs([]) == set() and m._runs(["x"]) == {"x"}
    assert m._runs(["a", "b", "c"], longest=1) == {"a", "b", "c"}


def test_a_term_counts_only_where_its_words_are_contiguous(tmp_path, monkeypatch):
    """The run-set match must equal the old substring test: words in order and adjacent, at any
    position, and a longer token never matches a shorter term."""
    m = _load(tmp_path, monkeypatch, **BAND)
    sources = [dict(_src(1, p, "zorblax qux"), title="Zorblax Qux") for p in ("a", "b", "c")]
    sources += [dict(_src(1, "d", "x"), text=" zorblax big qux "),
                dict(_src(1, "e", "x"), text=" zorblaxqux "),
                dict(_src(1, "f", "x"), text=" qux zorblax "),
                dict(_src(1, "g", "x"), text=" lead zorblax qux tail ")]
    row = {r["term"]: r for r in m.score(AS_OF, sources)}["zorblax qux"]
    assert row["publishers"] == ["a", "b", "c", "g"], row["publishers"]


def test_frontmatter_uses_libyaml_when_present_and_falls_back(tmp_path, monkeypatch):
    import yaml
    m = _load(tmp_path, monkeypatch)
    assert m._YAML_LOADER is getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    assert m.parse_frontmatter("---\ntitle: X\npublished: 2026-12-01\n---\nbody") == \
        {"title": "X", "published": date(2026, 12, 1)}
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    m = _load(tmp_path, monkeypatch)
    assert m._YAML_LOADER is yaml.SafeLoader
    assert m.parse_frontmatter("---\ntitle: X\n---\n") == {"title": "X"}
    assert m.parse_frontmatter("---\n: [bad\n---\n") == {}, "a YAML error is no frontmatter"


def test_recent_evidence_is_kept_when_the_background_holds_the_same_publisher(tmp_path, monkeypatch):
    """The recent and background buckets can hold equal sets; evidence follows the bucket's
    identity, not its contents."""
    m = _load(tmp_path, monkeypatch, **BAND)
    sources = [_src(6, "a"), _src(1, "a"), _src(1, "b"), _src(1, "c")]
    row = {r["term"]: r for r in m.score(AS_OF, sources)}["zorblax"]
    assert row["sources"][-1] == "sources/a-1-zorblax", row["sources"]
