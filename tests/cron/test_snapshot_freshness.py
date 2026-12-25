"""snapshot_freshness (okengine#1152): the engine's snapshot histories still grow, and the copy the
operator sees is the one the producer appends to.

The fixture layout is the one a live deployment had: the producers appended daily to
wiki/operational/*-snapshots.md, while the cockpit nav listed single-row copies from 2026-06-29
under wiki/dashboards/, so the operator saw a history that never grew.
"""
import importlib.util
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "scripts" / "cron"))
spec = importlib.util.spec_from_file_location(
    "snapshot_freshness", REPO / "scripts/cron/snapshot_freshness.py")
sf = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sf
spec.loader.exec_module(sf)

DAY = 86400.0
TODAY = date(2026, 12, 17)
HEADER = "# KB health snapshots\n\n| date | fm-valid% |\n|---|---|\n"


def _daily(_expr):
    return DAY


def _job(script, name="lane", expr="50 22 * * *", **extra):
    return {"name": name, "script": script, "schedule": {"kind": "cron", "expr": expr}, **extra}


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _history(wiki, page, *days):
    rows = "".join(f"| {d} | 99.9 |\n" for d in days)
    return _write(wiki / f"{page}.md", HEADER + rows)


def _nav(*paths):
    return {"cockpit": {"dashboards": [{"group": "Snapshots",
                                        "items": [{"path": p} for p in paths]}]}}


def test_newest_row_takes_the_latest_valid_date():
    text = HEADER + "| 2026-07-01 | 1 |\n| 2026-12-16 | 2 |\n| 2026-09-01 | 3 |\n"
    assert sf.newest_row(text) == date(2026, 12, 16)


def test_newest_row_skips_impossible_dates_and_reports_no_rows_as_none():
    assert sf.newest_row(HEADER + "| 2026-13-40 | x |\n| 2026-06-29 | y |\n") == date(2026, 6, 29)
    assert sf.newest_row(HEADER) is None, "a table without dated rows must be None, not a date"
    assert sf.newest_row("| 2026-99-99 | x |\n") is None


@pytest.mark.parametrize(("interval_s", "days"), [(DAY, 2), (3600.0, 1), (7 * DAY, 14),
                                                  (1.5 * DAY, 3)])
def test_max_age_is_twice_the_cadence_in_whole_days(interval_s, days):
    assert sf.max_age_days(interval_s) == days


def test_a_history_within_twice_the_cadence_is_ok(tmp_path):
    _history(tmp_path, "operational/kb-health-snapshots", "2026-12-14", "2026-12-15")
    findings = sf.check_histories([_job("kb_health.py")], tmp_path, TODAY, _daily)
    assert findings == [("ok", "operational/kb-health-snapshots",
                         "newest row 2026-12-15 (2 days old, limit 2)")]


def test_a_history_past_twice_the_cadence_is_stale(tmp_path):
    _history(tmp_path, "operational/page-quality-snapshots", "2026-06-29")
    findings = sf.check_histories(
        [_job("/opt/data/scripts/page_quality_audit.py", name="page-quality-audit",
              expr="25 22 * * *")], tmp_path, TODAY, _daily)
    assert len(findings) == 1
    state, page, detail = findings[0]
    assert (state, page) == ("warn", "operational/page-quality-snapshots")
    assert "newest row 2026-06-29 is 171 days old" in detail
    assert "page-quality-audit runs '25 22 * * *'" in detail
    assert "older than 2 days" in detail


def test_one_day_past_the_limit_is_the_first_stale_day(tmp_path):
    _history(tmp_path, "operational/queue-snapshots", "2026-12-14")
    findings = sf.check_histories([_job("lint_watcher.py")], tmp_path, TODAY, _daily)
    assert findings[0][0] == "warn", "3 days old against a 2-day limit must warn"


def test_missing_unparseable_and_unscheduled_histories_are_unknown_not_stale(tmp_path):
    _write(tmp_path / "operational" / "field-loss-snapshots.md", HEADER)
    jobs = [_job("kb_health.py", name="kb-health-refresh"),
            _job("detect_field_loss.py"),
            _job("lint_watcher.py", name="lint-watcher", expr="bogus")]

    def interval(expr):
        return None if expr == "bogus" else DAY

    findings = {page: (state, detail) for state, page, detail in
                sf.check_histories(jobs, tmp_path, TODAY, interval)}
    assert findings["operational/kb-health-snapshots"] == (
        "unknown", "no history yet (kb-health-refresh has not appended a row)")
    assert findings["operational/field-loss-snapshots"] == (
        "unknown", "history has no parseable dated row")
    assert findings["operational/queue-snapshots"] == (
        "unknown", "cadence of lint-watcher ('bogus') is unknown")


def test_disabled_foreign_and_malformed_jobs_are_not_producers():
    jobs = [_job("kb_health.py", enabled=False), _job("entity_link.py"), "not-a-job",
            {"name": "no-script"}]
    assert sf.producer_jobs(jobs) == {}
    assert sf.check_histories(jobs, Path("/nonexistent"), TODAY, _daily) == []


def test_cockpit_nav_prefers_the_composed_schema(tmp_path):
    _write(tmp_path / "schema.yaml", json.dumps(_nav("dashboards/from-schema")))
    _write(tmp_path / ".okengine" / "composed-schema.yaml",
           json.dumps(_nav("/dashboards/from-composed/")))
    assert sf.cockpit_nav(tmp_path) == ["dashboards/from-composed"]


def test_cockpit_nav_falls_back_to_schema_yaml_and_skips_malformed_entries(tmp_path):
    schema = {"cockpit": {"dashboards": [
        "not-a-group", {"group": "no items"}, {"items": "not-a-list"},
        {"items": [{"path": "dashboards/kb-health-snapshots"}, {"title": "no path"}, "bare"]}]}}
    _write(tmp_path / "schema.yaml", json.dumps(schema))
    assert sf.cockpit_nav(tmp_path) == ["dashboards/kb-health-snapshots"]


@pytest.mark.parametrize("text", ["cockpit: [unclosed", "- a list\n- not a mapping\n",
                                  "cockpit: plain\n", "cockpit:\n  dashboards: plain\n", ""])
def test_cockpit_nav_without_a_usable_block_lists_nothing(tmp_path, text):
    _write(tmp_path / "schema.yaml", text)
    assert sf.cockpit_nav(tmp_path) == []


def test_cockpit_nav_without_a_schema_lists_nothing(tmp_path):
    assert sf.cockpit_nav(tmp_path) == []


def test_nav_pointing_at_a_frozen_copy_is_flagged_once(tmp_path):
    """The live defect: nav lists dashboards/<history>, which holds one row from 2026-06-29."""
    _history(tmp_path, "operational/kb-health-snapshots", "2026-12-16")
    _history(tmp_path, "dashboards/kb-health-snapshots", "2026-06-29")
    findings = sf.check_shadows(tmp_path, ["dashboards/kb-health-snapshots",
                                           "operational/page-quality-snapshots",
                                           "dashboards/kb-health"])
    assert findings == [(
        "warn", "dashboards/kb-health-snapshots",
        "the cockpit dashboards nav lists dashboards/kb-health-snapshots, but the producer "
        "appends to operational/kb-health-snapshots; point the nav at "
        "operational/kb-health-snapshots")]


def test_an_unlisted_copy_outside_operational_is_still_flagged(tmp_path):
    """The cockpit auto-lists every dashboards/ page, so an unlisted copy is visible too."""
    _history(tmp_path, "operational/queue-snapshots", "2026-12-16")
    _history(tmp_path, "dashboards/queue-snapshots", "2026-06-29")
    findings = sf.check_shadows(tmp_path, [])
    assert [(s, p) for s, p, _d in findings] == [("warn", "dashboards/queue-snapshots")]
    assert "appends to operational/queue-snapshots" in findings[0][2]


def test_nested_copies_are_flagged_and_archived_copies_are_not(tmp_path):
    _history(tmp_path, "operational/kb-health-snapshots", "2026-12-16")
    _history(tmp_path, "dashboards/health/kb-health-snapshots", "2026-06-29")
    _history(tmp_path, "dashboards/_archive/kb-health-snapshots", "2026-06-29")
    _history(tmp_path, "dashboards/.trash/kb-health-snapshots", "2026-06-29")
    findings = sf.check_shadows(tmp_path, [])
    assert [p for _s, p, _d in findings] == ["dashboards/health/kb-health-snapshots"]


def test_the_real_history_is_never_a_shadow(tmp_path):
    _history(tmp_path, "operational/kb-health-snapshots", "2026-12-16")
    assert sf.check_shadows(tmp_path, ["operational/kb-health-snapshots"]) == []


def test_markdown_renders_each_finding_and_an_empty_fleet_as_unknown():
    lines = sf.markdown([("warn", "dashboards/x", "copy"), ("ok", "operational/y", "fine"),
                         ("unknown", "operational/z", "no history")])
    assert lines[0] == "## Snapshot histories"
    assert "| 🟡 warn | dashboards/x | copy |" in lines
    assert "| 🟢 ok | operational/y | fine |" in lines
    assert "| ⚪ unknown | operational/z | no history |" in lines
    empty = sf.markdown([])
    assert "⚪ **unknown** — no snapshot producer is enabled on this deployment" in empty


def test_fleet_health_dashboard_reports_the_frozen_nav_copy(tmp_path, monkeypatch, capsys):
    """End to end through fleet_health.main: before #1152 the dashboard had no section and the
    frozen copy the cockpit showed went unreported."""
    wiki = tmp_path / "wiki"
    # The live history must stay fresh whenever the suite runs: fixed dates aged it into `warn`,
    # which left fleet_health's non-warn snapshot branch unexercised and main's coverage red.
    today = date.today()
    _history(wiki, "operational/kb-health-snapshots",
             (today - timedelta(days=1)).isoformat(), today.isoformat())
    _history(wiki, "dashboards/kb-health-snapshots", "2026-06-29")
    _write(tmp_path / "schema.yaml", json.dumps(_nav("dashboards/kb-health-snapshots")))
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps({"jobs": [_job("kb_health.py", name="kb-health-refresh")]}))
    (tmp_path / "logs").mkdir()
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    monkeypatch.setenv("CRON_JOBS", str(jobs))
    monkeypatch.setenv("CRON_LOGS", str(tmp_path / "logs"))
    fh_spec = importlib.util.spec_from_file_location(
        "fleet_health_1152", REPO / "scripts/cron/fleet_health.py")
    fh = importlib.util.module_from_spec(fh_spec)
    sys.modules[fh_spec.name] = fh
    fh_spec.loader.exec_module(fh)
    assert fh.main() == 0
    dashboard = (wiki / "dashboards" / "fleet-health.md").read_text(encoding="utf-8")
    assert "## Snapshot histories" in dashboard
    assert "| 🟡 warn | dashboards/kb-health-snapshots |" in dashboard
    assert "| 🟢 ok | operational/kb-health-snapshots |" in dashboard, "the live history is healthy"
    assert "🟡 snapshot dashboards/kb-health-snapshots:" in capsys.readouterr().out
