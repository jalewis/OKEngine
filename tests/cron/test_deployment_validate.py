"""deployment-validate pin check — the stamp keys must MATCH what ensure-runtime writes.

Born from a live near-miss: the check read `engine`/`hermes` while ensure-runtime.sh
writes `engine_release`/`hermes_pin`, so both comparisons were vacuous and a stale
v0.6.1 deployment pin sailed through weekly validation. These tests pin the real key
contract from BOTH sides: the parser against a stamp in ensure-runtime's exact format,
and drift in either direction FAILing.
"""
import ast
import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parent.parent.parent
# okengine#405: the 13 check_* functions were extracted into the shared checks library; these tests
# drive them there. deployment_validate.py is now a thin wrapper (its main() writes the dashboard),
# exercised via VALIDATE_MOD in the one report-write test below.
MOD = REPO / "scripts" / "cron" / "deployment_checks.py"
VALIDATE_MOD = REPO / "scripts" / "cron" / "deployment_validate.py"


def _run_check(tmp_path, monkeypatch, pin: dict, stamp: str | None):
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    (vault / "wiki").mkdir(parents=True)
    data.mkdir()
    (vault / "engine.version").write_text(yaml.safe_dump(pin))
    if stamp is not None:
        (data / "engine-runtime.yaml").write_text(stamp)
    monkeypatch.setenv("WIKI_PATH", str(vault))
    monkeypatch.setenv("OKENGINE_DATA_DIR", str(data))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    m.check_pins()
    return list(m.F)


def _stamp(release="v0.9.0", hermes="v2026.7.1"):
    # EXACTLY the format ensure-runtime.sh emits (keys are the contract under test)
    return (f"engine_release: {release}\nhermes_pin: {hermes}\n"
            f"hermes_sha: abc123\nengine_sha: def456\n")


def test_matching_pins_pass(tmp_path, monkeypatch):
    f = _run_check(tmp_path, monkeypatch,
                   {"engine": "okengine", "version": "v0.9.0", "hermes_pin": "v2026.7.1"},
                   _stamp())
    assert f == [], f


def test_cron_plus_installed_revision_must_match_staged_manifest_pin(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    hermes = tmp_path / "hermes"
    vault.mkdir(); hermes.mkdir()
    (data / "config").mkdir(parents=True)
    (data / "plugins" / "cron-plus" / ".git").mkdir(parents=True)
    (vault / "engine.version").write_text("version: v0.9.0\nhermes_pin: v2026.7.1\n")
    (data / "engine-runtime.yaml").write_text(_stamp())
    expected = "a" * 40
    (data / "config" / "cron-plus.pin").write_text(expected + "\n")
    (data / "plugins" / "cron-plus" / ".git" / "HEAD").write_text("b" * 40 + "\n")

    spec = importlib.util.spec_from_file_location("deployment_checks_cron_pin", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.F.clear(); m.VAULT, m.DATA, m.HERMES = vault, data, hermes
    m.check_pins()

    assert any(level == "FAIL" and "cron-plus installed HEAD" in msg
               for level, _, msg in m.F), m.F


def test_cron_plus_installed_revision_matching_staged_pin_is_clean(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    hermes = tmp_path / "hermes"
    vault.mkdir(); hermes.mkdir()
    (data / "config").mkdir(parents=True)
    (data / "plugins" / "cron-plus" / ".git").mkdir(parents=True)
    (vault / "engine.version").write_text("version: v0.9.0\nhermes_pin: v2026.7.1\n")
    (data / "engine-runtime.yaml").write_text(_stamp())
    expected = "a" * 40
    (data / "config" / "cron-plus.pin").write_text(expected + "\n")
    (data / "plugins" / "cron-plus" / ".git" / "HEAD").write_text(expected + "\n")

    spec = importlib.util.spec_from_file_location("deployment_checks_cron_pin_ok", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.F.clear(); m.VAULT, m.DATA, m.HERMES = vault, data, hermes
    m.check_pins()

    assert not any(level == "FAIL" for level, _, _ in m.F), m.F


def test_engine_series_drift_fails(tmp_path, monkeypatch):
    f = _run_check(tmp_path, monkeypatch,
                   {"version": "v0.6.1", "hermes_pin": "v2026.7.1"}, _stamp())
    assert any(lvl == "FAIL" and "v0.6.1" in msg for lvl, _, msg in f), f


def test_hermes_pin_drift_fails(tmp_path, monkeypatch):
    f = _run_check(tmp_path, monkeypatch,
                   {"version": "v0.9.0", "hermes_pin": "v2026.6.19"}, _stamp())
    assert any(lvl == "FAIL" and "v2026.6.19" in msg for lvl, _, msg in f), f


def test_keyless_stamp_warns_not_silently_passes(tmp_path, monkeypatch):
    """A stamp without the expected keys must WARN 'undetectable', never pass clean —
    the vacuous-comparison regression."""
    f = _run_check(tmp_path, monkeypatch, {"version": "v0.9.0"},
                   "some_other_key: v9.9.9\n")
    assert any(lvl == "WARN" and "undetectable" in msg for lvl, _, msg in f), f


def test_hermes_pin_one_sided_warns_not_silently_passes(tmp_path, monkeypatch):
    """M22 one-sided-drift rule on the hermes_pin leg (sibling of the engine_release leg): an
    older/partial ensure-runtime stamp can carry engine_release but NO hermes_pin (the key postdates
    okengine#119). engine.version still pins a Hermes, so `hp and hr and hp != hr` short-circuits to
    a silent PASS — a stale Hermes pin sails through the pin-drift gate. It must WARN 'undetectable',
    never pass clean (invariant-audit completeness sweep)."""
    f = _run_check(tmp_path, monkeypatch,
                   {"version": "v0.9.0", "hermes_pin": "v2026.7.1"},   # engine.version pins a Hermes
                   "engine_release: v0.9.0\n")                          # stamp has NO hermes_pin key
    assert any(lvl == "WARN" and "hermes_pin" in msg and "undetectable" in msg
               for lvl, _, msg in f), f
    assert not any(lvl == "FAIL" for lvl, _, msg in f), f               # not a FAIL — it's undetectable


def test_stamp_format_matches_ensure_runtime():
    """Cross-file contract: the keys this validator reads must be the keys
    ensure-runtime.sh actually prints."""
    src = (REPO / "scripts" / "ensure-runtime.sh").read_text()
    for key in ("engine_release", "hermes_pin"):
        assert re.search(rf"printf '{key}: %s", src), \
            f"ensure-runtime.sh no longer writes '{key}:' — update deployment_validate.check_pins"


def _run_crons_check(tmp_path, monkeypatch, jobs):
    import json as _json
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    (vault / "wiki").mkdir(parents=True, exist_ok=True)
    (data / "cron-plus").mkdir(parents=True, exist_ok=True)
    (data / "scripts").mkdir(exist_ok=True)
    for j in jobs:
        s = j.get("script", "")
        if s and not s.startswith("/"):
            (data / "scripts" / s).write_text("# stub\n")
    (data / "cron-plus" / "jobs.json").write_text(_json.dumps({"jobs": jobs}))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    m.check_crons()
    return list(m.F)


def test_backlinks_refresh_no_longer_requires_iwe(tmp_path, monkeypatch):
    """okengine#179: backlinks-refresh builds the graph in-process (no iwe), so an enabled
    backlinks-refresh with no iwe binary must NOT fail (the old #168 dependency is gone)."""
    jobs = [{"id": "007c0b16b658", "name": "backlinks-refresh", "enabled": True,
             "script": "backlinks_refresh.py"}]
    monkeypatch.delenv("IWE_BIN", raising=False)
    f = _run_crons_check(tmp_path, monkeypatch, jobs)
    assert not [x for x in f if x[0] == "FAIL" and "iwe" in x[2]], f


def _run_tz_check(tmp_path, monkeypatch, jobs, tz, plugin_tz_aware=None):
    """Drive check_timezone with a jobs.json, a TZ env (None = unset), and optionally a
    staged cron-plus plugin jobs.py (plugin_tz_aware True/False stages a TZ-aware/UTC-naive
    stub; None stages no plugin)."""
    import json as _json
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    (vault / "wiki").mkdir(parents=True, exist_ok=True)
    (data / "cron-plus").mkdir(parents=True, exist_ok=True)
    (data / "cron-plus" / "jobs.json").write_text(_json.dumps({"jobs": jobs}))
    if plugin_tz_aware is not None:
        pdir = data / "plugins" / "cron-plus"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "jobs.py").write_text(
            "name = os.environ.get('CRON_TZ') or os.environ.get('TZ')\n"
            if plugin_tz_aware else
            "cron_base = cron_base.replace(tzinfo=timezone.utc)\n")
    monkeypatch.delenv("TZ", raising=False)
    if tz is not None:
        monkeypatch.setenv("TZ", tz)
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    m.check_timezone()
    return list(m.F)


def _daily(name, expr="30 7 * * *"):
    return {"id": name, "name": name, "enabled": True,
            "schedule": {"expr": expr}}


def test_tz_unset_with_daily_brief_warns(tmp_path, monkeypatch):
    """okengine#177 structural catch: no TZ + a fixed-hour daily lane = briefs fire in
    UTC, not the operator's local morning. Must WARN (UTC is legit, so not a FAIL)."""
    f = _run_tz_check(tmp_path, monkeypatch, [_daily("daily-brief")], tz=None)
    assert any(lvl == "WARN" and "UTC" in msg and "daily-brief" in msg
               for lvl, _, msg in f), f


def test_tz_utc_literal_with_daily_brief_warns(tmp_path, monkeypatch):
    f = _run_tz_check(tmp_path, monkeypatch, [_daily("daily-brief")], tz="UTC")
    assert any(lvl == "WARN" for lvl, _, msg in f), f


def test_tz_unset_with_weekly_fixed_hour_lane_warns(tmp_path, monkeypatch):
    """Weekly and @jitter:weekly schedules carry the same local-hour intent as daily lanes."""
    f = _run_tz_check(tmp_path, monkeypatch, [_daily("weekly-audit", "0 20 * * 0")], tz=None)
    assert any(lvl == "WARN" and "weekly-audit" in msg for lvl, _, msg in f), f


def test_real_tz_with_daily_brief_is_clean(tmp_path, monkeypatch):
    """A real local zone + a TZ-aware plugin honors the local hour — nothing to flag."""
    f = _run_tz_check(tmp_path, monkeypatch, [_daily("daily-brief")],
                      tz="America/New_York", plugin_tz_aware=True)
    assert f == [], f


def test_stale_next_run_at_from_tz_value_change_warns(tmp_path, monkeypatch):  # okengine#326 [29]
    """Valid zone + tz-aware plugin, but next_run_at was computed under a DIFFERENT tz (here as if
    UTC), so it fires at the wrong local hour. cron-plus won't recompute a populated next_run_at, so
    check_timezone must flag it to be nulled — the prior branches only covered unset->set + naive."""
    job = _daily("daily-brief")                          # 30 7 * * *  -> 07:30 local
    job["next_run_at"] = "2026-07-23T07:30:00+00:00"     # 07:30 UTC = 03:30 America/New_York -> wrong hour
    f = _run_tz_check(tmp_path, monkeypatch, [job], tz="America/New_York", plugin_tz_aware=True)
    assert any(lvl == "WARN" and "different timezone" in msg.lower() and "daily-brief" in msg
               for lvl, _, msg in f), f


def test_correct_next_run_at_under_current_tz_is_clean(tmp_path, monkeypatch):  # okengine#326 [29]
    """A next_run_at that lands on the schedule's local hour under the current tz is NOT flagged."""
    job = _daily("daily-brief")                          # 07:30 local
    job["next_run_at"] = "2026-07-23T11:30:00+00:00"     # 11:30 UTC = 07:30 America/New_York -> correct
    f = _run_tz_check(tmp_path, monkeypatch, [job], tz="America/New_York", plugin_tz_aware=True)
    assert f == [], f


def test_real_tz_but_stale_utc_naive_plugin_fails(tmp_path, monkeypatch):
    """The stale-pin regression: TZ is set but the installed cron-plus is UTC-naive, so it
    silently ignores TZ and briefs run in UTC. Explicit intent violated -> FAIL, not WARN."""
    f = _run_tz_check(tmp_path, monkeypatch, [_daily("daily-brief")],
                      tz="America/New_York", plugin_tz_aware=False)
    assert any(lvl == "FAIL" and "UTC-naive" in msg and "daily-brief" in msg
               for lvl, _, msg in f), f


def test_real_tz_unknown_plugin_does_not_false_fail(tmp_path, monkeypatch):
    """If the plugin isn't readable we can't tell it's stale — don't manufacture a FAIL
    (check_crons/post-deploy already cover a missing plugin)."""
    f = _run_tz_check(tmp_path, monkeypatch, [_daily("daily-brief")],
                      tz="America/New_York", plugin_tz_aware=None)
    assert not [x for x in f if x[0] == "FAIL"], f


def test_tz_unset_but_no_daily_lane_is_clean(tmp_path, monkeypatch):
    """Interval/hourly lanes are TZ-agnostic in effect — don't warn on a UTC deployment
    that has no fixed-hour daily brief."""
    hourly = {"id": "x", "name": "raw-drain", "enabled": True,
              "schedule": {"expr": "17 */2 * * *"}}
    f = _run_tz_check(tmp_path, monkeypatch, [hourly], tz=None)
    assert f == [], f


def test_disabled_daily_lane_does_not_warn(tmp_path, monkeypatch):
    j = _daily("daily-brief")
    j["enabled"] = False
    f = _run_tz_check(tmp_path, monkeypatch, [j], tz=None)
    assert f == [], f


def _run_runtime_ownership(tmp_path, monkeypatch, dirs, euid, plant_jobs_json=False):
    """Drive check_runtime_ownership: create the given /opt/data subdirs (owned by the real test
    uid) and monkeypatch os.geteuid so the check sees `euid` as the lane uid. euid != real uid
    simulates the muddle (runtime tree owned by someone the lane isn't). plant_jobs_json also lays
    down cron-plus/jobs.json (okengine#193 — the critical file the dir-level check misses)."""
    data = tmp_path / "data"
    for rel in dirs:
        (data / rel).mkdir(parents=True, exist_ok=True)
    if plant_jobs_json:
        (data / "cron-plus").mkdir(parents=True, exist_ok=True)
        (data / "cron-plus" / "jobs.json").write_text('{"jobs": []}')
    monkeypatch.setattr("os.geteuid", lambda: euid)
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = tmp_path / "vault", data
    m.check_runtime_ownership()
    return list(m.F)


def test_runtime_dir_wrong_owner_fails(tmp_path, monkeypatch):
    """The uid muddle: /opt/data owned by a uid the lane isn't -> the ticker can't write
    .tick.lock and the scheduler dies. Must FAIL and name the mis-owned dir."""
    import os
    f = _run_runtime_ownership(tmp_path, monkeypatch,
                               ["cron-plus", "plugins/cron-plus"], euid=os.getuid() + 1)
    assert any(lvl == "FAIL" and "cron-plus" in msg and "not owned by the lane uid" in msg
               for lvl, _, msg in f), f


def test_runtime_dir_correct_owner_is_clean(tmp_path, monkeypatch):
    import os
    f = _run_runtime_ownership(tmp_path, monkeypatch,
                               ["cron-plus", "plugins/cron-plus", "scripts"], euid=os.getuid())
    assert f == [], f


def test_runtime_ownership_no_dirs_does_not_crash(tmp_path, monkeypatch):
    import os
    f = _run_runtime_ownership(tmp_path, monkeypatch, [], euid=os.getuid() + 1)
    assert f == [], f


def test_runtime_ownership_root_lane_is_exempt(tmp_path, monkeypatch):
    """A lane running as root (euid 0) can write any-owner files — no muddle. Don't false-FAIL on
    a tree it doesn't 'own' (the failure mode is a NON-root lane uid that mismatches the tree)."""
    f = _run_runtime_ownership(tmp_path, monkeypatch,
                               ["cron-plus", "plugins/cron-plus"], euid=0)
    assert f == [], f


def test_runtime_ownership_covers_qmd_and_state(tmp_path, monkeypatch):  # invariant-audit M-B4.3
    """qmd (search index bind-source) and state/ join the runtime tree — a root-recreated one is
    unwritable by the lane uid and silently kills the index rebuild / stateful lanes, exactly like
    jobs.json. The ownership check must cover them, not just cron-plus/scripts/config."""
    import os
    f = _run_runtime_ownership(tmp_path, monkeypatch, ["qmd", "state"], euid=os.getuid() + 1)
    assert any(lvl == "FAIL" and "qmd" in msg for lvl, _, msg in f), f
    assert any("state" in msg for _, _, msg in f), f


def _run_schema_check(tmp_path, vault_schema, artifact):
    """Drive check_schema with a vault schema.yaml and an on-disk composed-schema.yaml artifact."""
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".okengine").mkdir()
    (data / "scripts").mkdir(parents=True)
    (vault / "schema.yaml").write_text(vault_schema, encoding="utf-8")
    (vault / ".okengine" / "composed-schema.yaml").write_text(artifact, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    m.check_schema()
    return list(m.F)


def test_stale_composed_schema_artifact_fails(tmp_path):  # invariant-audit #12
    """A governing artifact that differs from fresh source composition blocks validation."""
    schema = "types:\n  entity: {required: [type, name]}\npartitioning: {namespaces: {entities: {}}}\n"
    stale = "types:\n  STALE_ONLY_TYPE: {}\npartitioning: {namespaces: {}}\n"
    f = _run_schema_check(tmp_path, schema, stale)
    assert any(lvl == "FAIL" and "DIVERGES" in msg and "composed-schema" in msg
               for lvl, _, msg in f), f


def test_schema_document_comparison_is_exact_and_ignores_generated_metadata(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    fresh = {"types": {"source": {}}, "field_enums": {"status": {"enum": "status"}}}
    same = {**fresh, "_generated": "test", "_fragments": [["ext:x", {}]]}
    assert m._schema_documents_equal(fresh, same)
    changed = {**same, "field_enums": {"status": {"enum": "other"}}}
    assert not m._schema_documents_equal(fresh, changed)
    removed = {"types": {"source": {}}, "_generated": "test"}
    assert not m._schema_documents_equal(fresh, removed)


def test_in_sync_composed_schema_artifact_is_clean(tmp_path):
    """When the artifact matches the live recompose (the fresh state every enable/disable and deploy
    leaves), no drift WARN fires."""
    import importlib.util as _il
    # recompose the same schema live so the artifact is byte-for-byte in sync
    sl_spec = _il.spec_from_file_location("schema_lib", MOD.parent / "schema_lib.py")
    sl = _il.module_from_spec(sl_spec)
    sys.modules["schema_lib"] = sl
    sl_spec.loader.exec_module(sl)
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".okengine").mkdir()
    schema = "types:\n  entity: {required: [type, name]}\npartitioning: {namespaces: {entities: {}}}\n"
    (vault / "schema.yaml").write_text(schema, encoding="utf-8")
    live = sl.compose_schema(vault)[0]
    (vault / ".okengine" / "composed-schema.yaml").write_text(yaml.safe_dump(live), encoding="utf-8")
    (tmp_path / "data" / "scripts").mkdir(parents=True)
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, tmp_path / "data"
    m.check_schema()
    assert not any("STALE" in msg for _, _, msg in m.F), list(m.F)


def _run_partition_check(tmp_path, monkeypatch, schema: str, pages: dict):
    """Load the module and run ONLY check_partition_dups against a hand-built vault.
    pages: {wiki-relative-path-without-.md: frontmatter-type}."""
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "schema.yaml").write_text(schema)
    for rel, typ in pages.items():
        p = vault / "wiki" / (rel + ".md")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"---\ntype: {typ}\n---\n")
    monkeypatch.setenv("WIKI_PATH", str(vault))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT = vault
    m.check_partition_dups()
    return list(m.F)


_CVE_SCHEMA = ("partitioning:\n  namespaces:\n"
               "    cves: {strategy: by-date, date_field: date_added, reshard_by: year}\n"
               "types:\n  cve: {}\n")


def test_partition_dup_fails(tmp_path, monkeypatch):
    """okengine#54: the same slug at the flat root AND a shard is the double-count bug — a FAIL,
    caught at the earliest gate before it inflates every downstream count."""
    f = _run_partition_check(tmp_path, monkeypatch, _CVE_SCHEMA, {
        "cves/CVE-2026-45659": "cve",            # stale flat copy
        "cves/2026/07/CVE-2026-45659": "cve",    # canonical shard
        "cves/2026/06/CVE-2026-48558": "cve",    # a clean, unique CVE
    })
    fails = [x for x in f if x[0] == "FAIL" and x[1] == "partition-dups"]
    assert len(fails) == 1, f
    assert "CVE-2026-45659" in fails[0][2] and "CVE-2026-48558" not in fails[0][2]


def test_partition_no_dups_passes(tmp_path, monkeypatch):
    """Each slug once (across shards) -> clean, no finding. A flat namespace is exempt entirely."""
    f = _run_partition_check(tmp_path, monkeypatch, _CVE_SCHEMA, {
        "cves/2026/07/CVE-2026-45659": "cve",
        "cves/2026/06/CVE-2026-48558": "cve",
    })
    assert [x for x in f if x[1] == "partition-dups"] == []


def test_partition_tombstoned_copy_not_a_dup(tmp_path, monkeypatch):
    """A tombstoned page (e.g. a same-story dedup loser left at its old shard path with
    superseded_by) is intentionally superseded — it inflates no count and must NOT be flagged
    as a #54 live duplicate. Only >=2 LIVE copies of a slug are a dup."""
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "schema.yaml").write_text(_CVE_SCHEMA)
    # same slug at two shard paths, but one is tombstoned -> exactly one LIVE -> not a dup
    (vault / "wiki" / "cves" / "2026" / "07").mkdir(parents=True)
    (vault / "wiki" / "cves" / "2026" / "07" / "CVE-2026-45659.md").write_text(
        "---\ntype: cve\n---\n# live\n")
    (vault / "wiki" / "cves" / "2026").mkdir(parents=True, exist_ok=True)
    (vault / "wiki" / "cves" / "2026" / "CVE-2026-45659.md").write_text(
        "---\ntype: cve\nstatus: tombstoned\nsuperseded_by: cves/2026/07/CVE-2026-45659\n---\n# dead\n")
    monkeypatch.setenv("WIKI_PATH", str(vault))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT = vault
    m.check_partition_dups()
    assert [x for x in m.F if x[1] == "partition-dups"] == []
    # sanity: two LIVE copies of the same slug still FAIL
    (vault / "wiki" / "cves" / "2026" / "CVE-2026-45659.md").write_text("---\ntype: cve\n---\n# live2\n")
    m.F.clear()
    m.check_partition_dups()
    assert [x for x in m.F if x[1] == "partition-dups"], "two LIVE copies must still FAIL"


def test_stale_stamp_selfheals_against_running_engine(tmp_path, monkeypatch):
    """okengine#192: an image roll without a re-stamp leaves the runtime stamp behind the RUNNING
    engine, so About reports the wrong version. check_pins compares the stamp to the baked
    $HERMES/.okengine_release, refreshes the stamp (About corrects on next read), and WARNs so the
    missing re-stamp in the roll is visible."""
    vault = tmp_path / "vault"; data = tmp_path / "data"; hermes = tmp_path / "hermes"
    (vault / "wiki").mkdir(parents=True); data.mkdir(); hermes.mkdir()
    (vault / "engine.version").write_text("engine: okengine\nversion: v0.10.3\nhermes_pin: v2026.7.1\n")
    (data / "engine-runtime.yaml").write_text(              # STALE stamp (rolled without re-stamp)
        "engine_release: v0.9.1\nhermes_pin: v2026.7.1\nhermes_sha: abc\nengine_sha: def\n")
    (hermes / ".okengine_release").write_text("v0.10.3\n")  # the RUNNING engine, baked in the image

    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec); sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear(); m.VAULT, m.DATA, m.HERMES = vault, data, hermes
    m.check_pins()

    # stamp self-healed to the running engine (so the About panel now reads v0.10.3)
    assert "engine_release: v0.10.3" in (data / "engine-runtime.yaml").read_text()
    # the desync is surfaced (a roll skipped the re-stamp), and it's a WARN not a FAIL (it fixed it)
    warns = [f for f in m.F if f[0] == "WARN" and "auto-refreshed" in f[2]]
    assert len(warns) == 1, m.F
    # ...and no engine.version-vs-stamp FAIL, because after the heal the stamp matches the pin's series
    assert not [f for f in m.F if f[0] == "FAIL" and f[1] == "pins"], m.F


def test_stale_hermes_pin_selfheals_against_baked_marker(tmp_path, monkeypatch):
    """The HERMES half of okengine#192, found live on the v0.18.2 canary: a Hermes-bump image roll
    without a re-stamp left About claiming the OLD Hermes and NOTHING validated it (the engine check
    only covers engine_release). check_pins must compare the stamp's hermes_pin to the baked
    $HERMES/.hermes_pin, self-heal, and WARN — exactly like the engine half."""
    vault = tmp_path / "vault"; data = tmp_path / "data"; hermes = tmp_path / "hermes"
    (vault / "wiki").mkdir(parents=True); data.mkdir(); hermes.mkdir()
    (vault / "engine.version").write_text("engine: okengine\nversion: v0.10.9\nhermes_pin: v2026.7.1\n")
    (data / "engine-runtime.yaml").write_text(              # STALE hermes_pin (canary roll, no re-stamp)
        "engine_release: v0.10.9\nhermes_pin: v2026.7.1\nhermes_sha: abc\nengine_sha: def\n")
    (hermes / ".okengine_release").write_text("v0.10.9\n")
    (hermes / ".hermes_pin").write_text("v2026.7.7.2\n")    # the RUNNING Hermes, baked in the image

    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec); sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear(); m.VAULT, m.DATA, m.HERMES = vault, data, hermes
    m.check_pins()

    # stamp self-healed (About now reports the Hermes actually running)
    assert "hermes_pin: v2026.7.7.2" in (data / "engine-runtime.yaml").read_text()
    warns = [f for f in m.F if f[0] == "WARN" and "auto-refreshed" in f[2] and "Hermes" in f[2]]
    assert len(warns) == 1, m.F
    # NOTE: the pack's engine.version still pins the OLD hermes — that residual hp!=hr FAIL is the
    # separate, pre-existing pack-pin check doing its job (the pack must re-validate + bump), so we
    # only assert the STAMP was healed here.


def test_no_hermes_pin_marker_is_silent(tmp_path, monkeypatch):
    """A pre-marker image (no baked .hermes_pin) must not warn/heal — undetectable is skip, and the
    stamp is left alone."""
    vault = tmp_path / "vault"; data = tmp_path / "data"; hermes = tmp_path / "hermes"
    (vault / "wiki").mkdir(parents=True); data.mkdir(); hermes.mkdir()
    (vault / "engine.version").write_text("engine: okengine\nversion: v0.10.9\nhermes_pin: v2026.7.1\n")
    (data / "engine-runtime.yaml").write_text("engine_release: v0.10.9\nhermes_pin: v2026.7.1\n")
    (hermes / ".okengine_release").write_text("v0.10.9\n")   # no .hermes_pin baked
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec); sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear(); m.VAULT, m.DATA, m.HERMES = vault, data, hermes
    m.check_pins()
    assert "hermes_pin: v2026.7.1" in (data / "engine-runtime.yaml").read_text()
    assert not [f for f in m.F if "Hermes" in f[2] and "auto-refreshed" in f[2]], m.F


def test_stamp_matching_running_engine_is_silent(tmp_path, monkeypatch):
    """No desync -> no refresh, no WARN (a correctly re-stamped deploy is quiet)."""
    vault = tmp_path / "vault"; data = tmp_path / "data"; hermes = tmp_path / "hermes"
    (vault / "wiki").mkdir(parents=True); data.mkdir(); hermes.mkdir()
    (vault / "engine.version").write_text("engine: okengine\nversion: v0.10.3\nhermes_pin: v2026.7.1\n")
    (data / "engine-runtime.yaml").write_text("engine_release: v0.10.3\nhermes_pin: v2026.7.1\n")
    (hermes / ".okengine_release").write_text("v0.10.3\n")
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec); sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear(); m.VAULT, m.DATA, m.HERMES = vault, data, hermes
    m.check_pins()
    assert not [f for f in m.F if "auto-refreshed" in f[2]], m.F


# --- okengine#193 shift-left: catch a mis-owned cron-plus/jobs.json (the fleet-stall poison) as a
#     first-class deployment-validate invariant, and run the whole self-check DAILY not weekly. -----

def test_runtime_ownership_flags_misowned_jobs_json(tmp_path, monkeypatch):
    """A cron-plus/jobs.json whose owner != the lane uid (root:0600 from a deploy without the pack's
    HERMES_UID — the fleet-stall poison) is FAILed with the #193 diagnostic. The dir-level check alone
    missed this: a mis-owned FILE inside a correctly-owned dir went dark silently."""
    import os
    f = _run_runtime_ownership(tmp_path, monkeypatch, [], euid=os.getuid() + 1, plant_jobs_json=True)
    assert [x for x in f if x[0] == "FAIL" and "jobs.json" in x[2] and "193" in x[2]], f


def test_deployment_validate_runs_daily_not_weekly():
    """Shift-left: a weekly cadence let a contract violation (version desync, mis-owned jobs.json)
    sit stale in fleet health for up to a week. deployment-validate must run every day."""
    import json as _json
    crons = _json.loads((REPO / "config" / "engine-crons.json").read_text())
    jobs = crons["jobs"] if isinstance(crons, dict) else crons
    dv = next(j for j in jobs if j.get("name") == "deployment-validate")
    dow = dv["schedule"]["expr"].split()[4]
    assert dow == "*", f"deployment-validate must run daily (day-of-week '*'), got {dv['schedule']['expr']!r}"


# --- invariant-audit #17: the type_alias SHADOW/target branch — the validator's headline drift --

def test_type_alias_shadow_fails(tmp_path):
    """A root type_alias whose KEY is also a composed canonical type is the drift this module was
    built to catch: normalization drains silently retype those pages. Must FAIL and name the type.
    (No test covered this branch before — a refactor that mis-sourced the shadow check would have
    gone green.)"""
    schema = ("types:\n  company: {required: [type, name]}\n"
              "type_aliases: {company: vendor}\n"
              "partitioning: {namespaces: {}}\n")
    f = _run_schema_check(tmp_path, schema, schema)
    assert any(lvl == "FAIL" and "SHADOWS" in msg and "company" in msg
               for lvl, _, msg in f), f


def test_type_alias_target_not_a_type_warns(tmp_path):
    """An alias pointing at a target that is NOT a composed type is a dangling remap — WARN."""
    schema = ("types:\n  entity: {required: [type, name]}\n"
              "type_aliases: {org: no_such_type}\n"
              "partitioning: {namespaces: {}}\n")
    f = _run_schema_check(tmp_path, schema, schema)
    assert any(lvl == "WARN" and "no_such_type" in msg and "not a composed type" in msg
               for lvl, _, msg in f), f


def test_type_alias_pointing_at_real_type_is_clean(tmp_path):
    """A well-formed alias (key not a type, target IS a composed type) is the intended use — no
    shadow FAIL, no dangling-target WARN."""
    schema = ("types:\n  entity: {required: [type, name]}\n  vendor: {required: [type, name]}\n"
              "type_aliases: {company: vendor}\n"
              "partitioning: {namespaces: {}}\n")
    f = _run_schema_check(tmp_path, schema, schema)
    assert not any(lvl in ("FAIL", "WARN") and ("SHADOWS" in msg or "not a composed type" in msg)
                   for lvl, _, msg in f), f


# --- invariant-audit #8: check_extensions must not FALSE-FAIL a no-lane (sidecar/panels/schema)
#     enabled extension that legitimately stages no /opt/data/scripts/<id>/ dir. ----------------

def _run_extensions_check(tmp_path, enabled, jobs, staged_dirs):
    """Drive check_extensions: enable `enabled` ids in .okengine/extensions.yaml, lay down a
    jobs.json (`jobs`), and materialize the given staged /opt/data/scripts/<id>/ dirs."""
    import json as _json
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    (vault / ".okengine").mkdir(parents=True)
    (data / "scripts").mkdir(parents=True)
    (data / "cron-plus").mkdir(parents=True)
    (vault / ".okengine" / "extensions.yaml").write_text(
        yaml.safe_dump({"enabled": {e: {} for e in enabled}}))
    (data / "cron-plus" / "jobs.json").write_text(_json.dumps({"jobs": jobs}))
    for sd in staged_dirs:
        (data / "scripts" / sd).mkdir(parents=True, exist_ok=True)
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    m.check_extensions()
    return list(m.F)


def _ext_job(ext_id, fname="run.py"):
    """A synthesized extension cron job — script under <SCRIPTS_ROOT>/<id>/ (extension_compose)."""
    return {"id": ext_id, "name": ext_id, "enabled": True,
            "script": f"/opt/data/scripts/{ext_id}/{fname}"}


def test_panels_only_extension_no_scripts_dir_is_clean(tmp_path):
    """A schema-fragment-only / panels-only / sidecar extension stages NO *.py, so
    deploy-cron-scripts creates no dir and synthesizes no cron lane. It must NOT be FAILed —
    the false positive would ERROR the whole lane and bury real findings."""
    f = _run_extensions_check(tmp_path, enabled=["okengine.embeddings"], jobs=[], staged_dirs=[])
    assert not any(lvl == "FAIL" for lvl, _, _ in f), f


def test_extension_with_lane_but_no_staged_dir_fails(tmp_path):
    """A genuinely dead lane: the extension DID synthesize a cron job pointing at its scripts dir,
    but the dir was never staged. That is a real FAIL."""
    f = _run_extensions_check(tmp_path, enabled=["okengine.glossary"],
                              jobs=[_ext_job("okengine.glossary", "glossary_refresh.py")],
                              staged_dirs=[])
    assert any(lvl == "FAIL" and "okengine.glossary" in msg for lvl, _, msg in f), f


def test_extension_with_lane_and_staged_dir_is_clean(tmp_path):
    """Lane synthesized AND its scripts dir staged — the healthy in-gateway extension. No finding."""
    f = _run_extensions_check(tmp_path, enabled=["okengine.glossary"],
                              jobs=[_ext_job("okengine.glossary", "glossary_refresh.py")],
                              staged_dirs=["okengine.glossary"])
    assert not any(lvl == "FAIL" for lvl, _, _ in f), f


def _load(tmp_path, monkeypatch):
    """Import deployment_validate to exercise its pure helpers (env set so module import succeeds)."""
    monkeypatch.setenv("WIKI_PATH", str(tmp_path))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    return m


def test_staleness_subset_ignores_extension_additions(tmp_path, monkeypatch):
    """The composed artifact (base⊕pack⊕extensions) must NOT read as STALE just because it carries
    extension-owned types/namespaces/enum-values the base⊕pack recompose lacks — the bug that
    false-flagged every lacuna/frontier deployment. Only MISSING/DISAGREEING pack governance is stale.
    """
    m = _load(tmp_path, monkeypatch)
    f = m._artifact_missing_pack_governance
    live = {"types": {"actor": {"required": ["type"]}}, "enums": {"tlp": ["clear", "amber"]}}
    # artifact is a SUPERSET: an extension added `lacuna` + extended the tlp enum
    disk = {"types": {"actor": {"required": ["type"]}, "lacuna": {"required": ["type"]}},
            "enums": {"tlp": ["clear", "amber", "red"]}}
    assert f(live.get("types"), disk.get("types")) is False      # extra ext type -> not stale
    assert f(live.get("enums"), disk.get("enums")) is False       # extended enum -> not stale


def test_staleness_subset_catches_real_drift(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    f = m._artifact_missing_pack_governance
    live = {"actor": {"required": ["type", "aliases"]}}
    assert f(live, {"actor": {"required": ["type"]}}) is True     # artifact DISAGREES on a pack type
    assert f(live, {}) is True                                    # artifact MISSING a pack type
    assert f({"tlp": ["clear", "amber"]}, {"tlp": ["clear"]}) is True  # pack enum value dropped in artifact
    assert f({"x": 1}, {"x": 1, "y": 2}) is False                 # pure superset scalar -> not stale


def _load_dv(monkeypatch, vault, data, hermes):
    monkeypatch.setenv("WIKI_PATH", str(vault))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA, m.HERMES = vault, data, hermes
    return m


def _write_path_dirs(tmp_path):
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    hermes = tmp_path / "h"; (hermes / "scripts" / "cron").mkdir(parents=True)
    (hermes / "config").mkdir(parents=True)
    (hermes / "tools").mkdir(parents=True)
    data = tmp_path / "d"; (data / "scripts").mkdir(parents=True)
    (data / "config").mkdir(parents=True)
    for name in ("schema_lib.py", "id_lib.py", "id_index.py", "converge.py"):
        (hermes / "scripts" / "cron" / name).write_text("v1")
        (data / "scripts" / name).write_text("v1")
    (hermes / "config" / "base-schema.yaml").write_text("shape: v1\n")   # baked base-schema
    (data / "config" / "base-schema.yaml").write_text("shape: v1\n")     # staged, in sync
    (hermes / "tools" / "schema_validator.py").write_text("validator v1")  # baked validator
    (data / "config" / "schema_validator.py").write_text("validator v1")   # staged reference, in sync
    return vault, hermes, data


def test_write_path_libs_drift_fails(tmp_path, monkeypatch):
    """The write path imports schema_lib/id_lib/id_index/converge from the BAKED /opt/hermes/scripts/
    cron; a stage-only deploy leaves it stale. check_write_path_libs must FAIL on baked!=staged."""
    vault, hermes, data = _write_path_dirs(tmp_path)
    (data / "scripts" / "schema_lib.py").write_text("STAGED-NEWER")   # staged diverged from baked
    m = _load_dv(monkeypatch, vault, data, hermes)
    m.check_write_path_libs()
    assert any(l == "FAIL" and a == "write-path" and "schema_lib.py" in msg for l, a, msg in m.F), m.F


def test_write_path_base_schema_drift_fails(tmp_path, monkeypatch):  # invariant-audit M5
    """The write server also validates against the engine base-schema, loaded from the BAKED
    HERMES/config — same stale-vs-staged trap as the libs. A field-shape change staged but not
    rebuilt must FAIL, not ship green."""
    vault, hermes, data = _write_path_dirs(tmp_path)
    (data / "config" / "base-schema.yaml").write_text("shape: v2  # staged newer\n")   # diverged from baked
    m = _load_dv(monkeypatch, vault, data, hermes)
    m.check_write_path_libs()
    assert any(l == "FAIL" and a == "write-path" and "base-schema.yaml" in msg
               for l, a, msg in m.F), m.F


def test_write_path_libs_match_pass(tmp_path, monkeypatch):
    vault, hermes, data = _write_path_dirs(tmp_path)
    m = _load_dv(monkeypatch, vault, data, hermes)
    m.check_write_path_libs()
    assert not any(l == "FAIL" for l, _, _ in m.F), m.F


def test_write_path_libs_missing_dir_warns_not_silent_pass(tmp_path, monkeypatch):
    vault, hermes, data = _write_path_dirs(tmp_path)
    m = _load_dv(monkeypatch, vault, data, tmp_path / "no-such-hermes")   # baked tree absent
    m.check_write_path_libs()
    assert any(l == "WARN" and a == "write-path" for l, a, _ in m.F), m.F   # undetectable, not a pass
    assert not any(l == "FAIL" for l, _, _ in m.F)


def test_write_path_lib_present_one_side_warns_not_silent(tmp_path, monkeypatch):  # invariant-audit M22
    """A lib present baked-only or staged-only (e.g. a new _WRITE_PATH_LIBS entry that a rebuild or a
    stage didn't carry across) is REAL drift — the write path may be running a lib the fleet can't
    see. The old `if not (baked and staged): continue` silently skipped it (a per-file vacuous pass).
    It must WARN (undetectable), never nothing."""
    vault, hermes, data = _write_path_dirs(tmp_path)
    (data / "scripts" / "id_index.py").unlink()                # staged copy gone, baked present
    m = _load_dv(monkeypatch, vault, data, hermes)
    m.check_write_path_libs()
    assert any(l == "WARN" and a == "write-path" and "id_index.py" in msg and "MISSING" in msg
               for l, a, msg in m.F), m.F
    assert not any(l == "FAIL" for l, _, _ in m.F)             # one-sided is undetectable, not a spurious FAIL


def test_write_path_base_schema_present_one_side_warns(tmp_path, monkeypatch):  # invariant-audit M22
    """Same one-sided-drift hole for the baked base-schema: present on only one side is undetectable,
    not a pass."""
    vault, hermes, data = _write_path_dirs(tmp_path)
    (data / "config" / "base-schema.yaml").unlink()            # staged gone, baked present
    m = _load_dv(monkeypatch, vault, data, hermes)
    m.check_write_path_libs()
    assert any(l == "WARN" and a == "write-path" and "base-schema.yaml" in msg and "MISSING" in msg
               for l, a, msg in m.F), m.F


def test_write_path_schema_validator_drift_fails(tmp_path, monkeypatch):  # okengine#326 [15]
    """schema_validator.py is BAKED at HERMES/tools and imported by the write-guard hook AND the
    staged importer_guard/schema_drift_lint crons — but had no baked-vs-staged check. A validator
    change staged (its reference in DATA/config) without an image rebuild leaves them running the OLD
    validator; must FAIL, not ship green (same trap as the libs + base-schema)."""
    vault, hermes, data = _write_path_dirs(tmp_path)
    (data / "config" / "schema_validator.py").write_text("validator v2  # staged newer")
    m = _load_dv(monkeypatch, vault, data, hermes)
    m.check_write_path_libs()
    assert any(l == "FAIL" and a == "write-path" and "schema_validator.py" in msg
               for l, a, msg in m.F), m.F


def test_write_path_schema_validator_present_one_side_warns(tmp_path, monkeypatch):  # okengine#326 [15]
    """The staged schema_validator reference present on only one side is undetectable, not a pass."""
    vault, hermes, data = _write_path_dirs(tmp_path)
    (data / "config" / "schema_validator.py").unlink()         # staged reference gone, baked present
    m = _load_dv(monkeypatch, vault, data, hermes)
    m.check_write_path_libs()
    assert any(l == "WARN" and a == "write-path" and "schema_validator.py" in msg and "MISSING" in msg
               for l, a, msg in m.F), m.F
    assert not any(l == "FAIL" for l, _, _ in m.F)


def test_write_path_libs_pins_write_server_imports():  # invariant-audit M1/M23
    """_WRITE_PATH_LIBS is a hand-copy of the libs write_server imports from the BAKED tree; when it
    drifts, check_write_path_libs silently stops guarding a lib (id_index was ADDED to write_server's
    imports and nearly slipped past this list — the cross-surface contract that already broke once).
    Bind them: every LOCAL module write_server imports must be either a tracked write-path lib OR an
    explicitly MCP-image-only module (baked into the image, never staged to the cron tree, so it has
    no baked-vs-staged drift surface). And no dead entries the server no longer imports."""
    import ast
    ws_src = (REPO / "okengine-mcp" / "write_server.py").read_text()
    local_dirs = [REPO / "scripts" / "cron", REPO / "okengine-mcp"]
    imported = set()
    for n in ast.walk(ast.parse(ws_src)):
        # cover both `import X` and `from X import ...` (a 5th lib pulled in via from-import must not
        # slip the pin — the round-2 re-verify flagged the Import-only scan as bypassable)
        mods = []
        if isinstance(n, ast.Import):
            mods = [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            mods = [n.module]
        for mod in mods:
            if "." in mod or mod == "write_server":
                continue
            if any((d / f"{mod}.py").is_file() for d in local_dirs):
                imported.add(f"{mod}.py")
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    dv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dv)
    tracked = set(dv._WRITE_PATH_LIBS)
    # Image-only: baked beside write_server.py (okengine-mcp/) and imported from its OWN dir, NEVER
    # staged to scripts/cron — so no baked-vs-staged drift pair exists to compare. converge.py is here
    # (not scripts/cron; no cron script imports it) and so is scope.py. A change to either needs an
    # image rebuild (caught by the version stamp), but it must NOT be in _WRITE_PATH_LIBS or the drift
    # check hits the both-absent branch and silently never compares it (invariant-audit M23).
    IMAGE_ONLY = {"scope.py", "converge.py", "output_contract_enforce.py"}
    unclassified = imported - tracked - IMAGE_ONLY
    assert not unclassified, (
        f"write_server imports {sorted(unclassified)} but they are neither in _WRITE_PATH_LIBS "
        f"(baked-vs-staged drift-checked) nor the image-only allowlist — classify each (is it staged "
        f"to scripts/cron, or baked-only in okengine-mcp?) or the drift check silently skips it.")
    dead = tracked - imported
    assert not dead, f"_WRITE_PATH_LIBS lists {sorted(dead)} which write_server no longer imports"
    # every tracked lib must actually live in scripts/cron (the staged tree) — an image-only lib parked
    # here (the converge misclassification) has no staged copy and would be a permanent both-absent skip
    for lib in tracked:
        assert (REPO / "scripts" / "cron" / lib).is_file(), (
            f"_WRITE_PATH_LIBS entry {lib} is not in scripts/cron — it has no staged copy to drift "
            f"against, so it belongs in the image-only set, not the drift check")


def test_report_write_failure_delivers_diagnosis_not_crash(tmp_path, monkeypatch, capsys):
    """When the report file is foreign-owned/unwritable — the exact condition check_ownership catches —
    main() must not crash on its OWN output; it prints the remedy to stderr and still emits findings."""
    vault = tmp_path / "v"; (vault / "wiki" / "operational").mkdir(parents=True)
    data = tmp_path / "d"; data.mkdir()
    (vault / "wiki" / "operational" / "deployment-validation.md").mkdir()   # a dir -> write_text raises
    # main() lives in the thin wrapper (okengine#405); load it and point its shared checks at the fixture
    spec = importlib.util.spec_from_file_location("deployment_validate", VALIDATE_MOD)
    dv = importlib.util.module_from_spec(spec); sys.modules["deployment_validate"] = dv
    spec.loader.exec_module(dv)
    dv.C.configure(vault, data=data, hermes=tmp_path / "h")
    rc = dv.main()                                       # must NOT raise
    assert isinstance(rc, int)
    assert "fix-vault-ownership.sh" in capsys.readouterr().err


def test_deployment_validate_writes_a_clean_empty_report(tmp_path, monkeypatch, capsys):
    vault = tmp_path / "v"
    (vault / "wiki").mkdir(parents=True)
    spec = importlib.util.spec_from_file_location("deployment_validate_clean", VALIDATE_MOD)
    dv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dv)
    dv.C.configure(vault, data=tmp_path / "d", hermes=tmp_path / "h")
    monkeypatch.setattr(dv.C, "run", lambda: [])
    assert dv.main() == 0
    report = vault / "wiki" / "operational" / "deployment-validation.md"
    assert report.is_file() and "**PASS**" in report.read_text()
    assert '"wakeAgent": false' in capsys.readouterr().out


def _load_wrapper(tmp_path, name):
    vault = tmp_path / "v"
    (vault / "wiki").mkdir(parents=True)
    data = tmp_path / "d"
    data.mkdir()
    spec = importlib.util.spec_from_file_location(name, VALIDATE_MOD)
    dv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dv)
    dv.C.configure(vault, data=data, hermes=tmp_path / "h", env={})
    return dv, vault / "wiki" / "operational" / "deployment-validation.md", data


def test_main_reports_a_real_pass_finding(tmp_path, monkeypatch, capsys):
    """okengine#1220: the sort had no PASS, so the lane crashed on every run once a check
    reported one, and the page kept its last PASS for three months. The findings are real."""
    dv, report, data = _load_wrapper(tmp_path, "deployment_validate_pass")
    (data / "config.yaml").write_text("tools:\n  tool_search:\n    enabled: 'off'\n")
    real_run = dv.C.run
    monkeypatch.setattr(dv.C, "run", lambda: real_run(["tool-search"]))
    assert dv.main() == 0
    text = report.read_text()
    assert "**PASS** — 0 fail · 0 warn" in text
    assert "| PASS | tool search |" in text
    assert "PASS [tool search]" in capsys.readouterr().out


def test_main_lists_every_level_worst_first_then_by_area(tmp_path, monkeypatch):
    dv, report, _ = _load_wrapper(tmp_path, "deployment_validate_order")
    # Two areas per level, with messages in the opposite order: ties go by area, not by message.
    monkeypatch.setattr(dv.C, "run", lambda: [
        (level, area, msg) for level in reversed(dv.C.LEVELS)
        for area, msg in (("beta", "1st"), ("alpha", "2nd"))])
    assert dv.main() == 1
    rows = [line.split(" | ")[:2] for line in report.read_text().splitlines()
            if line.endswith(("| 1st |", "| 2nd |"))]
    assert rows == [[f"| {level}", area] for level in ("FAIL", "WARN", "INFO", "PASS")
                    for area in ("alpha", "beta")]


def test_an_unknown_level_is_a_fail_not_a_crash(tmp_path, monkeypatch):
    dv, report, _ = _load_wrapper(tmp_path, "deployment_validate_unknown")
    monkeypatch.setattr(dv.C, "CHECKS", {"odd": lambda: dv.C.add("NOTICE", "odd", "something")})
    monkeypatch.setattr(dv.C, "VALIDATE_CHECKS", ["odd"])
    assert [dv.C.level_rank(lv) for lv in (*dv.C.LEVELS, "NOTICE")] == [0, 1, 2, 3, 4]
    assert dv.main() == 1
    text = report.read_text()
    assert "**FAIL** — 1 fail · 0 warn" in text
    assert "| NOTICE | odd | something |" in text
    assert "| FAIL | validator | unknown finding level 'NOTICE'" in text


def test_every_literal_level_in_the_checks_is_declared():
    """The static half: a check that starts reporting a new level fails here, before a deploy."""
    spec = importlib.util.spec_from_file_location("deployment_checks_levels", MOD)
    checks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checks)
    used = set()
    for node in ast.walk(ast.parse(MOD.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "add":
            arg = node.args[0]
            parts = [arg.body, arg.orelse] if isinstance(arg, ast.IfExp) else [arg]
            used |= {part.value for part in parts if isinstance(part, ast.Constant)}
    assert {"PASS", "FAIL"} <= used, "the scan found no levels"
    assert used <= set(checks.LEVELS), used - set(checks.LEVELS)


def test_deployment_validate_backward_compat_facade(tmp_path):
    """okengine#405 cross-repo contract: okpacks-library/scripts/bundle-compose-check.sh loads THIS
    module, sets .VAULT/.DATA, and calls .check_schema()/.check_partition_dups() over .F. The #405
    extraction moved the checks to deployment_checks; the facade must keep that exact surface working
    (a refactor that drops it silently reds the engine's pack-parity gate, as it did once)."""
    host = tmp_path / "host"; data = tmp_path / "data"
    (host / "wiki").mkdir(parents=True); data.mkdir()
    (host / "schema.yaml").write_text("types: {actor: {}}\ntype_aliases: {actor: actor}\n")  # shadow
    spec = importlib.util.spec_from_file_location("bundle_deployment_validate", VALIDATE_MOD)
    dv = importlib.util.module_from_spec(spec); sys.modules["bundle_deployment_validate"] = dv
    spec.loader.exec_module(dv)
    dv.VAULT, dv.DATA = host, data                        # caller sets the module globals
    dv.F.clear(); dv.check_schema(); dv.check_partition_dups()
    assert any(r[0] == "FAIL" and r[1] == "schema" and "SHADOWS" in r[2] for r in dv.F), list(dv.F)
    dv.F.clear(); dv.check_partition_dups()               # a second call over the same .F still works
    assert not [r for r in dv.F if r[1] == "partition-dups"]


def test_check_auth_fails_private_exposed_without_password(tmp_path, monkeypatch):
    """L4: the in-gateway security gate must FAIL a private vault bound beyond loopback with no
    password. It had no failing-case test."""
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    m = _load_dv(monkeypatch, vault, tmp_path / "d", tmp_path / "h")
    monkeypatch.setenv("OKENGINE_TRUST", "private")
    monkeypatch.setenv("OKENGINE_BIND", "0.0.0.0")
    monkeypatch.delenv("OKENGINE_READER_PASSWORD", raising=False)
    monkeypatch.delenv("API_SERVER_ENABLED", raising=False); monkeypatch.delenv("API_SERVER_KEY", raising=False)
    m.check_auth()
    assert any(l == "FAIL" and a == "auth" for l, a, _ in m.F), m.F


def test_check_auth_passes_with_password(tmp_path, monkeypatch):
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    m = _load_dv(monkeypatch, vault, tmp_path / "d", tmp_path / "h")
    monkeypatch.setenv("OKENGINE_TRUST", "private")
    monkeypatch.setenv("OKENGINE_BIND", "0.0.0.0")
    monkeypatch.setenv("OKENGINE_READER_PASSWORD", "secret")
    monkeypatch.delenv("API_SERVER_ENABLED", raising=False); monkeypatch.delenv("API_SERVER_KEY", raising=False)
    m.check_auth()
    assert not any(a == "auth" for _, a, _ in m.F), m.F


def _auth_env(monkeypatch):
    monkeypatch.setenv("OKENGINE_TRUST", "public")   # isolate the api_server check from the bind rule
    monkeypatch.setenv("OKENGINE_BIND", "127.0.0.1")
    monkeypatch.delenv("API_SERVER_ENABLED", raising=False)
    monkeypatch.delenv("API_SERVER_KEY", raising=False)


def test_check_auth_fails_chat_enabled_with_unlocked_api_server_toolset(tmp_path, monkeypatch):  # invariant-audit HIGH
    """A config.yaml seeded before the v0.10.7 lockdown that later enables Agent Chat inherits the
    broad default toolset (terminal/code_execution/...). The gate must FAIL it."""
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    data = tmp_path / "d"; data.mkdir()
    (data / "config.yaml").write_text("model: {default: x}\n")   # NO platform_toolsets.api_server
    m = _load_dv(monkeypatch, vault, data, tmp_path / "h")
    _auth_env(monkeypatch); monkeypatch.setenv("API_SERVER_ENABLED", "true")
    m.check_auth()
    assert any(l == "FAIL" and a == "auth" and "api_server" in msg for l, a, msg in m.F), m.F


def test_check_auth_fails_non_allowlisted_api_server_toolset(tmp_path, monkeypatch):
    """Allowlist, not blocklist: a dangerous name AND a composite alias that expands to broad tools
    both fail (the alias would slip a dangerous-name blocklist — re-verify)."""
    for toolset in ("[okengine, terminal]", "[okengine, hermes-api-server]"):
        vault = tmp_path / f"v{hash(toolset)}"; (vault / "wiki").mkdir(parents=True)
        data = tmp_path / f"d{hash(toolset)}"; data.mkdir()
        (data / "config.yaml").write_text(
            f"platforms: {{api_server: {{enabled: true}}}}\nplatform_toolsets: {{api_server: {toolset}}}\n")
        m = _load_dv(monkeypatch, vault, data, tmp_path / "h")
        _auth_env(monkeypatch)
        m.check_auth()
        assert any(l == "FAIL" and a == "auth" for l, a, _ in m.F), (toolset, m.F)


def test_check_auth_fails_scalar_api_server_toolset(tmp_path, monkeypatch):
    """A non-list value (scalar/dict) is treated by Hermes as unset -> broad default; must FAIL."""
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    data = tmp_path / "d"; data.mkdir()
    (data / "config.yaml").write_text("platform_toolsets: {api_server: okengine}\n")   # scalar
    m = _load_dv(monkeypatch, vault, data, tmp_path / "h")
    _auth_env(monkeypatch); monkeypatch.setenv("API_SERVER_ENABLED", "true")
    m.check_auth()
    assert any(l == "FAIL" and a == "auth" and "not a list" in msg for l, a, msg in m.F), m.F


def test_check_auth_chat_enabled_by_key_alone_is_checked(tmp_path, monkeypatch):
    """Hermes enables chat on API_SERVER_KEY alone — the gate must treat that as enabled too."""
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    data = tmp_path / "d"; data.mkdir()
    (data / "config.yaml").write_text("model: {default: x}\n")   # no lockdown
    m = _load_dv(monkeypatch, vault, data, tmp_path / "h")
    _auth_env(monkeypatch); monkeypatch.setenv("API_SERVER_KEY", "sk-something")
    m.check_auth()
    assert any(l == "FAIL" and a == "auth" for l, a, _ in m.F), m.F


def test_check_auth_passes_locked_api_server_toolset(tmp_path, monkeypatch):
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    data = tmp_path / "d"; data.mkdir()
    (data / "config.yaml").write_text(
        "platform_toolsets: {api_server: [okengine, okengine-write-chat, web]}\n")   # web is allowlisted
    m = _load_dv(monkeypatch, vault, data, tmp_path / "h")
    _auth_env(monkeypatch); monkeypatch.setenv("API_SERVER_ENABLED", "true")
    monkeypatch.delenv("API_SERVER_KEY", raising=False)
    m.check_auth()
    assert not any(a == "auth" for _, a, _ in m.F), m.F


def test_check_crons_fails_dup_id_dup_name_missing_script(tmp_path, monkeypatch):
    """L5: check_crons's FAIL branches (dup id/name, dangling script) were untested."""
    import json as _json
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    data = tmp_path / "d"; (data / "cron-plus").mkdir(parents=True); (data / "scripts").mkdir()
    (data / "scripts" / "present.py").write_text("# ok")
    (data / "cron-plus" / "jobs.json").write_text(_json.dumps({"jobs": [
        {"id": "x", "name": "a", "script": "present.py"},
        {"id": "x", "name": "b", "script": "gone.py"},      # dup id + dangling script
        {"id": "y", "name": "a", "script": "present.py"},   # dup name
    ]}))
    m = _load_dv(monkeypatch, vault, data, tmp_path / "h")
    m.check_crons()
    msgs = " | ".join(msg for _, _, msg in m.F)
    assert "duplicate job id x" in msgs, m.F
    assert "duplicate job name a" in msgs, m.F
    assert "missing script gone.py" in msgs, m.F


def test_check_crons_missing_jobs_json_fails(tmp_path, monkeypatch):
    vault = tmp_path / "v"; (vault / "wiki").mkdir(parents=True)
    data = tmp_path / "d"; data.mkdir()
    m = _load_dv(monkeypatch, vault, data, tmp_path / "h")
    m.check_crons()
    assert any(l == "FAIL" and "jobs.json missing" in msg for l, _, msg in m.F), m.F


def test_staged_but_not_folded_warns_even_for_a_core_extension(tmp_path):  # invariant-audit M-B4.2 + re-verify
    """A staged extension lane not folded into jobs.json is WARNed — and, critically, driven off the
    STAGED dirs, NOT the extensions.yaml `enabled` map. A CORE default-on extension (okengine.
    contradictions/timeline) is active + staged yet absent from `enabled`; the old enabled-map loop
    missed exactly that worst case. Here `enabled` is EMPTY, yet the staged, unfolded lane still WARNs."""
    import importlib.util as _il
    import json as _json
    import sys as _sys
    import yaml as _yaml
    vault = tmp_path / "vault"; data = tmp_path / "data"
    (vault / ".okengine").mkdir(parents=True); (data / "cron-plus").mkdir(parents=True)
    (vault / ".okengine" / "extensions.yaml").write_text(_yaml.safe_dump({"enabled": {}}))   # NOT in the map
    (data / "cron-plus" / "jobs.json").write_text(_json.dumps({"jobs": []}))                 # nothing folded
    extd = data / "scripts" / "okengine.contradictions"; extd.mkdir(parents=True)
    (extd / "contradictions_scan.py").write_text("# a core lane script\n")                   # staged lane present
    spec = _il.spec_from_file_location("deployment_checks", MOD)
    m = _il.module_from_spec(spec); _sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m); m.F.clear(); m.VAULT, m.DATA = vault, data
    m.check_extensions()
    assert any(lvl == "WARN" and "okengine.contradictions" in msg and "NO lane" in msg
               for lvl, _, msg in m.F), list(m.F)
    assert not any(lvl == "FAIL" for lvl, _, _ in m.F), "staged-but-not-folded is a WARN, not a FAIL"


import json as _json197  # noqa: E402  (this file predates the json need; local alias avoids clashes)

# --- okengine#197: cron store ownership + stall sentinel -------------------------------------

def _run_cron_check(tmp_path, monkeypatch, *, owner_uid=None, sentinel=None, env=None,
                    pidfile=False):
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    (vault / "wiki").mkdir(parents=True)
    cp = data / "cron-plus"
    cp.mkdir(parents=True)
    (cp / "jobs.json").write_text(_json197.dumps({"jobs": [{"id": "a1", "name": "j1"}]}))
    if sentinel is not None:
        (cp / ".scheduler-stalled").write_text(_json197.dumps(sentinel))
    if pidfile:
        (cp / "pids").mkdir()
        (cp / "pids" / "j1.pid").write_text("1\n")
    monkeypatch.setenv("WIKI_PATH", str(vault))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    # The gateway environment the check judges (okengine#1044 [9]); none by default, so a
    # HERMES_UID in the runner's own environment cannot change these tests' verdicts.
    m.ENV = {} if env is None else env
    if owner_uid is not None:                 # simulate a foreign-owned store without needing root
        real_stat = type(cp / "jobs.json").stat

        class _St:
            def __init__(self, st): self._st, self.st_uid = st, owner_uid
            def __getattr__(self, k): return getattr(self._st, k)
        monkeypatch.setattr(type(cp / "jobs.json"), "stat",
                            lambda self, **kw: _St(real_stat(self, **kw)))
    m.check_crons()
    return list(m.F)


def test_cron_store_foreign_owner_fails(tmp_path, monkeypatch):
    """okengine#197: jobs.json owned by root (a docker-exec write) silently kills every lane —
    the validator must go RED, not rely on an operator noticing frozen last_run_at.

    The uid must be FOREIGN to whoever is running, which uid 0 is not when the runner IS root.
    The suites run as ci-runner so 0 is foreign there, but the mutation campaign's test_command
    runs as root, where hardcoding 0 asserts "root-owned is foreign to root" and fails every time
    (#535/#558: guaranteed-red target). Pick a uid that is foreign to the ACTUAL euid so the
    contract is exercised in both environments rather than passing in one and lying in the other.
    """
    foreign = 0 if os.geteuid() != 0 else 65534  # 65534 = nobody
    f = _run_cron_check(tmp_path, monkeypatch, owner_uid=foreign)
    assert any(l == "FAIL" and f"owned by uid {foreign}" in msg for l, c, msg in f), f


def test_cron_store_own_uid_passes(tmp_path, monkeypatch):
    f = _run_cron_check(tmp_path, monkeypatch)
    assert not any(l == "FAIL" and "owned by uid" in msg for l, c, msg in f), f


def test_scheduler_stalled_sentinel_fails(tmp_path, monkeypatch):
    """The cron-plus .scheduler-stalled sentinel (dropped when the store is unreadable) must be
    a FAIL with the recorded cause — silence never reads as healthy."""
    f = _run_cron_check(tmp_path, monkeypatch,
                        sentinel={"error": "Permission denied: jobs.json", "at": "2026-07-08T01:00:00Z"})
    assert any(l == "FAIL" and "STALLED" in msg and "Permission denied" in msg for l, c, msg in f), f


def _run_provenance_check(monkeypatch, tmp_path, *, gateway=None, name=None):
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    if gateway is None:
        monkeypatch.delenv("OKENGINE_PACK", raising=False)
    else:
        monkeypatch.setenv("OKENGINE_PACK", gateway)
    if name is not None:
        (tmp_path / "pack.yaml").write_text(f"name: {name}\n", encoding="utf-8")
    m.configure(tmp_path)
    m.check_provenance_env()
    return list(m.F)


def test_provenance_without_a_pack_yaml_name_warns(monkeypatch, tmp_path):
    """invariant-audit M14/#750 + okengine#1032 [20]: with no pack.yaml `name` the write path has no
    deployment pack to stamp as provenance, so the validator must WARN."""
    f = _run_provenance_check(monkeypatch, tmp_path)
    assert any(l == "WARN" and c == "provenance" and "declares no `name`" in msg
               for l, c, msg in f), f


def test_provenance_gateway_env_alone_does_not_satisfy_the_check(monkeypatch, tmp_path):
    """okengine#1032 [20]: the gateway's OKENGINE_PACK never reaches a served write server, so it
    must not read as proof that provenance is stamped (the old check passed on it)."""
    f = _run_provenance_check(monkeypatch, tmp_path, gateway="okpack-example")
    assert any(l == "WARN" and c == "provenance" and "declares no `name`" in msg
               for l, c, msg in f), f


def test_provenance_pack_yaml_name_is_clean_without_gateway_env(monkeypatch, tmp_path):
    """okengine#1032 [20]: a compose that predates the gateway OKENGINE_PACK no longer earns a WARN
    (and an unnecessary recreate) when pack.yaml names the pack the write path stamps."""
    f = _run_provenance_check(monkeypatch, tmp_path, name="okpack-example")
    assert not any(c == "provenance" for l, c, msg in f), f


def test_provenance_matching_gateway_env_is_clean(monkeypatch, tmp_path):
    f = _run_provenance_check(monkeypatch, tmp_path, gateway="okpack-example", name="okpack-example")
    assert not any(c == "provenance" for l, c, msg in f), f


@pytest.mark.parametrize("stale", ["okpack-old", "okpack-aaa"])   # sorts after and before the name
def test_provenance_stale_gateway_env_that_disagrees_with_pack_yaml_warns(monkeypatch, tmp_path, stale):
    f = _run_provenance_check(monkeypatch, tmp_path, gateway=stale, name="okpack-example")
    assert any(l == "WARN" and c == "provenance" and stale in msg and "'okpack-example'" in msg
               for l, c, msg in f), f


def test_provenance_without_pack_principal_module_is_undetectable_not_clean(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    (tmp_path / "pack.yaml").write_text("name: okpack-example\n", encoding="utf-8")
    m.configure(tmp_path)

    def _missing():
        raise ImportError("no okengine.pack_principal")
    monkeypatch.setattr(m, "_pack_principal", _missing)
    m.check_provenance_env()
    assert any(l == "WARN" and c == "provenance" and "undetectable" in msg for l, c, msg in m.F), m.F


# --- invariant-audit v0.11.5 batch-5 (cron scripts) --------------------------------------------

def _load_dv5(tmp_path, vault):
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT = vault
    return m


def test_check_ownership_flags_stray_directory(tmp_path, monkeypatch):  # invariant-audit #8
    """A root-owned DIRECTORY (from a bare root docker exec) is unwritable by the lane uid — the
    atomic-write pattern can't create pages in it — but the old file-only check skipped dirs and went
    green. check_ownership must flag stray dirs too."""
    vault = tmp_path / "vault"
    (vault / "wiki" / "notes" / "sub").mkdir(parents=True)          # a nested dir
    (vault / "wiki" / "notes" / "page.md").write_text("p")         # a file
    m = _load_dv5(tmp_path, vault)
    monkeypatch.setattr(m.os, "geteuid", lambda: m.os.getuid() + 99999)  # every path reads as foreign
    m.check_ownership()
    f = list(m.F)
    assert any(l == "FAIL" and c == "ownership" and "dir" in msg for l, c, msg in f), f


def test_check_rules_flags_duplicate_rule_ids(tmp_path):  # invariant-audit #21 (was untested)
    vault = tmp_path / "vault"
    (vault / "config").mkdir(parents=True)
    (vault / "config" / "rules.yaml").write_text(
        "rules:\n  - {id: r1}\n  - {id: r1}\n  - {id: r2}\n")
    m = _load_dv5(tmp_path, vault)
    m.check_rules()
    assert any(l == "FAIL" and c == "rules" and "r1" in msg for l, c, msg in m.F), list(m.F)


def test_check_subdomains_warns_on_typeless_subdomain(tmp_path):  # invariant-audit #21 (was untested)
    vault = tmp_path / "vault"
    sub = vault / "wiki" / "research"
    sub.mkdir(parents=True)
    (sub / "schema.yaml").write_text("types: {}\n")
    m = _load_dv5(tmp_path, vault)
    m.check_subdomains()
    assert any(l == "WARN" and c == "sub-domains" and "no types" in msg for l, c, msg in m.F), list(m.F)


def test_tz_remediation_mentions_nulling_next_run_at(tmp_path, monkeypatch):  # invariant-audit #53
    """The TZ remediation must tell the operator to null the stale next_run_at — jobs.json persists it
    across the recreate under the OLD tz, and cron-plus only self-heals a NULL next_run_at."""
    f = _run_tz_check(tmp_path, monkeypatch, [_daily("daily-brief")], tz=None)
    assert any(lvl == "WARN" and "next_run_at" in msg for lvl, _, msg in f), f
    f2 = _run_tz_check(tmp_path, monkeypatch, [_daily("daily-brief")], tz="America/New_York",
                       plugin_tz_aware=False)
    assert any(lvl == "FAIL" and "next_run_at" in msg for lvl, _, msg in f2), f2


def test_schema_staleness_compares_base_pack_only_not_recorded_fragments():  # invariant-audit #62
    """The staleness check must recompose base⊕pack (fragments=[]), NOT fragments=None — the latter
    auto-loads the artifact's OWN recorded _fragments, making the comparison circular. Source guard."""
    src = MOD.read_text()
    body = src[src.index("def check_schema"):src.index("def check_subdomains")]
    assert "fragments=[]" in body, "staleness compare must use a base⊕pack recompose (fragments=[])"


def test_check_ownership_scans_okengine_composed_schema(tmp_path, monkeypatch):  # okengine#326 [14]
    """A mis-owned .okengine/composed-schema.yaml silently degrades the write path (write_server
    PREFERS it over base+pack), so check_ownership must scan .okengine — while skipping the transient
    snapshots/ + backups/ transaction artifacts to avoid false FAILs."""
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / ".okengine").mkdir()
    (vault / ".okengine" / "composed-schema.yaml").write_text("types: {}\n")
    (vault / ".okengine" / "snapshots" / "s1").mkdir(parents=True)
    (vault / ".okengine" / "snapshots" / "s1" / "old.yaml").write_text("x\n")
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT = vault
    # Force every scanned path to read as foreign-owned so the scan's COVERAGE is what's asserted
    # (a real uid mismatch needs root/chown, unavailable in CI).
    monkeypatch.setattr(m.os, "geteuid", lambda: 999999)
    m.check_ownership()
    blob = " ".join(str(x) for x in m.F)
    assert "composed-schema.yaml" in blob, "check_ownership must now scan .okengine"
    assert "snapshots" not in blob, "transient .okengine/snapshots must be skipped"


# --- one endpoint, one slot count -------------------------------------------

def _crons_with_config(tmp_path, monkeypatch, jobs, model_cfg):
    """_run_crons_check, plus a config.yaml so default-model lanes resolve an identity."""
    import json as _json
    import yaml as _yaml
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    (vault / "wiki").mkdir(parents=True, exist_ok=True)
    (data / "cron-plus").mkdir(parents=True, exist_ok=True)
    (data / "scripts").mkdir(exist_ok=True)
    (data / "config.yaml").write_text(_yaml.safe_dump({"model": model_cfg}), encoding="utf-8")
    (data / "cron-plus" / "jobs.json").write_text(_json.dumps({"jobs": jobs}))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    m.check_crons()
    return list(m.F)


_CFG = {"provider": "custom", "base_url": "http://gpu:11436/v1", "default": "qwen3-coder:30b"}


def test_disagreeing_model_concurrency_on_one_endpoint_fails(tmp_path, monkeypatch):
    """A limit=1 lane does not throttle itself -- it probes lock index 0 ALONE and never looks
    at index 1 even while that sits free. So it starves against spare capacity on the very
    endpoint its neighbours are using at limit=2. Live: 8 lanes at 1 vs 9 at 2 on one endpoint,
    and a limit=1 lane burned its whole slot-wait budget queuing on index 0."""
    jobs = [
        {"id": "a", "name": "entity-backfill", "enabled": True, "model_concurrency": 2},
        {"id": "b", "name": "source-quality-backfill", "enabled": True},   # defaults to 1
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _CFG)
    bad = [x for x in f if x[0] == "FAIL" and "model_concurrency disagrees" in x[2]]
    assert bad, f
    assert "source-quality-backfill" in bad[0][2]      # names who starves
    assert "qwen3-coder:30b" in bad[0][2]              # names the endpoint


def test_agreeing_model_concurrency_is_clean(tmp_path, monkeypatch):
    jobs = [
        {"id": "a", "name": "entity-backfill", "enabled": True, "model_concurrency": 2},
        {"id": "b", "name": "raw-backfill", "enabled": True, "model_concurrency": 2},
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _CFG)
    assert not [x for x in f if "model_concurrency disagrees" in x[2]], f


def test_different_endpoints_may_hold_different_slot_counts(tmp_path, monkeypatch):
    """The rule is per-ENDPOINT. Two genuinely different endpoints disagreeing is correct --
    flagging that would make the check cry wolf on every mixed-provider deployment."""
    jobs = [
        {"id": "a", "name": "local-lane", "enabled": True, "model_concurrency": 2},
        {"id": "b", "name": "paid-lane", "enabled": True,
         "provider": "deepseek", "model": "deepseek-flash", "model_concurrency": 1},
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _CFG)
    assert not [x for x in f if "model_concurrency disagrees" in x[2]], f


def test_disabled_and_no_agent_lanes_are_excluded(tmp_path, monkeypatch):
    """A disabled lane never runs, and a no_agent lane takes no slot at all -- neither can
    starve, so neither may manufacture a failure."""
    jobs = [
        {"id": "a", "name": "entity-backfill", "enabled": True, "model_concurrency": 2},
        {"id": "b", "name": "off-lane", "enabled": False},                  # disabled
        {"id": "c", "name": "script-lane", "enabled": True, "no_agent": True},  # no slot
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _CFG)
    assert not [x for x in f if "model_concurrency disagrees" in x[2]], f


def test_unparseable_model_concurrency_is_treated_as_one(tmp_path, monkeypatch):
    """Garbage must resolve the way the runner resolves it (max(1, int(...)) -> 1), so the
    check agrees with the behaviour it is validating rather than skipping the lane."""
    jobs = [
        {"id": "a", "name": "entity-backfill", "enabled": True, "model_concurrency": 2},
        {"id": "b", "name": "junk-lane", "enabled": True, "model_concurrency": "two"},
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _CFG)
    bad = [x for x in f if "model_concurrency disagrees" in x[2]]
    assert bad, f
    assert "junk-lane" in bad[0][2]


def test_missing_config_yaml_does_not_crash_the_check(tmp_path, monkeypatch):
    """No config.yaml means identities fall back to 'default' -- the check must still run
    rather than take check_crons down with it."""
    import json as _json
    vault = tmp_path / "vault"; data = tmp_path / "data"
    (vault / "wiki").mkdir(parents=True, exist_ok=True)
    (data / "cron-plus").mkdir(parents=True, exist_ok=True)
    (data / "scripts").mkdir(exist_ok=True)
    (data / "cron-plus" / "jobs.json").write_text(_json.dumps({"jobs": [
        {"id": "a", "name": "x", "enabled": True, "model_concurrency": 2},
        {"id": "b", "name": "y", "enabled": True},
    ]}))
    spec = importlib.util.spec_from_file_location("deployment_checks", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks"] = m
    spec.loader.exec_module(m)
    m.F.clear(); m.VAULT, m.DATA = vault, data
    m.check_crons()                                   # must not raise
    assert [x for x in m.F if "model_concurrency disagrees" in x[2]]


def test_live_validation_rejects_legacy_deepseek_job_default_and_fallback(tmp_path, monkeypatch):
    jobs = [{"id": "a", "name": "brief", "enabled": True,
             "provider": "deepseek", "model": "deepseek-v4-pro"}]
    _crons_with_config(
        tmp_path, monkeypatch, jobs,
        {"provider": "deepseek", "default": "deepseek-v4-flash"},
    )
    data = tmp_path / "data"
    (data / "config.yaml").write_text(yaml.safe_dump({
        "model": {"provider": "deepseek", "default": "deepseek-chat"},
        "fallback_providers": [
            {"provider": "deepseek", "model": "deepseek-reasoner"},
            {"provider": "deepseek", "model": "deepseek-flash"},
        ],
    }), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("deployment_checks_legacy_models", MOD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.F.clear()
    module.VAULT, module.DATA = tmp_path / "vault", data
    module.check_crons()
    findings = list(module.F)

    policy = [detail for severity, area, detail in findings
              if severity == "FAIL" and area == "DeepSeek model policy"]
    assert len(policy) == 3, findings
    assert any("brief" in detail and "deepseek-v4-pro" in detail for detail in policy)
    assert any("default" in detail and "deepseek-chat" in detail for detail in policy)
    assert any("fallback_providers[0]" in detail and "deepseek-reasoner" in detail
               for detail in policy)


@pytest.mark.parametrize("source", ["process", "dotenv", "runtime-dotenv", "script-job"])
@pytest.mark.parametrize("model, rejected", [("deepseek-v4-pro", True),
                                           ("deepseek-flash", False)])
def test_live_model_policy_covers_environment_and_no_agent(tmp_path, monkeypatch, source,
                                                         model, rejected):
    jobs = []
    if source == "process":
        monkeypatch.setenv("OKENGINE_LLM_MODEL", model)
    elif source in ("dotenv", "runtime-dotenv"):
        vault = tmp_path / ("data" if source == "runtime-dotenv" else "vault")
        vault.mkdir()
        (vault / ".env").write_text(f'OKENGINE_LLM_MODEL="{model}"\n')
    else:
        jobs = [{"id": "script", "name": "classifier", "enabled": True,
                 "no_agent": True, "env": {"OKENGINE_LLM_MODEL": model}}]
    findings = _crons_with_config(tmp_path, monkeypatch, jobs, _CFG)
    policy = [row for row in findings if row[1] == "DeepSeek model policy"]
    assert bool(policy) is rejected, findings
    if rejected:
        assert all(row[0] == "FAIL" and model in row[2] for row in policy)


def test_live_model_policy_rejects_malformed_dotenv(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".env").write_text('OKENGINE_LLM_MODEL="unterminated')
    findings = _crons_with_config(tmp_path, monkeypatch, [], _CFG)
    assert any(level == "FAIL" and area == "DeepSeek model policy"
               for level, area, _detail in findings)


def test_live_model_policy_ignores_disabled_script_job(tmp_path, monkeypatch):
    jobs = [{"id": "disabled", "name": "disabled", "enabled": False,
             "no_agent": True, "env": {"OKENGINE_LLM_MODEL": "deepseek-v4-pro"}}]
    findings = _crons_with_config(tmp_path, monkeypatch, jobs, _CFG)
    assert not [row for row in findings if row[1] == "DeepSeek model policy"]


def test_live_validation_accepts_v41_deepseek_models(tmp_path, monkeypatch):
    jobs = [{"id": "a", "name": "brief", "enabled": True,
             "provider": "deepseek", "model": "deepseek-flash"}]
    findings = _crons_with_config(
        tmp_path, monkeypatch, jobs,
        {"provider": "deepseek", "default": "deepseek-flash"},
    )

    assert not [finding for finding in findings if finding[1] == "DeepSeek model policy"], findings


# --- model routing: a lane must not claim one model and be served by another ---

_RCFG = {"provider": "custom", "base_url": "http://gpu:11436/v1", "default": "local-model:30b"}


def test_a_provider_override_without_an_endpoint_override_fails(tmp_path, monkeypatch):
    """Declaring a different provider while inheriting the default base_url addresses that
    provider's request to the DEFAULT provider's host. Live: 30 lanes whose profile named a
    provider but no base_url inherited the local one."""
    jobs = [
        {"id": "a", "name": "remote-lane", "enabled": True, "provider": "hosted",
         "model": "hosted-model"},                       # provider set, base_url inherited
        {"id": "b", "name": "local-lane", "enabled": True},
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _RCFG)
    bad = [x for x in f if x[0] == "FAIL" and "inherit the default `base_url`" in x[2]]
    assert bad, f
    assert "remote-lane" in bad[0][2]


def test_a_provider_override_WITH_an_endpoint_override_is_clean(tmp_path, monkeypatch):
    jobs = [
        {"id": "a", "name": "remote-lane", "enabled": True, "provider": "hosted",
         "base_url": "https://api.hosted.example/v1", "model": "hosted-model"},
        {"id": "b", "name": "local-lane", "enabled": True},
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _RCFG)
    assert not [x for x in f if "inherit the default `base_url`" in x[2]], f


def test_one_model_claimed_by_two_providers_fails(tmp_path, monkeypatch):
    """The deployment is its own authority on who owns a model name. A lane naming a model
    without a provider inherits the local one and is served the local weights, while its receipt
    still records the model it asked for -- invisible at runtime. Live: a lane ran on local
    weights for five runs while its config and cost attribution named a paid hosted model."""
    jobs = [
        {"id": "a", "name": "proper-lane", "enabled": True, "provider": "hosted",
         "base_url": "https://api.hosted.example/v1", "model": "hosted-model"},
        {"id": "b", "name": "stray-lane", "enabled": True, "model": "hosted-model"},  # no provider
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _RCFG)
    bad = [x for x in f if x[0] == "FAIL" and "is claimed by 2 providers" in x[2]]
    assert bad, f
    assert "stray-lane" in bad[0][2] and "hosted-model" in bad[0][2]


def test_a_model_used_by_one_provider_is_clean(tmp_path, monkeypatch):
    jobs = [
        {"id": "a", "name": "l1", "enabled": True, "provider": "hosted",
         "base_url": "https://api.hosted.example/v1", "model": "hosted-model"},
        {"id": "b", "name": "l2", "enabled": True, "provider": "hosted",
         "base_url": "https://api.hosted.example/v1", "model": "hosted-model"},
        {"id": "c", "name": "l3", "enabled": True},          # the local default model
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _RCFG)
    assert not [x for x in f if "claimed by" in x[2]], f


def test_routing_check_names_no_vendors(tmp_path, monkeypatch):
    """The engine ships no domain knowledge, so this check may not carry a list of known
    providers. Both rules must key off the deployment's OWN declarations, which also keeps them
    correct for providers that did not exist when they were written."""
    src = (REPO / "scripts" / "cron" / "deployment_checks.py").read_text(encoding="utf-8")
    start = src.index("def _check_model_routing(")
    body = src[start:src.index("\ndef ", start + 10)]
    for vendor in ("deepseek", "openai", "anthropic", "gemini", "mistral", "cohere", "ollama"):
        assert vendor not in body.lower(), f"vendor name {vendor!r} leaked into the engine check"


def test_disabled_and_no_agent_lanes_are_excluded_from_routing(tmp_path, monkeypatch):
    jobs = [
        {"id": "a", "name": "off", "enabled": False, "provider": "hosted", "model": "hosted-model"},
        {"id": "b", "name": "script", "enabled": True, "no_agent": True,
         "provider": "hosted", "model": "hosted-model"},
        {"id": "c", "name": "local-lane", "enabled": True},
    ]
    f = _crons_with_config(tmp_path, monkeypatch, jobs, _RCFG)
    assert not [x for x in f if "inherit the default `base_url`" in x[2] or "claimed by" in x[2]], f


# --- okengine#1044 [9]: the store must be owned by the SCHEDULER's uid, not the verifier's -------
# post_deploy_verify step [9] runs this check on the HOST, where the euid is the deployer's (or 0
# under sudo), not the gateway's HERMES_UID. A second operator was told to `chown` the store to
# their own uid, which is the okengine#193 fleet stall; a store owned by the deployer instead of
# the scheduler passed.

def _foreign_uid() -> int:
    return 4242 if os.geteuid() != 4242 else 4343


def test_a_store_owned_by_the_gateway_uid_passes_a_host_side_run(tmp_path, monkeypatch):
    scheduler = _foreign_uid()
    f = _run_cron_check(tmp_path, monkeypatch, owner_uid=scheduler,
                        env={"HERMES_UID": str(scheduler)})
    assert not any(l == "FAIL" and "owned by uid" in msg for l, c, msg in f), f


def test_a_store_owned_by_the_verifier_not_the_gateway_fails_with_the_gateway_uid(
        tmp_path, monkeypatch):
    scheduler = _foreign_uid()
    f = _run_cron_check(tmp_path, monkeypatch, env={"HERMES_UID": str(scheduler)})
    fails = [msg for l, c, msg in f if l == "FAIL" and "owned by uid" in msg]
    assert fails and f"scheduler runs as uid {scheduler}" in fails[0], f
    assert f"chown {scheduler} " in fails[0], "the remedy must name the scheduler's uid"


@pytest.mark.parametrize("value", ["", "abc", "0", "-5"])
def test_an_unusable_gateway_uid_falls_back_to_the_running_uid(tmp_path, monkeypatch, value):
    """In the gateway the validator runs as the service uid; an absent, malformed or root value
    must not turn a correct store into a FAIL."""
    f = _run_cron_check(tmp_path, monkeypatch, env={"HERMES_UID": value})
    assert not any(l == "FAIL" and "owned by uid" in msg for l, c, msg in f), f


def test_pidfiles_are_judged_against_the_gateway_uid(tmp_path, monkeypatch):
    scheduler = _foreign_uid()
    pids = tmp_path / "data" / "cron-plus" / "pids"
    f = _run_cron_check(tmp_path, monkeypatch, owner_uid=scheduler,
                        env={"HERMES_UID": str(scheduler)}, pidfile=True)
    assert pids.is_dir()
    assert not any(c == "crons" and "pidfile" in msg for l, c, msg in f), f


def test_host_env_carries_the_gateway_uid_as_compose_interpolates_it(tmp_path):
    """The gateway's `environment:` sets HERMES_UID=${HERMES_UID:-10000}: the invoking
    environment first, then the pack .env. The 10000 default is not carried (see host_env)."""
    m = _load_checks()
    (tmp_path / ".env").write_text("HERMES_UID=1003\n", encoding="utf-8")
    assert m.host_env(tmp_path, {})["HERMES_UID"] == "1003"
    assert m.host_env(tmp_path, {"HERMES_UID": "4242"})["HERMES_UID"] == "4242"
    (tmp_path / ".env").write_text("", encoding="utf-8")
    assert "HERMES_UID" not in m.host_env(tmp_path, {}), \
        "an unpinned uid is not asserted: the check falls back to the running uid"


def _load_checks():
    spec = importlib.util.spec_from_file_location("deployment_checks_1044", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# --- okengine#1044 [29]: a visible Hermes tree without the engine's build markers is not silent --

def _run_pins_with_hermes(tmp_path, monkeypatch, hermes, markers):
    if hermes is not None and markers:
        (hermes / ".okengine_release").write_text("v0.9.0\n", encoding="utf-8")
        (hermes / ".hermes_pin").write_text("v2026.7.1\n", encoding="utf-8")
    vault, data = tmp_path / "vault", tmp_path / "data"
    (vault / "wiki").mkdir(parents=True)
    data.mkdir()
    (vault / "engine.version").write_text(yaml.safe_dump({"version": "v0.9.0"}))
    (data / "engine-runtime.yaml").write_text(_stamp())
    monkeypatch.setenv("WIKI_PATH", str(vault))
    m = _load_checks()
    m.F.clear()
    m.VAULT, m.DATA = vault, data
    m.HERMES = hermes if hermes is not None else tmp_path / "no-image-on-host"
    m.check_pins()
    return [(level, msg) for level, area, msg in m.F if area == "pins"]


def test_a_hermes_tree_without_engine_markers_warns(tmp_path, monkeypatch):
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    found = _run_pins_with_hermes(tmp_path, monkeypatch, hermes, markers=False)
    assert any(level == "WARN" and "not built by build-engine-image.sh" in msg
               for level, msg in found), found


def test_an_engine_built_hermes_tree_does_not_warn_about_markers(tmp_path, monkeypatch):
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    found = _run_pins_with_hermes(tmp_path, monkeypatch, hermes, markers=True)
    assert not any("not built by build-engine-image.sh" in msg for _level, msg in found), found


def test_a_host_side_run_with_no_image_to_see_stays_quiet(tmp_path, monkeypatch):
    found = _run_pins_with_hermes(tmp_path, monkeypatch, None, markers=False)
    assert not any("not built by build-engine-image.sh" in msg for _level, msg in found), found


def test_uid_one_is_a_usable_gateway_uid(tmp_path, monkeypatch):
    """Only 0 (root) is rejected; every positive uid, 1 included, names the scheduler."""
    m = _load_checks()
    m.ENV = {"HERMES_UID": "1"}
    assert m.scheduler_uid() == 1
