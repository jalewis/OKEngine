"""lane_outcome (okengine#892): each lane's `expect:` judged against its own evidence.

The record shapes here are the real ones from a pack's weekly brief (2026-11), which wrote
nothing for 16 scheduled weeks while the run-health table showed it green.
"""
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "scripts" / "cron"))
spec = importlib.util.spec_from_file_location("lane_outcome", REPO / "scripts/cron/lane_outcome.py")
lo = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = lo
spec.loader.exec_module(lo)

WEEK = 7 * 86400.0
NOW = datetime(2026, 11, 22, 22, 0, tzinfo=timezone.utc).timestamp()
WEEKLY = {"name": "weekly-brief", "output_contract": {"completion": "run"},
          "expect": {"produces": {"namespace": "briefings", "at_least": 1, "per": "2x"},
                     "may_idle": {"max_idle_runs": 2}}}


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def rec(weeks_ago, *, status="succeeded", turns=0, writes=(), error=None, ended=True):
    """A cron-plus run record in the api:1 shape."""
    started = NOW - weeks_ago * WEEK
    return {"api": 1, "status": status, "executed_tool_call_turns": turns, "error": error,
            "started_at": _iso(started), "ended_at": _iso(started + 60) if ended else None,
            "writes": [{"operation": "created", "path": p} for p in writes]}


# The four real shapes of "ran, wrote nothing", newest first.
GATE_SKIP_OK = rec(1)                                                         # 0 turns, succeeded
GATE_SKIP_FAILED = rec(2, status="failed", error="invalid run completion: run completion "
                       "requires at least one verified write; executed writes=0")
REFUSED_WRITE = rec(3, status="failed", turns=52, error="invalid run completion: run completion "
                    "requires at least one verified write; executed writes=0")
HARD_TIMEOUT = rec(4, status="failed", error="cron-plus run exceeded hard timeout of 1200s")
WROTE = rec(5, turns=28, writes=["briefings/2026-10-18-week-in-review.md"])


def evaluate(lane, records=(), **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("interval", WEEK)
    return lo.evaluate(lane, records=records, **kw)


# ── may_idle ─────────────────────────────────────────────────────────────────────────────────


def test_every_kind_of_writeless_run_counts_toward_the_idle_streak():
    """A gate skip was recorded as `succeeded` one week and `failed` the next. Counting only
    successes, or only failures, would have missed most of the 16 silent weeks."""
    out = lo.evaluate_may_idle({"max_idle_runs": 2}, WEEKLY,
                               [GATE_SKIP_OK, GATE_SKIP_FAILED, REFUSED_WRITE, HARD_TIMEOUT, WROTE])
    assert out.state == "under", out
    assert "4 consecutive runs without a write" in out.detail


def test_a_gate_at_its_idle_limit_reads_under():
    out = lo.evaluate_may_idle({"max_idle_runs": 2}, WEEKLY, [GATE_SKIP_OK, GATE_SKIP_FAILED, WROTE])
    assert out.state == "under", out


def test_one_idle_run_under_the_limit_is_meeting():
    out = lo.evaluate_may_idle({"max_idle_runs": 2}, WEEKLY, [GATE_SKIP_OK, WROTE])
    assert out.state == "meeting" and "1 run(s)" in out.detail


def test_an_idle_streak_with_no_write_in_retention_names_where_records_begin():
    out = lo.evaluate_may_idle({"max_idle_runs": 2}, WEEKLY, [GATE_SKIP_OK, GATE_SKIP_FAILED])
    assert out.state == "under" and "every retained run since" in out.detail


def test_a_short_writeless_history_is_meeting_not_under():
    out = lo.evaluate_may_idle({"max_idle_runs": 3}, WEEKLY, [GATE_SKIP_OK])
    assert out.state == "meeting"


def test_a_run_still_in_progress_is_not_an_idle_run():
    running = rec(0, ended=False)
    out = lo.evaluate_may_idle({"max_idle_runs": 1}, WEEKLY, [running, WROTE])
    assert out.state == "meeting", out


def test_may_idle_with_no_finished_run_is_unknown():
    assert lo.evaluate_may_idle({"max_idle_runs": 2}, WEEKLY, []).state == "unknown"
    assert lo.evaluate_may_idle({"max_idle_runs": 2}, WEEKLY, [rec(0, ended=False)]).state == "unknown"


@pytest.mark.parametrize("lane, why", [
    ({"no_agent": True, "expect": {}}, "script lane"),
    ({"output_contract": {"completion": "per-selected-item"}}, "receipts"),
])
def test_lanes_whose_run_records_carry_no_writes_are_unknown_never_idle(lane, why):
    """A script lane's records always say writes=[]; a per-selected-item lane's writes live in
    receipts. Reading either as "wrote nothing" is data-says-no from no data."""
    assert lo.evaluate_may_idle({"max_idle_runs": 1}, lane, [GATE_SKIP_OK]).state == "unknown"
    out = lo.evaluate_produces({"namespace": "x", "at_least": 1, "per": "1w"}, lane,
                               [GATE_SKIP_OK], NOW, WEEK, lambda p: None)
    assert out.state == "unknown" and why in out.detail


# ── produces ─────────────────────────────────────────────────────────────────────────────────


def test_the_sixteen_silent_weeks_read_not_producing_since_the_last_write():
    records = [GATE_SKIP_OK, GATE_SKIP_FAILED, REFUSED_WRITE, HARD_TIMEOUT, WROTE]
    out = evaluate(WEEKLY, records)
    assert out.state == "not-producing", out
    assert "since 2026-10-18" in out.detail and out.last_met == NOW - 5 * WEEK


def test_a_write_inside_the_window_is_meeting():
    out = evaluate(WEEKLY, [rec(1, turns=20, writes=["briefings/a.md"]), GATE_SKIP_OK])
    assert out.state == "meeting", out


def test_fewer_pages_than_required_is_under():
    lane = {**WEEKLY, "expect": {"produces": {"namespace": "briefings", "at_least": 2, "per": "2x"}}}
    out = evaluate(lane, [rec(1, writes=["briefings/a.md"]), rec(1.5, writes=["briefings/a.md"])])
    assert out.state == "under" and "1 of 2" in out.detail, out


def test_only_the_declared_namespace_counts():
    out = evaluate(WEEKLY, [rec(1, writes=["predictions/p.md"]), rec(6, writes=["wiki/briefings/b.md"])])
    assert out.state == "not-producing" and out.last_met == NOW - 6 * WEEK, out


def test_no_write_in_retention_names_where_the_records_begin_instead_of_claiming_never():
    out = evaluate(WEEKLY, [GATE_SKIP_OK, GATE_SKIP_FAILED, REFUSED_WRITE])
    assert out.state == "not-producing" and "records begin" in out.detail, out


def test_records_that_all_fall_inside_the_first_window_are_unknown():
    lane = {**WEEKLY, "expect": {"produces": {"namespace": "briefings", "at_least": 1, "per": "4x"}}}
    out = evaluate(lane, [GATE_SKIP_OK])
    assert out.state == "unknown" and "first 4x window" in out.detail


def test_no_records_at_all_is_unknown():
    out = evaluate({**WEEKLY, "expect": {"produces": WEEKLY["expect"]["produces"]}}, [])
    assert out.state == "unknown" and "no finished run" in out.detail


def test_a_cadence_window_without_a_known_cadence_is_unknown():
    out = evaluate(WEEKLY, [WROTE], interval=None)
    assert out.shapes["produces"].state == "unknown"


def test_type_expectations_resolve_the_written_page():
    lane = {**WEEKLY, "expect": {"produces": {"type": "ma-digest", "at_least": 1, "per": "2x"}}}
    types = {"briefings/ma.md": "ma-digest", "briefings/other.md": "briefing"}
    assert evaluate(lane, [rec(1, writes=["briefings/ma.md"])], page_type=types.get).state == "meeting"
    out = evaluate(lane, [rec(1, writes=["briefings/other.md"]), rec(3, writes=["briefings/ma.md"])],
                   page_type=types.get)
    assert out.state == "not-producing", out


def test_a_written_page_whose_type_cannot_be_read_is_unknown():
    lane = {**WEEKLY, "expect": {"produces": {"type": "ma-digest", "at_least": 1, "per": "2x"}}}
    out = evaluate(lane, [rec(1, writes=["briefings/gone.md"])], page_type=lambda p: None)
    assert out.state == "unknown" and "could not be read" in out.detail


def test_produces_stops_reading_once_the_window_and_last_write_are_known():
    def records():
        yield rec(1, writes=["briefings/a.md"])
        yield rec(3, writes=["briefings/b.md"])
        raise AssertionError("read past the decided window")
    lane = {**WEEKLY, "expect": {"produces": WEEKLY["expect"]["produces"]}}
    assert lo.evaluate_produces(lane["expect"]["produces"], lane, records(), NOW, WEEK,
                                lambda p: None).state == "meeting"


# ── maintains / drains ───────────────────────────────────────────────────────────────────────


def test_maintains_reads_age_against_the_window():
    spec = {"artifact": "wiki/dashboards/x.md", "max_age": "3x"}
    assert lo.evaluate_maintains(spec, NOW - 2 * WEEK, NOW, WEEK).state == "meeting"
    stale = lo.evaluate_maintains(spec, NOW - 4 * WEEK, NOW, WEEK)
    assert stale.state == "not-producing" and "not refreshed since" in stale.detail
    assert lo.evaluate_maintains(spec, None, NOW, WEEK).state == "never-met"
    assert lo.evaluate_maintains(spec, NOW, NOW, None).state == "unknown"


def receipt(selected, state="succeeded", valid=True, **counts):
    return {"valid": valid, "state": state, "counts": {"selected": selected, **counts}}


def test_a_failed_receipt_is_not_an_empty_queue():
    """The real failed receipt ("selection manifest unavailable") carries all-zero counts. Read as
    data it says the queue is empty; it actually says the run never looked."""
    failed = receipt(0, state="failed", valid=False)
    assert lo.evaluate_drains({}, [failed, failed]).state == "unknown"
    # Either marker alone disqualifies it: a receipt can say valid and still record a failed run.
    assert lo.evaluate_drains({}, [receipt(0, state="failed")]).state == "unknown"


def test_drains_counts_consecutive_runs_that_selected_work_and_cleared_none():
    stalled = receipt(1, deferred=1)
    assert lo.evaluate_drains({"max_stalled_runs": 2}, [stalled, stalled, receipt(1, accepted=1)]
                              ).state == "under"
    assert lo.evaluate_drains({"max_stalled_runs": 3}, [stalled, stalled, receipt(1, accepted=1)]
                              ).state == "meeting"
    assert lo.evaluate_drains({}, [receipt(0)]).state == "meeting"
    assert lo.evaluate_drains({}, [stalled] * lo.DEFAULT_MAX_STALLED_RUNS).state == "under"
    assert lo.evaluate_drains({}, [{"valid": True, "counts": "x"}, receipt(1, updated=2)]
                              ).state == "meeting"


# ── combination and helpers ──────────────────────────────────────────────────────────────────


def test_a_lane_without_expect_is_undeclared():
    assert evaluate({"name": "x"}).state == "undeclared"
    assert evaluate({"name": "x", "expect": {}}).state == "undeclared"


def test_an_expect_with_no_known_shape_is_unknown():
    assert evaluate({"expect": {"produces": "not-a-mapping"}}).state == "unknown"


def test_the_outcome_is_the_worst_shape_and_keeps_the_latest_production():
    lane = {"output_contract": {"completion": "run"},
            "expect": {"maintains": {"artifact": "a", "max_age": "1w"},
                       "may_idle": {"max_idle_runs": 1}}}
    out = evaluate(lane, [GATE_SKIP_OK, WROTE], artifact_mtime=NOW - 3600)
    assert out.state == "under", out
    assert out.detail.index("consecutive") < out.detail.index("refreshed")
    assert out.last_met == NOW - 3600
    assert out.as_dict() == {"state": "under", "detail": out.detail, "last_met": "2026-11-22"}
    assert "last_met" not in lo.Outcome("unknown", "x").as_dict()


def test_shapes_share_one_lazy_read_of_the_records():
    pulled = []

    def records():
        for r in [GATE_SKIP_OK, WROTE, rec(9, writes=["briefings/z.md"])]:
            pulled.append(r)
            yield r
    out = evaluate(WEEKLY, records())
    assert out.state == "not-producing"
    # may_idle still saw the records produces had already pulled from the one-shot generator ...
    assert out.shapes["may_idle"].state == "meeting" and "1 run(s)" in out.shapes["may_idle"].detail
    # ... and neither read past the write that decided both answers.
    assert len(pulled) == 2


@pytest.mark.parametrize("spec, interval, expected", [
    ("12h", None, 43200.0), ("2d", None, 172800.0), ("1w", None, WEEK), ("3x", 100.0, 300.0),
    ("3x", None, None), ("0d", None, None), ("7", None, None), (None, None, None),
])
def test_window_seconds(spec, interval, expected):
    assert lo.window_seconds(spec, interval) == expected


@pytest.mark.parametrize("value, expected", [
    ("2026-11-22T21:00:00+00:00", datetime(2026, 11, 22, 21, tzinfo=timezone.utc).timestamp()),
    ("2026-11-22T21:00:00Z", datetime(2026, 11, 22, 21, tzinfo=timezone.utc).timestamp()),
    ("2026-11-22T21:00:00", datetime(2026, 11, 22, 21, tzinfo=timezone.utc).timestamp()),
    ("not a time", None), ("", None), (None, None),
])
def test_parse_time(value, expected):
    assert lo.parse_time(value) == expected


def test_records_without_a_parsable_start_or_writes_are_skipped_safely():
    odd = [None, {"ended_at": "x", "started_at": "nope"},
           {**GATE_SKIP_OK, "writes": None}, {**GATE_SKIP_OK, "writes": [{"path": "  "}, "x"]}]
    out = lo.evaluate_may_idle({"max_idle_runs": 5}, WEEKLY, odd + [WROTE])
    assert out.state == "meeting" and "2 run(s)" in out.detail


def test_rank_orders_worst_first():
    assert [lo.rank(s) for s in lo.STATES] == list(range(len(lo.STATES)))
    assert lo.rank("nonsense") == len(lo.STATES)


# ── script lanes judged by their corpus-journal writer (okengine#1127) ─────────────────────────

NVD = {"name": "nvd-import", "no_agent": True,
       "expect": {"produces": {"type": "vulnerability", "at_least": 1, "per": "3x",
                               "writer": "cron:nvd-import"}}}
DAY = 86400.0


def entry(days_ago, *paths, writer="cron:nvd-import", status="committed", deleted=False):
    started = _iso(NOW - days_ago * DAY)
    return {"writer": writer, "status": status, "started_at": started, "finished_at": started,
            "affected_paths": [{"path": f"wiki/{p}", "before_sha256": None,
                                "after_sha256": None if deleted else "ab"} for p in paths]}


def _vuln(path):
    return "vulnerability" if path.startswith("entities/") else "note"


def test_a_script_lane_whose_writer_stopped_is_not_producing_not_unknown():
    out = lo.evaluate(NVD, now=NOW, interval=DAY, page_type=_vuln,
                      journal=[entry(9, "entities/c/v/cve-1.md")])
    assert out.state == "not-producing", out.detail
    assert "no vulnerability page since 2026-11-13" in out.detail


def test_a_script_lane_with_recent_writes_by_its_writer_is_meeting():
    out = lo.evaluate(NVD, now=NOW, interval=DAY, page_type=_vuln,
                      journal=[entry(9, "entities/a.md"), entry(1, "entities/c/v/cve-2.md")])
    assert out.state == "meeting" and out.last_met == NOW - DAY


@pytest.mark.parametrize("journal", [
    [entry(1, "entities/b.md", writer="cron:nvd-backfill-other")],   # another writer's pages
    [entry(1, "entities/b.md", status="failed")],                     # never committed
    [entry(1, "entities/b.md", deleted=True)],                        # a removal, not production
    [entry(1, "notes/b.md")],                                         # the wrong page type
])
def test_only_committed_creations_of_the_declared_type_by_its_writer_count(journal):
    out = lo.evaluate(NVD, now=NOW, interval=DAY, page_type=_vuln,
                      journal=[entry(9, "entities/a.md"), *journal])
    assert out.state == "not-producing", out.detail


def test_a_script_lane_without_a_declared_writer_stays_unknown():
    lane = {"no_agent": True,
            "expect": {"produces": {"type": "vulnerability", "at_least": 1, "per": "3x"}}}
    out = lo.evaluate(lane, now=NOW, interval=DAY, page_type=_vuln,
                      journal=[entry(1, "entities/a.md")])
    assert out.state == "unknown" and "declare produces.writer" in out.detail


def test_an_empty_journal_is_unknown_not_not_producing():
    out = lo.evaluate(NVD, now=NOW, interval=DAY, page_type=_vuln, journal=[])
    assert out.state == "unknown" and "no finished run" in out.detail


def test_journal_evaluation_stops_reading_page_types_once_the_need_is_met():
    seen = []

    def page_type(path):
        seen.append(path)
        return "vulnerability"

    journal = [entry(0.1 * i, *(f"entities/p{i}-{j}.md" for j in range(50))) for i in range(5)]
    out = lo.evaluate(NVD, now=NOW, interval=DAY, page_type=page_type, journal=journal)
    assert out.state == "meeting" and len(seen) == 1


def test_journal_records_are_newest_first_and_skip_unparseable_entries():
    records = lo.journal_records(
        [entry(3, "entities/a.md"),
         {"writer": "cron:nvd-import", "status": "committed", "started_at": _iso(NOW),
          "affected_paths": ["junk", {"path": 7, "after_sha256": "ab"}]},
         {"writer": "cron:nvd-import", "status": "committed",
                                     "started_at": "not a time"}, "junk", entry(1, "entities/b.md")],
        "cron:nvd-import")
    assert [r["writes"] for r in records] == [[], [{"path": "wiki/entities/b.md"}],
                                              [{"path": "wiki/entities/a.md"}]]
