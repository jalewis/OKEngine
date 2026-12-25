"""fleet-health Outcomes (okengine#892): the dashboard evaluates each lane's `expect:` from its own
run records, and the result never changes the fleet's state or wakes anyone (#889)."""
import importlib.util
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
CRON = REPO / "scripts" / "cron"
sys.path.insert(0, str(CRON))
DAY = 86400.0
WEEKLY_ID, DAILY_ID, DIGEST_ID = "7c0a2e10d9c3", "7c0a2e10d9b2", "b4a96958a36d"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, CRON / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _record(runs: Path, job_id: str, days_ago: float, writes=(), status="succeeded"):
    started = datetime.fromtimestamp(time.time() - days_ago * DAY, tz=timezone.utc)
    d = runs / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{started.strftime('%Y-%m-%d_%H-%M-%S-%f')}.json").write_text(json.dumps({
        "api": 1, "job_id": job_id, "status": status, "executed_tool_call_turns": 0,
        "started_at": started.isoformat(), "ended_at": started.isoformat(), "error": None,
        "writes": [{"operation": "created", "path": p} for p in writes]}))


def _page(vault: Path, rel: str, ptype: str):
    p = vault / "wiki" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\ntype: {ptype}\ntitle: t\n---\n\nbody\n")
    return p


def _lane(name, job_id, expr, expect):
    lane = {"id": job_id, "name": name, "enabled": True, "schedule": {"kind": "cron", "expr": expr},
            "output_contract": {"completion": "run"}}
    if expect is not None:
        lane["expect"] = expect
    return lane


def _deployment(tmp: Path, monkeypatch, *, declare=True):
    """A weekly lane silent for 16 weeks beside a daily lane that keeps `briefings/` busy."""
    vault, data = tmp / "vault", tmp / "data"
    runs = data / "cron-plus" / "runs"
    weekly_expect = {"produces": {"namespace": "briefings", "at_least": 1, "per": "2x"},
                     "may_idle": {"max_idle_runs": 2}} if declare else None
    jobs = [
        _lane("weekly-brief", WEEKLY_ID, "0 16 * * 0", weekly_expect),
        _lane("daily-brief", DAILY_ID, "30 7 * * *",
              {"produces": {"namespace": "briefings", "at_least": 1, "per": "2x"}} if declare else None),
        _lane("ma-digest", DIGEST_ID, "0 15 * * 0",
              {"produces": {"type": "ma-digest", "at_least": 1, "per": "2x"}} if declare else None),
        _lane("undeclared-lane", "aaaaaaaaaaaa", "0 * * * *", None),
    ]
    (data / "cron-plus").mkdir(parents=True)
    (data / "cron-plus" / "jobs.json").write_text(json.dumps({"jobs": jobs}))
    for week in range(1, 17):
        _record(runs, WEEKLY_ID, 7 * week, status="succeeded" if week % 2 else "failed")
    _record(runs, WEEKLY_ID, 7 * 17, writes=["briefings/2026-07-26-week-in-review.md"])
    for day in range(1, 4):
        _record(runs, DAILY_ID, day, writes=[f"briefings/daily-{day}.md"])
        _page(vault, f"briefings/daily-{day}.md", "briefing")
    # The digest was written flat and has since been reshelved into a by-year shard.
    _record(runs, DIGEST_ID, 3, writes=["briefings/ma-digest-2026-11-15.md"])
    _page(vault, "briefings/2026/ma-digest-2026-11-15.md", "ma-digest")
    (tmp / "logs").mkdir()
    monkeypatch.setenv("WIKI_PATH", str(vault))
    monkeypatch.setenv("CRON_JOBS", str(data / "cron-plus" / "jobs.json"))
    monkeypatch.setenv("CRON_LOGS", str(tmp / "logs"))
    monkeypatch.setenv("OKENGINE_MEMORY_EVENTS", str(tmp / "absent-memory.events"))
    return vault, data


def _run(tmp, monkeypatch, capsys, **kw):
    vault, data = _deployment(tmp, monkeypatch, **kw)
    fh = _load("fleet_health")
    assert fh.main() == 0
    out = capsys.readouterr().out
    dash = vault / "wiki" / "dashboards"
    return fh, (dash / "fleet-health.md").read_text(), json.loads((dash / ".fleet-lanes.json").read_text()), out


def _row(dashboard: str, lane: str) -> str:
    return next(line for line in dashboard.splitlines()
                if line.startswith("| ") and f"| {lane} |" in line and "Outcome" not in line
                and re.match(r"\| \S+ (not producing|never met|under|unknown|meeting) \|", line))


def test_a_silent_lane_reads_not_producing_though_its_namespace_is_busy(tmp_path, monkeypatch, capsys):
    """Three lanes write briefings/. Judging the namespace would show the weekly lane meeting
    for every one of the 16 weeks it wrote nothing."""
    _fh, dash, sidecar, _out = _run(tmp_path, monkeypatch, capsys)
    assert sidecar["outcomes"]["weekly-brief"]["state"] == "not-producing", sidecar["outcomes"]
    row = _row(dash, "weekly-brief")
    assert "not producing" in row and "16 consecutive runs without a write" in row
    assert sidecar["outcomes"]["daily-brief"]["state"] == "meeting"
    assert sidecar["outcomes"]["undeclared-lane"]["state"] == "undeclared"


def test_a_reshelved_page_is_found_for_its_type(tmp_path, monkeypatch, capsys):
    _fh, _dash, sidecar, _out = _run(tmp_path, monkeypatch, capsys)
    assert sidecar["outcomes"]["ma-digest"]["state"] == "meeting", sidecar["outcomes"]["ma-digest"]


def test_outcomes_never_change_the_fleet_state_or_wake_anyone(tmp_path, monkeypatch, capsys):
    _fh, declared, lanes_declared, out_declared = _run(tmp_path / "a", monkeypatch, capsys)
    _fh, plain, lanes_plain, out_plain = _run(tmp_path / "b", monkeypatch, capsys, declare=False)
    status = re.compile(r"^\*\*[^*]+\*\*$", re.MULTILINE)
    assert status.search(declared).group(0) == status.search(plain).group(0)
    assert out_declared.strip().splitlines()[-1] == out_plain.strip().splitlines()[-1] == \
        json.dumps({"wakeAgent": False})
    fh = _load("fleet_health")
    for key in fh.LANE_BUCKETS:
        assert lanes_declared[key] == lanes_plain[key], key


def test_the_dashboard_counts_health_export_parses_are_unchanged(tmp_path, monkeypatch, capsys):
    """health_export reads the FIRST `<label>: <n>`; the Outcomes section sits after that line."""
    _fh, dash, sidecar, _out = _run(tmp_path, monkeypatch, capsys)
    he = _load("health_export")
    parsed = he._parse_fleet(dash)
    for key in ("stale", "critical-stale", "errored", "invalid-schedule", "off-model", "ok"):
        assert parsed[key] == len(sidecar[key]), key
    assert dash.index("🟡 never-run:") < dash.index("## Outcomes") < dash.index("## Search layer")
    # The cockpit takes the LAST `<label>: <n>` on the page (re.findall into a dict), so neither new
    # section may contain one.
    counts = re.compile(r"(ok|critical-stale|stale|errored|off-model|never-run):\s*(\d+)")
    assert not counts.search(dash[dash.index("## Outcomes"):dash.index("## Search layer")])
    assert not counts.search(dash[dash.index("## New vs decaying"):])


def test_new_vs_decaying_shows_young_lanes_and_the_longest_silent(tmp_path, monkeypatch, capsys):
    _fh, dash, _sidecar, _out = _run(tmp_path, monkeypatch, capsys)
    assert dash.index("## All enabled lanes") < dash.index("## New vs decaying")
    section = dash[dash.index("## New vs decaying"):]
    new = section[:section.index("Longest without")]
    assert "| daily-brief |" in new and "| ma-digest |" in new
    assert "| undeclared-lane | not yet |" in new
    assert "| weekly-brief |" not in new                 # its records reach back 17 weeks
    decaying = section[section.index("Longest without"):]
    assert "| weekly-brief |" in decaying and "not producing" in decaying


def test_no_lane_declaring_expect_still_renders_an_honest_section(tmp_path, monkeypatch, capsys):
    _fh, dash, sidecar, _out = _run(tmp_path, monkeypatch, capsys, declare=False)
    assert "no lane declares expect: · 4 undeclared" in dash
    assert "**Longest without meeting their expectation:**\n\nnone" in dash
    assert {o["state"] for o in sidecar["outcomes"].values()} == {"undeclared"}


def test_artifact_mtime_follows_the_newest_subdirectory(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    fh = _load("fleet_health")
    old, new = tmp_path / "raw" / "feed" / "2026-10", tmp_path / "raw" / "feed" / "2026-11"
    old.mkdir(parents=True)
    new.mkdir()
    (new / "a.json").write_text("{}")
    os.utime(old, (1_000, 1_000))
    os.utime(new, (2_000_000_000, 2_000_000_000))
    os.utime(tmp_path / "raw" / "feed", (5_000, 5_000))
    cache = {}
    assert fh._artifact_mtime("raw/feed", cache) == 2_000_000_000
    assert cache == {"raw/feed": 2_000_000_000}
    cache["raw/feed"] = 42                                   # a second lane reuses the first stat
    assert fh._artifact_mtime("raw/feed", cache) == 42
    (tmp_path / "f.md").write_text("x")
    os.utime(tmp_path / "f.md", (7_000, 7_000))
    assert fh._artifact_mtime("f.md") == 7_000
    assert fh._artifact_mtime("missing/dir") is None
    empty = tmp_path / "empty"
    empty.mkdir()
    os.utime(empty, (9_000, 9_000))
    assert fh._artifact_mtime("empty") == 9_000


def test_page_type_reads_frontmatter_and_is_none_when_unreadable(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    fh = _load("fleet_health")
    _page(tmp_path, "briefings/x.md", "weekly-review")
    assert fh._page_type("briefings/x.md") == "weekly-review"
    (tmp_path / "wiki" / "briefings" / "nofm.md").write_text("no frontmatter\n")
    assert fh._page_type("briefings/nofm.md") is None
    (tmp_path / "wiki" / "briefings" / "notype.md").write_text("---\ntitle: t\n---\n")
    assert fh._page_type("briefings/notype.md") is None
    assert fh._page_type("briefings/absent.md") is None
    assert fh._page_type("toplevel") is None
    import builtins
    real_open = builtins.open

    def unreadable(path, *a, **kw):
        if str(path).endswith("x.md"):
            raise PermissionError(path)
        return real_open(path, *a, **kw)
    monkeypatch.setattr(builtins, "open", unreadable)
    assert fh._page_type("briefings/x.md") is None


def test_page_type_without_okf_migrate_is_unknown_and_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    fh = _load("fleet_health")
    monkeypatch.setitem(sys.modules, "okf_migrate", None)     # import now raises ImportError
    assert fh._page_type("briefings/moved.md") is None
    assert "okf_migrate unavailable" in capsys.readouterr().err


def test_first_record_ts_reads_the_oldest_record_name(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    fh = _load("fleet_health")
    d = tmp_path / "runs"
    d.mkdir()
    (d / "2026-08-02_20-00-20-592208.json").write_text("{}")
    (d / "2026-11-22_21-00-57-226403.json").write_text("{}")
    (d / "notes.txt").write_text("")
    assert fh._first_record_ts(d) == datetime(2026, 8, 2, 20, 0, 20, tzinfo=timezone.utc).timestamp()
    assert fh._first_record_ts(tmp_path / "none") is None
    (tmp_path / "empty").mkdir()
    assert fh._first_record_ts(tmp_path / "empty") is None


def test_newest_json_is_newest_first_bounded_and_skips_bad_files(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    fh = _load("fleet_health")
    for i in range(5):
        (tmp_path / f"2026-11-0{i + 1}.json").write_text(json.dumps({"i": i}))
    (tmp_path / "2026-11-09.json").write_text("{not json")
    assert [r["i"] for r in fh._newest_json(tmp_path, 3)] == [4, 3]   # the bad file used a slot
    assert list(fh._newest_json(tmp_path / "absent", 3)) == []


def test_drains_reads_the_lane_receipts(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path / "vault"))
    fh = _load("fleet_health")
    rd = tmp_path / "data" / "cron-plus" / "receipts" / "d1"
    rd.mkdir(parents=True)
    for i in range(3):
        (rd / f"2026-11-2{i}.json").write_text(json.dumps(
            {"valid": True, "state": "degraded", "counts": {"selected": 1, "deferred": 1}}))
    jobs = [{"id": "d1", "name": "drain", "schedule": {"expr": "0 * * * *"},
             "expect": {"drains": {"max_stalled_runs": 3}}},
            {"id": "off", "name": "off", "enabled": False, "expect": {"drains": {}}}]
    out = fh.lane_outcomes(jobs, tmp_path / "data", time.time())
    assert list(out) == ["drain"] and out["drain"][0].state == "under"


# ── health_export: outcome metrics (AC5) ─────────────────────────────────────────────────────


def _export(tmp: Path, monkeypatch, sidecar: dict | None, *, sidecar_older=False):
    dash = tmp / "wiki" / "dashboards"
    dash.mkdir(parents=True)
    (dash / "fleet-health.md").write_text("# Fleet health\n\n- 🟢 ok: 3  ·  🟡 stale: 0 "
                                          "· 🔴 errored: 0 · 🔴 off-model: 0\n")
    if sidecar is not None:
        (dash / ".fleet-lanes.json").write_text(json.dumps(sidecar))
        if sidecar_older:
            os.utime(dash / ".fleet-lanes.json", (1_000, 1_000))
    monkeypatch.setenv("WIKI_PATH", str(tmp))
    monkeypatch.setenv("METRICS_DIR", str(tmp / "metrics"))
    monkeypatch.delenv("ALERT_WEBHOOK", raising=False)
    monkeypatch.delenv("OKENGINE_HEARTBEAT_URL", raising=False)
    return _load("health_export")


LANES = {k: [] for k in ("stale", "critical-stale", "errored", "off-model", "invalid-schedule")}


def test_outcome_metrics_are_one_state_series_per_lane_and_a_count_per_state(tmp_path, monkeypatch):
    he = _export(tmp_path, monkeypatch, {**LANES, "outcomes": {
        "weekly-brief": {"state": "not-producing", "detail": "x"},
        'odd"lane\\': {"state": "meeting"}, "bad": {"state": "nonsense"}, "worse": "x"}})
    outcomes = he._fleet_outcomes()
    assert outcomes == {"weekly-brief": "not-producing", 'odd"lane\\': "meeting"}
    lines = he.outcome_metric_lines(outcomes)
    assert 'okengine_lane_outcome{lane="weekly-brief",outcome="not-producing"} 1' in lines
    assert 'okengine_lane_outcome{lane="odd\\"lane\\\\",outcome="meeting"} 1' in lines
    assert 'okengine_lane_outcomes{outcome="not-producing"} 1' in lines
    assert 'okengine_lane_outcomes{outcome="under"} 0' in lines
    assert lines[0].startswith("# HELP okengine_lane_outcome ")


def test_outcome_metrics_do_not_change_the_overall_state(tmp_path, monkeypatch, capsys):
    he = _export(tmp_path, monkeypatch, {**LANES, "outcomes": {
        "weekly-brief": {"state": "not-producing"}, "other": {"state": "never-met"}}})
    assert he.main() == 0
    prom = (tmp_path / "metrics" / "okengine.prom").read_text()
    assert "okengine_health_overall 0" in prom
    assert 'okengine_lane_outcome{lane="weekly-brief",outcome="not-producing"} 1' in prom
    assert capsys.readouterr().out.strip().splitlines()[-1] == json.dumps({"wakeAgent": False})


def test_an_unavailable_outcome_sidecar_emits_no_outcome_series(tmp_path, monkeypatch):
    """Absent, stale, or pre-#892 sidecars are unknown — never "every lane meeting"."""
    assert _export(tmp_path / "a", monkeypatch, None)._fleet_outcomes() is None
    assert _export(tmp_path / "b", monkeypatch, {**LANES})._fleet_outcomes() is None
    stale = _export(tmp_path / "c", monkeypatch, {**LANES, "outcomes": {"x": {"state": "meeting"}}},
                    sidecar_older=True)
    assert stale._fleet_outcomes() is None
    he = _export(tmp_path / "d", monkeypatch, None)
    (tmp_path / "d" / "wiki" / "dashboards" / ".fleet-lanes.json").write_text("{not json")
    assert he._fleet_outcomes() is None
    (tmp_path / "d" / "wiki" / "dashboards" / ".fleet-lanes.json").write_text("[]")
    assert he._fleet_outcomes() is None
    assert he.outcome_metric_lines(None) == []


def test_an_outcome_evaluator_fault_never_takes_down_the_run_health_dashboard(
        tmp_path, monkeypatch, capsys):
    """Re-verification v0.15.26: `lane_outcomes` ran uncaught before the dashboard was written, so
    an informational evaluator fault left no fleet-health.md at all (#889 keeps outcomes advisory)."""
    _fh, plain, lanes_plain, _out = _run(tmp_path / "a", monkeypatch, capsys)
    vault, _data = _deployment(tmp_path / "b", monkeypatch)
    fh = _load("fleet_health")

    def boom(*_a, **_k):
        raise ValueError("evaluator fault")
    monkeypatch.setattr(fh.lane_outcome, "evaluate", boom)
    assert fh.main() == 0
    captured = capsys.readouterr()
    dash = (vault / "wiki" / "dashboards" / "fleet-health.md").read_text()
    sidecar = json.loads((vault / "wiki" / "dashboards" / ".fleet-lanes.json").read_text())
    assert "## Outcomes" in dash and "**unavailable**" in dash and "## New vs decaying" not in dash
    assert "ERROR lane outcomes unavailable this run: ValueError: evaluator fault" in captured.err
    status = re.compile(r"^\*\*[^*]+\*\*$", re.MULTILINE)
    assert status.search(dash).group(0) == status.search(plain).group(0)
    assert sidecar["outcomes"] is None
    for key in fh.LANE_BUCKETS:
        assert sidecar[key] == lanes_plain[key], key
    he = _load("health_export")
    assert he.outcome_metric_lines(None) == []


def test_a_run_record_that_is_not_utf8_is_skipped_not_raised(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    fh = _load("fleet_health")
    (tmp_path / "2026-11-01.json").write_text(json.dumps({"i": 1}))
    (tmp_path / "2026-11-02.json").write_bytes(b'{"i": "\xff\xfe"}')
    assert [r["i"] for r in fh._newest_json(tmp_path, 5)] == [1]


def test_a_script_lane_is_judged_from_its_writers_journal_entries(tmp_path, monkeypatch):
    """okengine#1127: a script lane's run records carry no writes, so its declared corpus-journal
    writer is the evidence; other writers' lines are never parsed as its production."""
    vault = tmp_path / "vault"
    page = vault / "wiki/entities/c/v/cve-1.md"
    page.parent.mkdir(parents=True)
    page.write_text("---\ntype: vulnerability\n---\n")
    monkeypatch.setenv("WIKI_PATH", str(vault))
    fh = _load("fleet_health")
    old = datetime.fromtimestamp(time.time() - 9 * 86400, tz=timezone.utc).isoformat()
    journal = vault / ".okengine/corpus/journal.jsonl"
    journal.parent.mkdir(parents=True)
    lines = [{"writer": "cron:nvd-import", "status": "committed", "started_at": old,
              "affected_paths": [{"path": "wiki/entities/c/v/cve-1.md", "after_sha256": "ab"}]},
             {"writer": "cron:other", "status": "committed",
              "started_at": datetime.now(timezone.utc).isoformat(),
              "affected_paths": [{"path": "wiki/entities/c/v/cve-1.md", "after_sha256": "ab"}]}]
    journal.write_text("\n".join(json.dumps(line) for line in lines) + "\nnot json\n")
    expect = {"produces": {"type": "vulnerability", "at_least": 1, "per": "3x",
                           "writer": "cron:nvd-import"}}
    jobs = [{"id": "n1", "name": "nvd", "no_agent": True, "schedule": {"expr": "49 13 * * *"},
             "expect": expect},
            {"id": "n2", "name": "undeclared-script", "no_agent": True,
             "schedule": {"expr": "0 * * * *"},
             "expect": {"produces": {"type": "vulnerability", "at_least": 1, "per": "3x"}}}]
    out = fh.lane_outcomes(jobs, tmp_path / "data", time.time())
    assert out["nvd"][0].state == "not-producing", out["nvd"][0].detail
    assert out["undeclared-script"][0].state == "unknown"


def test_journal_entries_without_declared_writers_or_journal_read_nothing(tmp_path):
    fh = _load("fleet_health")
    assert fh.journal_entries(tmp_path / "absent.jsonl", {"cron:x"}) == []
    present = tmp_path / "j.jsonl"
    present.write_text(json.dumps({"writer": "cron:x"}) + "\n"
                       + '"writer": "cron:x" but not json\n'
                       + json.dumps({"inner": {"writer": "cron:x"}, "writer": "cron:y"}) + "\n")
    assert fh.journal_entries(present, set()) == []
    assert fh.journal_entries(present, {"cron:x"}) == [{"writer": "cron:x"}]


def test_a_journal_written_by_corpus_transaction_is_read(tmp_path, monkeypatch):
    """The fixture is the real producer's output (okengine#1127 B1): corpus_transaction writes
    compact JSON, and a reader that matched `"writer": ` with a space found no entry on any real
    journal while every hand-written fixture passed."""
    from okengine import corpus_transaction

    vault = tmp_path / "vault"
    page = vault / "wiki/entities/c/v/cve-2.md"
    page.parent.mkdir(parents=True)
    monkeypatch.setenv("WIKI_PATH", str(vault))
    fh = _load("fleet_health")
    with corpus_transaction.mutation(vault, writer="cron:nvd-import", operation="nvd-import"):
        page.write_text("---\ntype: vulnerability\n---\n")
    with corpus_transaction.mutation(vault, writer="cron:other", operation="other"):
        (vault / "wiki/entities/c/v/cve-3.md").write_text("---\ntype: vulnerability\n---\n")
    journal = vault / ".okengine/corpus/journal.jsonl"
    assert '"writer": ' not in journal.read_text(), "the producer's format changed; re-check the reader"
    entries = fh.journal_entries(journal, {"cron:nvd-import"})
    assert [e["writer"] for e in entries] == ["cron:nvd-import"]
    jobs = [{"id": "n1", "name": "nvd", "no_agent": True, "schedule": {"expr": "49 13 * * *"},
             "expect": {"produces": {"type": "vulnerability", "at_least": 1, "per": "3x",
                                     "writer": "cron:nvd-import"}}}]
    out = fh.lane_outcomes(jobs, tmp_path / "data", time.time())
    assert out["nvd"][0].state == "meeting", out["nvd"][0].detail
