"""Pinned cron-plus runner against real Hermes v1.0.7 jobs.

The no-agent and scheduler-tick contracts hold on pristine v1.0.7 with the current pin. The agent
job contract needs the carried patches 26 (``run_job(run_in_process=True)``) and 23 (MCP registry
loss), plus a cron-plus pin that calls ``run_in_process``; on v1.0.7 without them every agent job
goes to the gateway by id and fails ``not_found`` (cron-plus-and-overlay triage, C1).
"""

from __future__ import annotations

import json
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import inspect
import re

import cron.jobs as cron_jobs
import pytest


ENGINE = Path(__file__).resolve().parents[3]
_PIN = re.search(r"^  cron-plus:\n(?:    .*\n)*?    pinned_sha: ([0-9a-f]{40})",
                 (ENGINE / "engine-manifest.yaml").read_text(encoding="utf-8"), re.MULTILINE)
assert _PIN is not None, "engine-manifest.yaml dependencies.cron-plus.pinned_sha is missing"
CRON_PLUS_SHA = _PIN.group(1)


def _agent_route_ready() -> tuple[bool, str]:
    """Patch 26 in the target, patch 23's registry-loss module, and a cron-plus that opts in."""
    import cron.scheduler as scheduler
    import importlib.util

    missing = []
    if "run_in_process" not in inspect.signature(scheduler.run_job).parameters:
        missing.append("patch 26 (cronA group): cron.scheduler.run_job(run_in_process=True)")
    if importlib.util.find_spec("tools.mcp_registry_loss_telemetry") is None:
        missing.append("patch 23 (mcp group): tools.mcp_registry_loss_telemetry")
    plugin = os.environ.get("OKENGINE_CRON_PLUS_SOURCE", "")
    runner = Path(plugin) / "runner.py"
    if not runner.is_file() or "run_in_process=True" not in runner.read_text(encoding="utf-8"):
        missing.append("a cron-plus pin whose runner calls run_job(run_in_process=True) (cron-plus 6185779+)")
    return not missing, "; ".join(missing)


_AGENT_READY, _AGENT_MISSING = _agent_route_ready()


@pytest.fixture
def _isolated_plugin_imports():
    """Do not leak the pinned plugin's flat module names into later target tests."""
    before = set(sys.modules)
    yield
    plugin = Path(os.environ["OKENGINE_CRON_PLUS_SOURCE"]).resolve()
    for name, module in tuple(sys.modules.items()):
        path = getattr(module, "__file__", None)
        if name not in before and path and Path(path).resolve().is_relative_to(plugin):
            sys.modules.pop(name, None)


def _require_cron_plus_imports(target: Path, plugin: Path) -> None:
    """cron-plus imports PyYAML at module load. v1.0.7 core does not declare it (it ships only
    transitively through --all-extras), so a lean runtime fails every job before it runs
    (cron-plus-and-overlay triage, C3). Fail with that cause, not with a missing run record."""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        item for item in (str(target), str(plugin), os.environ.get("PYTHONPATH")) if item))
    probe = subprocess.run([sys.executable, "-c", "import yaml"], cwd=target, env=env,
                           capture_output=True, text=True, check=False)
    assert probe.returncode == 0, (
        "cron-plus needs PyYAML, which this Hermes v1.0.7 runtime does not provide "
        "(C3: declare it in cron-plus or the engine image): " + probe.stderr.strip()[-200:])


def _run(plugin: Path, target: Path, home: Path, vault: Path, job_id: str):
    env = dict(os.environ)
    env.update({
        "HERMES_HOME": str(home), "WIKI_PATH": str(vault),
        "CRON_PLUS_DISABLED": "1", "PYTHONPATH": os.pathsep.join(
            item for item in (str(target), str(plugin), os.environ.get("PYTHONPATH")) if item),
        "OKENGINE_CRON_SCRIPTS": str(ENGINE / "scripts" / "cron"),
    })
    return subprocess.run(
        [sys.executable, str(plugin / "runner.py"), "--job-id", job_id],
        cwd=target, env=env, capture_output=True, text=True, timeout=90, check=False,
    )


def _record(home: Path, job_id: str, stderr: str = "") -> dict:
    records = list((home / "cron-plus" / "runs" / job_id).glob("*.json"))
    assert len(records) == 1, (
        f"expected one durable cron-plus record for {job_id}: {records}; "
        f"runner stderr: {stderr[-1200:]}"
    )
    return json.loads(records[0].read_text(encoding="utf-8"))


def test_pinned_runner_records_real_target_success_and_failure(tmp_path):
    plugin = Path(os.environ["OKENGINE_CRON_PLUS_SOURCE"]).resolve()
    target = Path.cwd().resolve()
    actual = subprocess.run(["git", "rev-parse", "HEAD"], cwd=plugin,
                            capture_output=True, text=True, check=True).stdout.strip()
    assert actual == CRON_PLUS_SHA
    _require_cron_plus_imports(target, plugin)

    home = tmp_path / "hermes-home"
    store = home / "cron-plus" / "jobs.json"
    store.parent.mkdir(parents=True)
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    scripts = home / "scripts"
    scripts.mkdir()
    fail = scripts / "fail.sh"
    fail.write_text("#!/bin/sh\nprintf 'fixture-script-failed\\n'\nexit 7\n", encoding="utf-8")
    fail.chmod(0o700)
    good = scripts / "good.sh"
    good.write_text("#!/bin/sh\nprintf 'fixture-script-succeeded\\n'\n", encoding="utf-8")
    good.chmod(0o700)
    jobs = [
        {"id": "fixture-fail", "name": "fixture-fail", "enabled": True, "no_agent": True,
         "script": str(fail), "schedule": {"kind": "interval", "interval_s": 3600},
         "deliver": "local"},
        {"id": "fixture-good", "name": "fixture-good", "enabled": True, "no_agent": True,
         "script": str(good), "schedule": {"kind": "interval", "interval_s": 3600},
         "deliver": "local"},
    ]
    store.write_text(json.dumps({"jobs": jobs}) + "\n", encoding="utf-8")

    failed = _run(plugin, target, home, vault, "fixture-fail")
    assert failed.returncode == 1, (
        f"failed no-agent target job unexpectedly completed: {failed.stderr[-800:]}"
    )
    saved = json.loads(store.read_text(encoding="utf-8"))["jobs"]
    failed_job = next(job for job in saved if job["id"] == "fixture-fail")
    assert failed_job["last_run_success"] is False
    assert "fixture-script-failed" in str(failed_job["last_error"])
    failed_record = _record(home, "fixture-fail", failed.stderr)
    assert failed_record["status"] == "failed"
    assert "fixture-script-failed" in str(failed_record["error"])
    assert failed_record["executed_tool_call_turns"] == 0

    succeeded = _run(plugin, target, home, vault, "fixture-good")
    assert succeeded.returncode == 0, (
        f"successful no-agent target job failed: {succeeded.stderr[-800:]}"
    )
    saved = json.loads(store.read_text(encoding="utf-8"))["jobs"]
    good_job = next(job for job in saved if job["id"] == "fixture-good")
    assert good_job["last_run_success"] is True
    assert good_job["last_error"] is None
    good_record = _record(home, "fixture-good", succeeded.stderr)
    assert good_record["status"] == "succeeded"
    assert good_record["error"] is None
    outputs = list((home / "cron-plus" / "output" / "fixture-good").glob("*.md"))
    assert len(outputs) == 1 and "fixture-script-succeeded" in outputs[0].read_text(encoding="utf-8")


def test_pinned_runner_persists_failed_advertised_mcp_agent_job(
    tmp_path, monkeypatch, _isolated_plugin_imports,
):
    """The real pinned runner must not turn native registry loss into a clean fire."""
    assert _AGENT_READY, f"the carried series and cron-plus pin lack {_AGENT_MISSING}"
    plugin = Path(os.environ["OKENGINE_CRON_PLUS_SOURCE"]).resolve()
    target = Path.cwd().resolve()
    actual = subprocess.run(["git", "rev-parse", "HEAD"], cwd=plugin,
                            capture_output=True, text=True, check=True).stdout.strip()
    assert actual == CRON_PLUS_SHA

    home = tmp_path / "hermes-home"
    vault = tmp_path / "vault"
    home.mkdir()
    (vault / "wiki").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("WIKI_PATH", str(vault))
    monkeypatch.setenv("CRON_PLUS_DISABLED", "1")
    monkeypatch.syspath_prepend(str(plugin))
    (home / "config.yaml").write_text(
        "model:\n  default: local-fixture\ncron:\n  preflight: false\n",
        encoding="utf-8",
    )
    job_id = "fixture-mcp-registry-loss"
    name = "mcp__okengine_read__get_page"
    job = {
        "id": job_id, "name": job_id, "prompt": "disposable prompt",
        "enabled": True, "state": "scheduled", "enabled_toolsets": ["terminal"],
        "schedule": {"kind": "interval", "interval_s": 3600},
        "deliver": "local", "model": None, "provider": None, "base_url": None,
    }
    store = home / "cron-plus" / "jobs.json"
    store.parent.mkdir(parents=True)
    store.write_text(json.dumps({"jobs": [job]}) + "\n", encoding="utf-8")

    # Import the exact installed plugin after setting HERMES_HOME: its jobs
    # module computes the store path at import time. This is a runner contract,
    # not a replacement for the separate real-registry-dispatch fixture.
    spec = importlib.util.spec_from_file_location("_cron_plus_runner_contract", plugin / "runner.py")
    assert spec is not None and spec.loader is not None
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    assert Path(runner.jobs_mod.__file__).resolve() == plugin / "jobs.py"
    assert runner.jobs_mod.CRON_PLUS_HOME == store.parent
    runtime = {
        "api_key": "disposable-key", "base_url": "http://127.0.0.1:8845/v1",
        "provider": "custom", "api_mode": "chat_completions",
    }
    monkeypatch.setattr(sys, "argv", [str(plugin / "runner.py"), "--job-id", job_id])
    with patch("run_agent.AIAgent", autospec=True) as agent_cls, patch(
        "cron.scheduler._hermes_home", home), patch(
            "cron.scheduler_delivery._resolve_origin", autospec=True,
            return_value=None), patch(
                "hermes_cli.env_loader.load_hermes_dotenv", autospec=True), patch(
                    "hermes_cli.env_loader.reset_secret_source_cache", autospec=True), patch(
                        "hermes_state_registry.acquire", autospec=True,
                        return_value=None), patch(
                            "tools.mcp.manager.discover_mcp_tools",
                            autospec=True, return_value=[]), patch(
                                "hermes_cli.runtime_provider.resolve_runtime_provider",
                                autospec=True, return_value=runtime):
        agent = agent_cls.return_value
        agent.run_conversation.return_value = {"final_response": "looks successful"}
        agent._okengine_mcp_registry_losses = [name]
        with cron_jobs.use_cron_store(home):
            assert runner.main() == 1
    assert agent_cls.called, "the fixture must reach native agent execution"

    saved = json.loads(store.read_text(encoding="utf-8"))["jobs"]
    assert len(saved) == 1 and saved[0]["last_run_success"] is False
    assert name in str(saved[0]["last_error"])
    record = _record(home, job_id)
    assert record["status"] == "failed"
    assert name in str(record["error"])


def test_pinned_scheduler_tick_closes_another_lanes_orphaned_record(tmp_path):
    """okengine#1010: a runner killed from outside must not hold its record `running` until the
    same lane next starts. The real installed scheduler's tick closes it on the next tick, and
    leaves a live worker's record alone."""
    plugin = Path(os.environ["OKENGINE_CRON_PLUS_SOURCE"]).resolve()
    actual = subprocess.run(["git", "rev-parse", "HEAD"], cwd=plugin,
                            capture_output=True, text=True, check=True).stdout.strip()
    assert actual == CRON_PLUS_SHA

    home = tmp_path / "hermes-home"
    runs = home / "cron-plus" / "runs"
    (home / "cron-plus").mkdir(parents=True)
    (home / "cron-plus" / "jobs.json").write_text(json.dumps({"jobs": []}) + "\n",
                                                  encoding="utf-8")
    gone = subprocess.Popen(["true"])
    gone.wait()

    def running(lane: str, pid: int) -> Path:
        path = runs / lane / "2026-10-08_09-15-21-000000.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"api": 1, "job_id": lane, "status": "running",
                                    "ended_at": None, "pid": pid}), encoding="utf-8")
        return path

    killed = running("policy-audit", gone.pid)
    live = running("entity-link", os.getpid())
    _require_cron_plus_imports(Path.cwd().resolve(), plugin)
    env = dict(os.environ, HERMES_HOME=str(home), CRON_PLUS_DISABLED="1", PYTHONPATH=os.pathsep.join(
        item for item in (str(plugin), os.environ.get("PYTHONPATH")) if item))
    tick = subprocess.run(
        [sys.executable, "-c", "import json, scheduler; print(json.dumps(scheduler.tick()))"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False)

    assert tick.returncode == 0, tick.stderr[-1200:]
    summary = json.loads(tick.stdout.strip().splitlines()[-1])
    assert summary["reconciled_orphans"] == 1, summary
    closed = json.loads(killed.read_text(encoding="utf-8"))
    assert closed["status"] == "failed" and "orphaned" in closed["error"]
    assert json.loads(live.read_text(encoding="utf-8"))["status"] == "running"


_LOAD_PROBE = """
import json, threading
from hermes_cli.plugins import get_plugin_manager
real_start, tickers = threading.Thread.start, []
def start(thread):
    if thread.name == "cron-plus-ticker":
        tickers.append(thread.name)
        return None
    return real_start(thread)
threading.Thread.start = start
manager = get_plugin_manager()
manager.discover_and_load(force=True)
loaded = manager._plugins.get("cron-plus")
print(json.dumps(None if loaded is None else {
    "error": loaded.error, "kind": loaded.manifest.kind,
    "imported": loaded.module is not None, "tickers": tickers}))
"""


def test_general_loader_starts_the_pinned_runner(tmp_path):
    """The fleet shape: ``plugins.enabled: [cron-plus]``, no ``cron.provider``. Hermes 1.0 guesses
    an undeclared manifest kind from ``__init__.py`` text, and cron-plus v0.3.0's provider-mode
    markers filed it ``exclusive``: the general loader skipped it, ``hermes plugins list`` still
    said enabled, and no deployment's ticker started (v0.16.0 canary). The pinned plugin must load
    through Hermes' own loader and start exactly one runner ticker."""
    plugin = Path(os.environ["OKENGINE_CRON_PLUS_SOURCE"]).resolve()
    home = tmp_path / "hermes-home"
    (home / "plugins").mkdir(parents=True)
    (home / "plugins" / "cron-plus").symlink_to(plugin, target_is_directory=True)
    (home / "config.yaml").write_text("plugins:\n  enabled:\n    - cron-plus\n", encoding="utf-8")
    target = Path.cwd().resolve()
    env = dict(os.environ, HERMES_HOME=str(home), PYTHONPATH=os.pathsep.join(
        item for item in (str(target), os.environ.get("PYTHONPATH")) if item))
    probe = subprocess.run([sys.executable, "-c", _LOAD_PROBE], cwd=target, env=env,
                           capture_output=True, text=True, timeout=120, check=False)

    assert probe.returncode == 0, probe.stderr[-1200:]
    loaded = json.loads(probe.stdout.strip().splitlines()[-1])
    assert loaded is not None, "Hermes' loader did not discover the pinned cron-plus"
    assert loaded["error"] is None, f"Hermes' general loader skipped cron-plus: {loaded['error']}"
    assert loaded["kind"] == "standalone" and loaded["imported"], loaded
    assert loaded["tickers"] == ["cron-plus-ticker"], loaded
