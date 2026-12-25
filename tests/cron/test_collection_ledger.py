import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

REPO = Path(__file__).resolve().parents[2]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_append_projection_preserves_zero_yield_failure_and_unknown(tmp_path):
    m = _load("collection_ledger", REPO / "scripts/cron/collection_ledger.py")
    now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    sources = [
        {"source_id": "official", "connector_id": "test", "label": "Official",
         "origin_class": "primary", "independent_origin": True},
        {"source_id": "never", "connector_id": "test", "label": "Never"},
    ]
    m.register_sources(tmp_path, sources)
    m.append_attempt(tmp_path, {
        "connector_id": "test", "source_id": "official",
        "started_at": now - timedelta(minutes=2), "finished_at": now,
        "outcome": "failure", "error_category": "http-503", "latency_ms": 10,
    })
    attempts = m.load_attempts(tmp_path, now=now)
    rows = m.project_current(m.load_sources(tmp_path), attempts, now=now)
    official = next(row for row in rows if row["source_id"] == "official")
    never = next(row for row in rows if row["source_id"] == "never")
    assert official["status"] == "failing" and official["fetched"] == 0
    assert official["consecutive_failures"] == 1 and official["last_success"] is None
    assert never["status"] == "unknown" and never["fetched"] is None
    line = next(tmp_path.glob("attempts-*.ndjson")).read_text().strip()
    assert json.loads(line)["error_category"] == "http-503"


def test_stale_success_is_not_rendered_healthy(tmp_path):
    m = _load("collection_ledger_stale", REPO / "scripts/cron/collection_ledger.py")
    now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    sources = [{"source_id": "s", "connector_id": "c", "label": "S"}]
    attempt = {"source_id": "s", "connector_id": "c", "outcome": "success",
               "started_at": now - timedelta(days=3), "finished_at": now - timedelta(days=3)}
    assert m.project_current(sources, [attempt], now=now)[0]["status"] == "stale"


def test_zero_yield_success_is_an_observed_healthy_attempt(tmp_path):
    m = _load("collection_ledger_zero", REPO / "scripts/cron/collection_ledger.py")
    now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    source = {"source_id": "s", "connector_id": "c", "label": "S"}
    attempt = {"source_id": "s", "connector_id": "c", "outcome": "success",
               "started_at": now, "finished_at": now, "fetched": 0, "accepted": 0}
    row = m.project_current([source], [attempt], now=now)[0]
    assert row["status"] == "healthy" and row["fetched"] == 0


def test_concurrent_appends_remain_complete_json_lines(tmp_path):
    m = _load("collection_ledger_append", REPO / "scripts/cron/collection_ledger.py")
    now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)

    def write(n):
        m.append_attempt(tmp_path, {"connector_id": "c", "source_id": f"s{n}",
                                    "started_at": now + timedelta(seconds=n),
                                    "finished_at": now + timedelta(seconds=n),
                                    "outcome": "success"})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(40)))
    lines = next(tmp_path.glob("attempts-*.ndjson")).read_text().splitlines()
    assert len(lines) == 40
    assert {json.loads(line)["source_id"] for line in lines} == {f"s{n}" for n in range(40)}


def test_source_registry_reconciles_only_the_calling_connector(tmp_path):
    m = _load("collection_ledger_registry", REPO / "scripts/cron/collection_ledger.py")
    m.register_sources(tmp_path, [{"source_id": "a", "connector_id": "one"},
                                  {"source_id": "b", "connector_id": "two"}])
    m.register_sources(tmp_path, [], connector_id="one")
    assert [row["source_id"] for row in m.load_sources(tmp_path)] == ["b"]


def test_checkpoint_is_opaque_and_monthly_segments_prune(tmp_path):
    m = _load("collection_ledger_privacy", REPO / "scripts/cron/collection_ledger.py")
    digest = m.checkpoint_digest({"authorization": "secret", "page": 2})
    assert digest.startswith("sha256:") and "secret" not in digest
    old = tmp_path / "attempts-2025-01.ndjson"
    old.write_text("{}\n")
    removed = m.prune(tmp_path, now=datetime(2026, 7, 18, tzinfo=timezone.utc), retention_days=90)
    assert old in removed and not old.exists()


def test_dashboard_renders_unknowns_and_ops_artifact(tmp_path, monkeypatch):
    ledger = _load("collection_ledger", REPO / "scripts/cron/collection_ledger.py")
    health = _load("collection_health", REPO / "scripts/cron/collection_health.py")
    ledger.register_sources(tmp_path / "ledger", [{
        "source_id": "never", "connector_id": "demo", "label": "Never run",
    }])
    out = health.render(vault=tmp_path, ledger=tmp_path / "ledger",
                        now=datetime(2026, 7, 18, tzinfo=timezone.utc))
    text = out.read_text()
    assert out == tmp_path / "wiki/operational/collection-health.md"
    assert "| unknown | Never run" in text
    assert "never interpreted as zero or healthy" in text
    assert "recent yield: unknown — no collection attempts recorded" in text


def test_collection_health_empty_registry_latency_units_and_main(tmp_path, monkeypatch, capsys):
    health = _load("collection_health_edges", REPO / "scripts/cron/collection_health.py")
    assert health._latency(None) == "unknown"
    assert health._latency(3_600_000) == "1.0h"
    assert health._latency(4 * 86_400_000) == "4.0d"
    out = health.render(vault=tmp_path, ledger=tmp_path / "empty",
                        now=datetime(2026, 7, 18, tzinfo=timezone.utc))
    assert "No configured sources registered" in out.read_text()
    monkeypatch.setattr(health, "render", lambda: out)
    assert health.main() == 0
    printed = capsys.readouterr().out
    assert "collection-health: wrote" in printed and '"wakeAgent": false' in printed


def test_ledger_validation_load_races_retention_and_partial_status(tmp_path, monkeypatch):
    m = _load("collection_ledger_edges", REPO / "scripts/cron/collection_ledger.py")
    assert m.source_id("connector", "native", "My Source").startswith("my-source-")
    assert m.source_id("connector", "native", "!!!").startswith("source-")
    assert m.checkpoint_digest(None) is None
    with pytest.raises(ValueError, match="source_id and connector_id"):
        m.register_sources(tmp_path, [{"source_id": "missing-connector"}])
    with pytest.raises(ValueError, match="connector_id and source_id"):
        m.append_attempt(tmp_path, {})
    with pytest.raises(ValueError, match="invalid collection outcome"):
        m.append_attempt(tmp_path, {"connector_id": "c", "source_id": "s", "outcome": "bad"})
    with pytest.raises(ValueError, match="non-negative"):
        m.append_attempt(tmp_path, {"connector_id": "c", "source_id": "s", "fetched": -1})

    now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    old = tmp_path / "attempts-2026-07.ndjson"
    old.write_text("{broken\n" + json.dumps({
        "finished_at": "2020-01-01T00:00:00Z", "attempt_id": "old"}) + "\n")
    assert m.load_attempts(tmp_path, now=now, retention_days=1) == []
    original = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda path, *args, **kwargs:
                        (_ for _ in ()).throw(OSError("race"))
                        if path == old else original(path, *args, **kwargs))
    assert m.load_attempts(tmp_path, now=now) == []
    monkeypatch.setattr(Path, "read_text", original)
    assert m.prune(tmp_path, now=now, retention_days=365) == []

    source = {"source_id": "s", "connector_id": "c"}
    attempt = {"source_id": "s", "connector_id": "c", "outcome": "partial",
               "started_at": now, "finished_at": now}
    assert m.project_current([source], [attempt], now=now)[0]["status"] == "partial"


def test_query_variants_is_an_optional_non_negative_signal(tmp_path):
    """#1119: stored on every attempt (0 when absent), rejected when negative, not a yield count."""
    m = _load("collection_ledger_variants", REPO / "scripts/cron/collection_ledger.py")
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    base = {"connector_id": "c", "source_id": "s", "started_at": now, "finished_at": now,
            "outcome": "success"}
    assert m.append_attempt(tmp_path, base)["query_variants"] == 0
    assert m.append_attempt(tmp_path, {**base, "query_variants": 7})["query_variants"] == 7
    with pytest.raises(ValueError, match="query_variants must be non-negative"):
        m.append_attempt(tmp_path, {**base, "query_variants": -1})
    assert "query_variants" not in m.COUNT_FIELDS
