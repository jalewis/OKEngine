"""brief_coverage: did each brief cover its period's biggest stories? (okengine#1158)

Mirrors okcti's 2026-12-19 replay: the real weekly briefs for 2026-11-30 and 2026-12-14 never
mentioned ARTEX while it was among the period's top stories. A weekly brief that leaves out the top
story must be marked as a gap. A brief that covers its stories passes (the negative fixture).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
CRON = REPO / "scripts" / "cron"
TODAY = date(2026, 12, 14)


def _load(vault: Path, monkeypatch, **env):
    monkeypatch.setenv("WIKI_PATH", str(vault))
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    sys.path.insert(0, str(CRON))
    for name in ("emerging_topics", "brief_coverage_t"):
        sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location("brief_coverage_t", CRON / "brief_coverage.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _page(wiki: Path, rel: str, text: str) -> Path:
    path = wiki / f"{rel}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _source(wiki, day, slug, title, publisher, body=""):
    return _page(wiki, f"sources/{day:%Y/%m/%d}/{slug}",
                 f"---\ntype: source\ntitle: '{title}'\npublisher: {publisher}\n---\n{body}\n")


def _vault(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    for i in range(60):  # background vocabulary
        _source(wiki, TODAY - timedelta(days=40 + i), f"bg-{i}", f"Routine update {i}", f"outlet{i % 15}",
                "routine weekly security update notes: a plugin framework hits utilities")
    for i in range(8):  # the week's top story, with a thin hub
        _source(wiki, TODAY - timedelta(days=i % 6), f"artex-{i}", "ARTEX framework hits utilities",
                f"wire{i}", "ARTEX")
    _page(wiki, "entities/a/r/artex", "---\ntype: tool\ntitle: ARTEX\n---\nshort\n")
    for i in range(5):  # a second story, no hub
        _source(wiki, TODAY - timedelta(days=i), f"wr-{i}", "WP Rocket plugin flaw exploited",
                f"blog{i}", "wp rocket")
    _page(wiki, "briefings/weekly-2026-12-14",
          "---\ntype: briefing\ntitle: Weekly brief\nwindow_start: 2026-12-08\nwindow_end: 2026-12-14\n---\n"
          "Themes this week: WP Rocket exploitation.\n")
    _page(wiki, "briefings/daily-2026-12-13",
          "---\ntype: briefing\ntitle: Daily brief\n---\nARTEX and WP Rocket lead today.\n")
    _page(wiki, "briefings/daily-2026-12-12",
          "---\ntype: briefing\ntitle: Daily brief\n---\nSee [[entities/a/r/artex]] for the framework.\n")
    _page(wiki, "briefings/forecast-review-2026-12-13", "---\ntype: briefing\n---\nnothing\n")
    _page(wiki, "briefings/daily-2026-10-01", "---\ntype: briefing\n---\nold\n")
    return tmp_path


def test_weekly_brief_missing_the_top_story_is_a_gap(tmp_path, monkeypatch, capsys):
    m = _load(_vault(tmp_path), monkeypatch)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1]) == {"wakeAgent": False}
    payload = json.loads((tmp_path / "wiki" / "dashboards" / ".brief-coverage.json").read_text())
    briefs = payload["briefs"]
    assert set(briefs) == {"briefings/weekly-2026-12-14", "briefings/daily-2026-12-13",
                           "briefings/daily-2026-12-12"}, "forecast reviews and old briefs are skipped"
    weekly = {s["term"]: s["covered"] for s in briefs["briefings/weekly-2026-12-14"]["stories"]}
    assert weekly == {"artex": False, "wp rocket": True}
    assert payload["summary"]["latest_weekly_gaps"] == ["artex"]
    daily = {rel: [s["covered"] for s in row["stories"]] for rel, row in briefs.items()
             if row["kind"] == "daily"}
    assert all(daily["briefings/daily-2026-12-13"]), "naming the stories covers them"
    assert daily["briefings/daily-2026-12-12"][0] is True, "linking the hub page covers the story"
    dashboard = (tmp_path / "wiki" / "dashboards" / "brief-coverage.md").read_text()
    assert "missed artex" in dashboard and "✗ artex" in dashboard and "type: dashboard" in dashboard


def test_unchanged_briefs_are_not_rechecked_and_edits_are(tmp_path, monkeypatch, capsys):
    m = _load(_vault(tmp_path), monkeypatch)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    capsys.readouterr()
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 0 brief(s)" in capsys.readouterr().out
    weekly = tmp_path / "wiki" / "briefings" / "weekly-2026-12-14.md"
    weekly.write_text(weekly.read_text() + "\nAlso ARTEX.\n")
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 1 brief(s)" in capsys.readouterr().out
    payload = json.loads((tmp_path / "wiki" / "dashboards" / ".brief-coverage.json").read_text())
    assert payload["summary"]["latest_weekly_gaps"] == [], "the edited brief now covers the story"


def test_per_run_cap_and_history_limit(tmp_path, monkeypatch, capsys):
    m = _load(_vault(tmp_path), monkeypatch, BRIEF_COVERAGE_MAX_PER_RUN=1)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 1 brief(s), 1 on record" in capsys.readouterr().out
    monkeypatch.setattr(m, "KEEP_HISTORY", 2)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "2 on record" in capsys.readouterr().out


def _counting_top_stories(m, monkeypatch, fail_after=None):
    calls = []
    real = m.topics.top_stories

    def counted(as_of, limit, sources=None):
        if fail_after is not None and len(calls) >= fail_after:
            raise RuntimeError("killed mid-run")
        calls.append(as_of)
        return real(as_of, limit, sources)

    monkeypatch.setattr(m.topics, "top_stories", counted)
    return calls


def test_top_stories_are_scored_once_per_distinct_date(tmp_path, monkeypatch, capsys):
    """v0.15.33 re-verification B2: each brief rescored the whole window, so six briefs took
    ~1,100 s on the largest deployment against its 600 s script timeout."""
    vault = _vault(tmp_path)
    _page(vault / "wiki", "briefings/daily-2026-12-14", "---\ntype: briefing\n---\nARTEX today.\n")
    m = _load(vault, monkeypatch)
    calls = _counting_top_stories(m, monkeypatch)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 4 brief(s), 4 on record" in capsys.readouterr().out
    assert sorted(calls) == [date(2026, 12, 12), date(2026, 12, 13), date(2026, 12, 14)]
    briefs = json.loads((tmp_path / "wiki" / "dashboards" / ".brief-coverage.json").read_text())["briefs"]
    assert len(briefs["briefings/daily-2026-12-14"]["stories"]) <= m.TOP["daily"]
    assert [s["term"] for s in briefs["briefings/weekly-2026-12-14"]["stories"]] == ["artex", "wp rocket"]


def test_progress_is_saved_after_each_brief(tmp_path, monkeypatch):
    """A host timeout kills the process: the briefs checked before the kill must be on disk."""
    m = _load(_vault(tmp_path), monkeypatch)
    _counting_top_stories(m, monkeypatch, fail_after=1)
    with pytest.raises(RuntimeError):
        m.main(["--today", TODAY.isoformat()])
    briefs = json.loads((tmp_path / "wiki" / "dashboards" / ".brief-coverage.json").read_text())["briefs"]
    assert set(briefs) == {"briefings/weekly-2026-12-14"}


def test_the_time_budget_stops_before_a_new_date_and_the_next_run_resumes(tmp_path, monkeypatch, capsys):
    m = _load(_vault(tmp_path), monkeypatch, BRIEF_COVERAGE_TIME_BUDGET=0)
    assert m.TIME_BUDGET == 0
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 1 brief(s), 1 on record" in capsys.readouterr().out, "one date always runs"
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 1 brief(s), 2 on record" in capsys.readouterr().out
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 1 brief(s), 3 on record" in capsys.readouterr().out
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 0 brief(s), 3 on record" in capsys.readouterr().out


def test_the_budget_counts_the_next_scoring_and_allows_exactly_its_length(tmp_path, monkeypatch,
                                                                          capsys):
    """Another date is scored only if time so far plus the last scoring fits the 10 s budget:
    7 s + 3 s fits exactly, 10 s + 1 s does not."""
    m = _load(_vault(tmp_path), monkeypatch, BRIEF_COVERAGE_TIME_BUDGET=10)
    # run start; sources collected; 1st date begins, ends (3 s); 2nd begins at 7 s, ends (1 s);
    # 3rd would begin at 10 s
    clock = iter([2.0, 2.5, 3.0, 6.0, 9.0, 10.0, 12.0])
    monkeypatch.setattr(m, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 2 brief(s), 2 on record" in capsys.readouterr().out
    briefs = json.loads((tmp_path / "wiki" / "dashboards" / ".brief-coverage.json").read_text())["briefs"]
    assert set(briefs) == {"briefings/weekly-2026-12-14", "briefings/daily-2026-12-13"}


def test_the_history_limit_trims_only_records_older_than_the_lookback(tmp_path, monkeypatch, capsys):
    """okengine#1171: the limit drops the oldest records outside the lookback, newest first kept."""
    m = _load(_vault(tmp_path), monkeypatch)
    monkeypatch.setattr(m, "KEEP_HISTORY", 4)
    side = tmp_path / "wiki" / "dashboards" / ".brief-coverage.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    old = {f"briefings/daily-2026-09-{d:02d}": {"date": f"2026-09-{d:02d}", "sha": "x", "stories": []}
           for d in (1, 2, 3)}
    side.write_text(json.dumps({"api": 1, "briefs": old}))
    assert m.main(["--today", TODAY.isoformat()]) == 0
    briefs = json.loads(side.read_text())["briefs"]
    assert set(briefs) == {"briefings/weekly-2026-12-14", "briefings/daily-2026-12-13",
                           "briefings/daily-2026-12-12", "briefings/daily-2026-09-03"}


def test_briefs_inside_the_lookback_are_never_trimmed_and_never_rescored(tmp_path, monkeypatch, capsys):
    """okengine#1171: with more briefs in the 14-day lookback than KEEP_HISTORY, trimming to the
    newest dropped scored briefs and every run scored them again."""
    vault = _vault(tmp_path)
    for d in range(3, 12):
        _page(vault / "wiki", f"briefings/daily-2026-12-{d:02d}", "---\ntype: briefing\n---\nARTEX.\n")
    m = _load(vault, monkeypatch)
    monkeypatch.setattr(m, "KEEP_HISTORY", 2)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    first = capsys.readouterr().out
    assert "checked 6 brief(s), 6 on record" in first, first
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert m.main(["--today", TODAY.isoformat()]) == 0
    capsys.readouterr()
    calls = _counting_top_stories(m, monkeypatch)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "checked 0 brief(s), 12 on record" in capsys.readouterr().out
    assert calls == [], "a brief already scored inside the lookback is never scored again"


def test_a_pending_weekly_is_scored_before_newer_dailies(tmp_path, monkeypatch, capsys):
    """v0.15.33 review N1: a large vault scores one date per run, and a newer daily brief exists
    by the time the weekly is due, so newest-first never reached the weekly."""
    vault = _vault(tmp_path)
    _page(vault / "wiki", "briefings/daily-2026-12-15", "---\ntype: briefing\n---\nARTEX today.\n")
    m = _load(vault, monkeypatch, BRIEF_COVERAGE_TIME_BUDGET=0)
    assert m.main(["--today", "2026-12-15"]) == 0
    payload = json.loads((tmp_path / "wiki" / "dashboards" / ".brief-coverage.json").read_text())
    assert set(payload["briefs"]) == {"briefings/weekly-2026-12-14"}
    assert payload["summary"]["latest_weekly"] == "briefings/weekly-2026-12-14"
    assert m.main(["--today", "2026-12-15"]) == 0
    payload = json.loads((tmp_path / "wiki" / "dashboards" / ".brief-coverage.json").read_text())
    assert set(payload["briefs"]) == {"briefings/weekly-2026-12-14", "briefings/daily-2026-12-15"}


def test_the_sidecar_creates_missing_parent_folders(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    path = tmp_path / "a" / "b" / "sidecar.json"
    m.write_sidecar({}, {"daily_stories": 0}, path=path)
    assert json.loads(path.read_text())["summary"] == {"daily_stories": 0}


def test_the_default_budget_is_documented():
    text = (CRON / "brief_coverage.py").read_text(encoding="utf-8")
    assert "BRIEF_COVERAGE_TIME_BUDGET (300)" in text
    assert 'os.environ.get("BRIEF_COVERAGE_TIME_BUDGET", "300")' in text


def test_brief_kind_and_date_rules(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    assert m.brief_kind("x", {"window_start": "2026-12-08", "window_end": "2026-12-14"}) == "weekly"
    assert m.brief_kind("x", {"window_start": "2026-12-14", "window_end": "2026-12-14"}) == "daily"
    assert m.brief_kind("garden-brief", {"title": "Weekly digest"}) == "weekly"
    assert m.brief_kind("daily-2026-12-01", {}) == "daily"
    assert m.brief_kind("forecast-review-2026-12-01", {}) is None
    assert m.brief_date("x", {"window_end": "2026-12-14", "published": "2026-12-15"}) == date(2026, 12, 14)
    assert m.brief_date("x", {"published": "2026-12-15"}) == date(2026, 12, 15)
    assert m.brief_date("daily-2026-12-01", {"published": "garbage"}) == date(2026, 12, 1)
    assert m.brief_date("daily", {}) is None


def test_covers_rules(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    story = {"term": "akira ransomware", "hub_path": "entities/a/k/akira-ransomware"}
    assert m.covers("The Akira ransomware crew returned.", story)
    assert m.covers("See [[entities/a/k/akira-ransomware|Akira]].", story)
    assert not m.covers("Akira is a film.", story)
    assert not m.covers("Nothing here.", {"term": "wp rocket", "hub_path": None})
    assert m.covers("Akira Ransomware!", {"term": "zzz", "hub_path": "entities/a/k/akira-ransomware"})
    assert not m.covers("text", {"term": "zzz", "hub_path": "entities/---"}), "an empty hub name never matches"


def test_history_and_summary_tolerate_bad_sidecars(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    side = tmp_path / "s.json"
    assert m.load_history(side) == {}
    side.write_text("{")
    assert m.load_history(side) == {}
    side.write_text(json.dumps({"api": 2, "briefs": {}}))
    assert m.load_history(side) == {}
    side.write_text(json.dumps({"api": 1, "briefs": []}))
    assert m.load_history(side) == {}
    side.write_text(json.dumps({"api": 1, "briefs": {"a": {"kind": "daily"}, "b": 3}}))
    assert m.load_history(side) == {"a": {"kind": "daily"}}
    summary = m.summarize({"old": {"kind": "daily", "date": "2026-01-01",
                                   "stories": [{"term": "x", "covered": False}]}}, TODAY)
    assert summary == {"latest_weekly": None, "latest_weekly_gaps": [], "daily_stories": 0,
                       "daily_covered": 0}, "daily briefs outside the lookback do not count"


def test_empty_vault_renders_a_quiet_dashboard(tmp_path, monkeypatch, capsys):
    m = _load(tmp_path, monkeypatch)
    (tmp_path / "wiki" / "briefings").mkdir(parents=True)
    _page(tmp_path / "wiki", "briefings/daily-2026-12-13", "---\ntype: briefing\n---\nnothing\n")
    assert m.main(["--today", TODAY.isoformat()]) == 0
    dashboard = (tmp_path / "wiki" / "dashboards" / "brief-coverage.md").read_text()
    assert "no flagged stories" in dashboard and "0 of 0" not in dashboard
    m2 = _load(tmp_path / "none", monkeypatch)
    assert m2.main([]) == 0
    assert "No daily or weekly brief in the lookback." in (
        tmp_path / "none" / "wiki" / "dashboards" / "brief-coverage.md").read_text()


def test_unreadable_brief_is_skipped(tmp_path, monkeypatch):
    m = _load(_vault(tmp_path), monkeypatch)
    weekly = tmp_path / "wiki" / "briefings" / "weekly-2026-12-14.md"
    original = Path.read_text

    def deny(self, *a, **k):
        if self == weekly:
            raise OSError("denied")
        return original(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", deny)
    assert "briefings/weekly-2026-12-14" not in {b["rel"] for b in m.find_briefs(TODAY)}


@pytest.mark.parametrize("argv", [["--bogus"], ["--today"]])
def test_bad_arguments_exit_2(tmp_path, monkeypatch, argv):
    m = _load(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        m.main(argv)
    assert exc.value.code == 2


def test_bad_today_falls_back_to_today(tmp_path, monkeypatch, capsys):
    m = _load(tmp_path, monkeypatch)
    assert m.main(["--today", "not-a-date"]) == 0
    assert '"wakeAgent": false' in capsys.readouterr().out


def test_the_run_summary_reports_each_dates_scoring_time(tmp_path, monkeypatch, capsys):
    """okengine#1169: the largest deployment's scoring time grows; the summary shows how close a run
    comes to the budget."""
    m = _load(_vault(tmp_path), monkeypatch)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    timing = [line for line in capsys.readouterr().out.splitlines() if "timing:" in line]
    assert len(timing) == 1, timing
    for day in ("2026-12-14", "2026-12-13", "2026-12-12"):
        assert f"{day} " in timing[0], timing[0]
    assert timing[0].endswith("budget 300s")
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert "timing:" not in capsys.readouterr().out, "nothing pending, nothing scored"


def test_a_dot_named_brief_is_skipped(tmp_path, monkeypatch):
    """``PurePosixPath("..md").with_suffix("")`` raises on Python 3.13 (okengine#1168)."""
    vault = _vault(tmp_path)
    _page(vault / "wiki", "briefings/.", "---\ntype: briefing\ntitle: Weekly brief\n"
                                         "window_start: 2026-12-08\nwindow_end: 2026-12-14\n---\nbody\n")
    m = _load(vault, monkeypatch)
    assert all(not brief["rel"].endswith("/.") for brief in m.find_briefs(TODAY))


def test_the_timing_line_reports_measured_durations(tmp_path, monkeypatch, capsys):
    m = _load(_vault(tmp_path), monkeypatch)
    # run start, sources collected (13 s), then each date's start and end: 2 s, 1 s, 4 s
    clock = iter([10.0, 23.0, 24.0, 26.0, 27.0, 28.0, 29.0, 33.0])
    monkeypatch.setattr(m, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert m.main(["--today", TODAY.isoformat()]) == 0
    timing = next(line for line in capsys.readouterr().out.splitlines() if "timing:" in line)
    assert timing == "  timing: collect 13s; scoring 2026-12-14 2s, 2026-12-13 1s, 2026-12-12 4s; budget 300s"


def test_kept_keeps_the_lookback_boundary_and_fills_only_the_remaining_slots(tmp_path, monkeypatch):
    """okengine#1171: a brief dated on the first day of the lookback is inside it; older records fill
    only what is left of KEEP_HISTORY, newest first, and none when the lookback alone reaches it."""
    m = _load(_vault(tmp_path), monkeypatch)
    oldest = (TODAY - timedelta(days=m.LOOKBACK_DAYS)).isoformat()
    history = {"in": {"date": TODAY.isoformat()}, "edge": {"date": oldest},
               "old-new": {"date": "2026-10-02"}, "old-old": {"date": "2026-10-01"}}
    monkeypatch.setattr(m, "KEEP_HISTORY", 3)
    assert list(m._kept(history, TODAY)) == ["in", "edge", "old-new"]
    monkeypatch.setattr(m, "KEEP_HISTORY", 2)
    assert list(m._kept(history, TODAY)) == ["in", "edge"]
    monkeypatch.setattr(m, "KEEP_HISTORY", 1)
    assert list(m._kept(history, TODAY)) == ["in", "edge"], "the lookback is never trimmed"


def test_a_story_resolved_to_a_hub_through_a_rare_word_is_checked_against_that_hub(tmp_path, monkeypatch, capsys):
    """okengine#1207 N3: a story whose term names no hub but resolves to one through a rare word
    (the hub's alias) stays a top story, and a brief that links that hub covers it."""
    wiki = _vault(tmp_path) / "wiki"
    for i in range(8):
        _source(wiki, TODAY - timedelta(days=i % 6), f"zq-{i}", "Zorblax Qux", f"desk{i}",
                "zorblax qux")
    _page(wiki, "trends/zorblax-wave", "---\ntype: trend\ntitle: Zorblax wave\naliases: [Zorblax]\n---\n"
          + "Detail. " * 80)
    _page(wiki, "briefings/daily-2026-12-13",
          "---\ntype: briefing\ntitle: Daily brief\n---\nSee [[trends/zorblax-wave]]; ARTEX and WP Rocket.\n")
    m = _load(tmp_path, monkeypatch, EMERGING_HUB_NAMESPACES="concepts,entities,trends")
    assert m.main(["--today", TODAY.isoformat()]) == 0
    capsys.readouterr()
    briefs = json.loads((wiki / "dashboards" / ".brief-coverage.json").read_text())["briefs"]
    stories = {s["term"]: s for s in briefs["briefings/daily-2026-12-13"]["stories"]}
    zq = [s for term, s in stories.items() if "zorblax" in term]
    assert zq, f"the rare-word-resolved story dropped out of the top stories: {sorted(stories)}"
    assert zq[0]["hub_path"] == "trends/zorblax-wave" and zq[0]["covered"] is True


def test_a_rerun_scores_no_date_whose_briefs_are_unchanged(tmp_path, monkeypatch, capsys):
    """okengine#1203: a second run over unchanged briefs never rescores a date; editing one brief
    rescores only that brief's date."""
    m = _load(_vault(tmp_path), monkeypatch)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    calls = _counting_top_stories(m, monkeypatch)
    assert m.main(["--today", TODAY.isoformat()]) == 0
    assert calls == [], f"an unchanged re-run rescored {calls}"
    daily = tmp_path / "wiki" / "briefings" / "daily-2026-12-13.md"
    daily.write_text(daily.read_text() + "\nMore.\n")
    assert m.main(["--today", TODAY.isoformat()]) == 0
    capsys.readouterr()
    assert calls == [date(2026, 12, 13)]
