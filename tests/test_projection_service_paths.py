"""The projection service's database orchestration — the 56% that reported no number (#600).

`okengine-projection/service.py` was outside the coverage source list, so it produced no
measurement at all. tests/test_projection_service.py already owned its pure decision functions
(`classify_sampled_page`, `churn_since`, `require_basic_health`, `require_reproducible`); what had
never been executed under measurement was everything that touches a connection — `bootstrap`,
`rebuild`, `health_check`, `verify_reproducible` — plus the service loop and CLI around them.

Two layers, deliberately, because neither alone is honest:

* **Correctness of the SQL** is proved by `ci/postgres_projection_integration.py`, which runs
  these same functions against a real PostgreSQL 17 in the required `postgres-projection-
  integration` job. A fake connection cannot validate a query; it can only agree with it.
* **Reachability of every line and branch** is what this file adds, so an edit that breaks the
  orchestration around those queries fails in the unit lane rather than waiting for a job with a
  database attached.

The connection double is `create_autospec(asyncpg.Connection)`, not a bare Mock: if asyncpg
renames or drops `fetchrow`/`fetchval`/`fetch`/`execute`, these tests fail at the double instead
of staying green against a contract that no longer exists. The vault scan is the REAL
`scan_vault` over a real temporary tree — it is pure filesystem code, and faking it would replace
the thing under test with a restatement of it.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import create_autospec

import asyncpg
import pytest

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 8, 17, 12, tzinfo=timezone.utc)


@pytest.fixture
def service():
    spec = importlib.util.spec_from_file_location(
        "projection_service_paths", REPO / "okengine-projection/service.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # The service now rejects missing/public writer credentials before it can
    # create a role. Exercise orchestration with a valid disposable DSN.
    module.WRITER_DSN = "postgresql://writer:strong@localhost/okengine"
    module.READER_PASSWORD = "different"
    yield module
    sys.modules.pop(spec.name, None)


@pytest.fixture
def vault(tmp_path):
    """A real two-page vault, scanned by the real scanner."""
    wiki = tmp_path / "wiki/entities"
    wiki.mkdir(parents=True)
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {}\n", encoding="utf-8")
    (wiki / "acme.md").write_text(
        "---\nid: entity-acme\ntype: company\ntitle: Acme\n---\nbody\n", encoding="utf-8")
    (wiki / "beta.md").write_text(
        "---\nid: entity-beta\ntype: company\ntitle: Beta\n---\nbody\n", encoding="utf-8")
    return tmp_path


def connection(answers: dict[str, object]):
    """An autospec'd asyncpg connection that answers by SQL fragment, longest fragment first.

    An unrecognised query is an AssertionError rather than a None: a double that silently answers
    a question it was never taught is how a test keeps passing after the code starts asking
    something else.
    """
    conn = create_autospec(asyncpg.Connection, instance=True)
    ordered = sorted(answers.items(), key=lambda item: -len(item[0]))

    def answer(sql, *args, **kwargs):
        for fragment, value in ordered:
            if fragment in sql:
                return value(*args) if callable(value) else value
        raise AssertionError(f"the double was asked an unexpected query: {sql!r}")

    conn.fetchval.side_effect = answer
    conn.fetchrow.side_effect = answer
    conn.fetch.side_effect = answer
    conn.execute.side_effect = lambda sql, *a, **k: None
    return conn


def configure(service, vault, tmp_path, conn, **projector):
    """Point the module at the temp vault and the double, keeping the real scanner."""
    schema = tmp_path / "projection-schema.sql"
    schema.write_text("CREATE TABLE IF NOT EXISTS pages ();\n", encoding="utf-8")
    service.SCHEMA = schema
    service.WRITER_DSN = "postgresql://writer:strong@localhost/okengine"
    service.READER_PASSWORD = "a-real-password"
    service.projector.VAULT = vault

    async def connect(dsn):
        return conn

    asyncpg.connect = connect          # restored by the monkeypatch fixture in each test
    for name, value in projector.items():
        setattr(service.projector, name, value)


@pytest.fixture(autouse=True)
def restore_asyncpg():
    """`configure` assigns `asyncpg.connect` directly, because the service imports asyncpg INSIDE
    each function and so resolves it from the live module every call. Put the real one back
    afterwards, or a later test inherits an earlier test's connection double."""
    real = asyncpg.connect
    yield
    asyncpg.connect = real


def epoch_stats(**overrides):
    stats = {"epoch": 7, "files_seen": 2, "links": 0, "unchanged": 0, "reparsed": 2}
    stats.update(overrides)
    return stats


async def run_epoch_stub(conn, scan, dry_run=False):
    return epoch_stats()


async def load_state_stub(conn):
    return {}, {}


# --- bootstrap -----------------------------------------------------------------------------------

def test_bootstrap_refuses_to_run_without_its_schema_file(service, tmp_path):
    service.SCHEMA = tmp_path / "absent.sql"
    with pytest.raises(RuntimeError, match="projection schema missing"):
        asyncio.run(service.bootstrap(connection({})))


def test_bootstrap_refuses_a_non_utf8_server(service, tmp_path):
    """A LATIN1 cluster silently mangles every title it stores; recreating PGDATA is the only
    fix, so this has to fail before anything is written."""
    service.SCHEMA = tmp_path / "s.sql"
    service.SCHEMA.write_text("SELECT 1;\n", encoding="utf-8")
    conn = connection({"SHOW server_encoding": "LATIN1"})
    with pytest.raises(RuntimeError, match="server_encoding is LATIN1"):
        asyncio.run(service.bootstrap(conn))


@pytest.mark.parametrize("exists, expected", [(True, "ALTER ROLE"), (False, "CREATE ROLE")])
def test_bootstrap_creates_the_reader_role_once_and_resets_its_password_after(
        service, tmp_path, exists, expected):
    """Restarting the container must not fail because the role survived the last run, and must
    still apply a rotated password."""
    service.SCHEMA = tmp_path / "s.sql"
    service.SCHEMA.write_text("SELECT 1;\n", encoding="utf-8")
    service.READER_PASSWORD = "a-real-password"
    conn = connection({
        "SHOW server_encoding": "UTF8",
        "FROM pg_roles": exists,
        "quote_literal": "'a-real-password'",
    })
    asyncio.run(service.bootstrap(conn))
    statements = [call.args[0] for call in conn.execute.call_args_list]
    assert any(expected in text for text in statements), statements
    assert any("GRANT SELECT ON ALL TABLES" in text for text in statements)
    assert any("ALTER DEFAULT PRIVILEGES" in text for text in statements)


def test_bootstrap_refuses_the_shipped_default_password(service, tmp_path):
    """The template ships a placeholder; starting with it exposes the read role on every
    deployment that never changed it."""
    service.SCHEMA = tmp_path / "s.sql"
    service.SCHEMA.write_text("SELECT 1;\n", encoding="utf-8")
    service.READER_PASSWORD = "okengine-reader-local"
    conn = connection({"SHOW server_encoding": "UTF8"})
    with pytest.raises(RuntimeError, match="OKENGINE_PROJECTION_READER_PASSWORD"):
        asyncio.run(service.bootstrap(conn))


# --- rebuild -------------------------------------------------------------------------------------

def test_rebuild_without_a_writer_dsn_is_a_named_failure(service):
    service.WRITER_DSN = ""
    with pytest.raises(RuntimeError, match="OKENGINE_PROJECTION_WRITER_DSN is not set"):
        asyncio.run(service.rebuild())


def test_rebuild_bootstraps_then_projects_and_always_closes_the_connection(
        service, vault, tmp_path):
    async def project(conn, selected_vault, *, force_reconcile=False):
        assert selected_vault == vault
        assert force_reconcile is False
        return {"epoch": 7}
    conn = connection({
        "SHOW server_encoding": "UTF8", "FROM pg_roles": True, "quote_literal": "'x'",
    })
    configure(service, vault, tmp_path, conn, project=project)
    assert asyncio.run(service.rebuild())["epoch"] == 7
    conn.close.assert_awaited()


def test_explicit_rebuild_forces_filesystem_reconciliation(service, vault, tmp_path):
    async def project(conn, selected_vault, *, force_reconcile=False):
        assert selected_vault == vault
        return {"force_reconcile": force_reconcile}
    conn = connection({
        "SHOW server_encoding": "UTF8", "FROM pg_roles": True, "quote_literal": "'x'",
    })
    configure(service, vault, tmp_path, conn, project=project)
    assert asyncio.run(service.rebuild(force_reconcile=True)) == {"force_reconcile": True}
    conn.close.assert_awaited()


def test_rebuild_closes_the_connection_even_when_the_epoch_fails(service, vault, tmp_path):
    """A leaked connection per failed cycle exhausts max_connections in a day of retries."""
    async def explode(conn, selected_vault, *, force_reconcile=False):
        raise RuntimeError("epoch exploded")

    conn = connection({
        "SHOW server_encoding": "UTF8", "FROM pg_roles": True, "quote_literal": "'x'",
    })
    configure(service, vault, tmp_path, conn, project=explode)
    with pytest.raises(RuntimeError, match="epoch exploded"):
        asyncio.run(service.rebuild())
    conn.close.assert_awaited()


# --- health_check --------------------------------------------------------------------------------

def health_answers(service, vault, *, rows=2, sample=(), age=10, finished=None):
    # The fixture writes its pages NOW, so an epoch stamped in the past legitimately counts both
    # of them as churn. Default the epoch to just after the vault was built; the churn cases pass
    # an explicitly older `finished` to make the corpus move under the projection on purpose.
    finished = finished or datetime.now(timezone.utc) + timedelta(hours=1)
    return {
        "OKENGINE_PROJECTION_WRITER_DSN": None,
        "v_projection_health": {"epoch": 7, "age_seconds": age, "finished_at": finished},
        "FROM projection_runs": {"epoch": 7, "ok": True, "error": None,
                                 "finished_at": finished},
        "SELECT count(*) FROM pages": rows,
        "ORDER BY random()": list(sample),
    }


def test_health_check_without_a_writer_dsn_is_a_named_failure(service):
    service.WRITER_DSN = ""
    with pytest.raises(RuntimeError, match="OKENGINE_PROJECTION_WRITER_DSN is not set"):
        asyncio.run(service.health_check())


def test_health_check_reports_the_facts_when_everything_agrees(service, vault, tmp_path):
    digest = __import__("hashlib").sha256(
        (vault / "wiki/entities/acme.md").read_bytes()).hexdigest()
    conn = connection(health_answers(service, vault, sample=[
        {"path": "entities/acme.md", "content_digest": digest,
         "indexed_at": datetime.now(timezone.utc) + timedelta(hours=1)}]))
    configure(service, vault, tmp_path, conn)
    report = asyncio.run(service.health_check())
    assert report == {"epoch": 7, "age_seconds": 10, "projected": 2, "eligible_files": 2,
                      "comparable": 1, "written_since_epoch": 0, "deleted_since_epoch": 0,
                      "scan_errors": 0}
    conn.close.assert_awaited()


def test_health_check_counts_a_deleted_page_as_churn_rather_than_corruption(
        service, vault, tmp_path):
    """okengine#600's sibling defect, already fixed and now measured: a page removed after the
    epoch is one row behind reality, not a digest mismatch. 412 of 48,968 rows on a live vault
    were reported as `digest drift` when nothing had been compared at all."""
    conn = connection(health_answers(service, vault, sample=[
        {"path": "entities/vanished.md", "content_digest": "0" * 64,
         "indexed_at": datetime.now(timezone.utc)}]))
    configure(service, vault, tmp_path, conn)
    with pytest.raises(RuntimeError, match="comparable=0"):
        asyncio.run(service.health_check())


def test_health_check_still_fails_on_a_page_whose_bytes_changed(service, vault, tmp_path):
    conn = connection(health_answers(service, vault, sample=[
        {"path": "entities/acme.md", "content_digest": "0" * 64,
         "indexed_at": datetime.now(timezone.utc) + timedelta(hours=1)}]))
    configure(service, vault, tmp_path, conn)
    with pytest.raises(RuntimeError, match="digest drift: 1 of 0"):
        asyncio.run(service.health_check())


def test_health_check_fails_when_the_row_count_cannot_be_explained_by_churn(
        service, vault, tmp_path):
    conn = connection(health_answers(service, vault, rows=99))
    configure(service, vault, tmp_path, conn)
    with pytest.raises(RuntimeError, match="unexplained"):
        asyncio.run(service.health_check())


def test_health_check_rejects_zero_digest_sample(service, vault, tmp_path, monkeypatch):
    conn = connection(health_answers(service, vault))
    configure(service, vault, tmp_path, conn)
    monkeypatch.setenv("OKENGINE_PROJECTION_DIGEST_SAMPLE", "0")
    with pytest.raises(RuntimeError, match="must be at least 1"):
        asyncio.run(service.health_check())


def test_health_check_skips_a_page_written_since_the_epoch(service, vault, tmp_path):
    """`newer` proves nothing either way, so it must not count as comparable OR as a mismatch."""
    conn = connection(health_answers(
        service, vault,
        sample=[{"path": "entities/acme.md", "content_digest": "0" * 64,
                 "indexed_at": datetime(2000, 1, 1, tzinfo=timezone.utc)}],
        finished=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    configure(service, vault, tmp_path, conn)
    with pytest.raises(RuntimeError, match="comparable=0"):
        asyncio.run(service.health_check())


# --- verify_reproducible -------------------------------------------------------------------------

def verify_answers(*, comparable=2, rows=(), links=()):
    # Keyed on what makes each query DIFFERENT, not on a prefix they share: all three select from
    # `public.pages live JOIN scratch.pages rebuilt`, so a fragment covering that join matches the
    # count query as well and hands it a list.
    return {
        "live.namespace": list(rows),               # the row-level column comparison
        "WITH comparable AS": list(links),          # the link aggregate
        "SELECT count(*) FROM public.pages": comparable,
    }


def test_verify_reproducible_reports_a_clean_rebuild_and_drops_its_scratch_schema(
        service, vault, tmp_path):
    conn = connection(verify_answers())
    configure(service, vault, tmp_path, conn, run_epoch=run_epoch_stub)
    assert asyncio.run(service.verify_reproducible()) == {
        "comparable": 2, "row_mismatches": 0, "link_mismatches": 0, "scratch_epoch": 7}
    dropped = [call.args[0] for call in conn.execute.call_args_list
               if "DROP SCHEMA" in call.args[0]]
    assert len(dropped) == 2, "the scratch schema is dropped before AND after the rebuild"
    conn.close.assert_awaited()


def test_verify_reproducible_fails_when_the_same_bytes_project_differently(
        service, vault, tmp_path):
    conn = connection(verify_answers(rows=[{"path": "entities/acme.md"}]))
    configure(service, vault, tmp_path, conn, run_epoch=run_epoch_stub)
    with pytest.raises(RuntimeError, match="non-deterministic: 1 row and 0 link"):
        asyncio.run(service.verify_reproducible())


def test_verify_reproducible_drops_the_scratch_schema_even_when_it_fails(
        service, vault, tmp_path):
    """A left-behind scratch schema makes the NEXT verification compare against stale rows."""
    conn = connection(verify_answers(comparable=0))
    configure(service, vault, tmp_path, conn, run_epoch=run_epoch_stub)
    with pytest.raises(RuntimeError, match="comparable=0"):
        asyncio.run(service.verify_reproducible())
    assert any("DROP SCHEMA" in call.args[0] for call in conn.execute.call_args_list)
    conn.close.assert_awaited()


# --- the service loop ------------------------------------------------------------------------------

def test_run_service_once_prints_the_epoch_and_succeeds(service, capsys):
    async def rebuild():
        return epoch_stats()

    service.rebuild = rebuild
    assert asyncio.run(service.run_service(True)) == 0
    assert json.loads(capsys.readouterr().out)["epoch"] == 7


def test_run_service_once_reports_a_failed_rebuild_on_stderr_and_exits_nonzero(service, capsys):
    async def rebuild():
        raise RuntimeError("no database")

    service.rebuild = rebuild
    assert asyncio.run(service.run_service(True)) == 1
    assert "projection rebuild failed: RuntimeError: no database" in capsys.readouterr().err


def test_the_long_running_loop_survives_a_failed_cycle_and_retries_after_a_short_backoff(
        service, capsys, monkeypatch):
    """A rebuild that raises must not kill the service. A failed startup (scheduled) scan falls
    straight back to incremental projection; a failed incremental rebuild retries after
    RETRY_SECONDS -- not a whole interval, which on the hourly default left the projection
    unusable for an hour."""
    attempts = []

    async def rebuild(*, force_reconcile=False):
        attempts.append(force_reconcile)
        if len(attempts) <= 2:
            raise RuntimeError("transient")
        raise Stop

    class Stop(BaseException):      # not Exception: the loop must not swallow the test's exit
        pass

    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    service.rebuild = rebuild
    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        asyncio.run(service.run_service(False))
    assert attempts == [True, False, False], "the failed full scan fell back to incremental"
    assert slept == [60], "a failed incremental rebuild retries after one minute"
    assert "transient" in capsys.readouterr().err


class _Stop(BaseException):         # not Exception: the loop must not swallow the test's exit
    pass


def _loop(service, monkeypatch, states, *, rebuilds=2, interval=60, poll=15):
    """Drive the real loop: `states` is what each poll of the corpus returns (epoch, active)."""
    calls, slept = [], []
    polls = iter(states)

    async def health():
        return {"projected": 2}

    service.health_check = health
    monkeypatch.setattr(service, "monotonic", lambda: sum(slept))

    async def rebuild(*, force_reconcile=False):
        calls.append(force_reconcile)
        if len(calls) > rebuilds - 1 and len(calls) == rebuilds:
            raise _Stop
        return epoch_stats(corpus_epoch=10)

    async def sleep(seconds):
        slept.append(seconds)

    service.rebuild = rebuild
    service.INTERVAL_SECONDS, service.POLL_SECONDS = interval, poll
    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    monkeypatch.setattr(service, "corpus_state", lambda: next(polls))
    with pytest.raises(_Stop):
        asyncio.run(service.run_service(False))
    return calls, slept


def test_a_corpus_write_triggers_a_rebuild_on_the_next_poll(service, monkeypatch):
    """okengine#851: the refresh follows the corpus, not the clock."""
    calls, slept = _loop(service, monkeypatch, [(10, False), (11, False)])
    assert len(calls) == 2 and slept == [15, 15], "rebuilt after the second poll saw epoch 11"


def test_a_mutation_in_flight_is_waited_out_before_projecting(service, monkeypatch):
    calls, slept = _loop(service, monkeypatch, [(11, True), (11, True), (11, False)])
    assert slept == [15, 15, 15], "no rebuild while active.json says a mutation is mid-flight"


def test_a_quiet_vault_is_still_refreshed_at_the_interval(service, monkeypatch):
    """Without writes the projection must still refresh before it ages past its staleness limit;
    the last poll step is trimmed to the interval rather than overshooting it."""
    calls, slept = _loop(service, monkeypatch, [(10, False)] * 5, interval=40, poll=15)
    assert slept == [15, 15, 10] and calls == [True, True]


def _scheduled_failure_loop(service, monkeypatch, *, fail_scan, fail_health, cycles=4):
    """Drive the real loop on a busy vault (every poll sees a new epoch) for `cycles` rebuilds."""
    calls, slept, clock = [], [], [0.0]
    monkeypatch.setattr(service, "monotonic", lambda: clock[0])

    async def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    async def rebuild(*, force_reconcile=False):
        calls.append(force_reconcile)
        if len(calls) > cycles:
            raise _Stop
        if fail_scan and force_reconcile:
            raise RuntimeError("canonical corpus changed during projection reconciliation; retry")
        return epoch_stats(corpus_epoch=int(clock[0]))

    async def health():
        if fail_health:
            raise RuntimeError("count drift: 1 unexplained")
        return {"projected": 2}

    service.rebuild, service.health_check = rebuild, health
    service.INTERVAL_SECONDS, service.POLL_SECONDS = 3600, 15
    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    monkeypatch.setattr(service, "corpus_state", lambda: (int(clock[0]) + 1, False))
    with pytest.raises(_Stop):
        asyncio.run(service.run_service(False))
    return calls, slept


def test_a_failed_scheduled_scan_falls_back_to_incremental_projection(service, monkeypatch, capsys):
    """A full scan that keeps failing (a busy vault, the deletion guard) must not starve the
    journal-fed path: the next cycle projects incrementally, and the full scan waits for retry."""
    calls, slept = _scheduled_failure_loop(service, monkeypatch, fail_scan=True, fail_health=False)
    assert calls[:4] == [True, False, False, False], f"full scan retried before its backoff: {calls}"
    assert 60 not in slept, "a failed scheduled scan must not sleep RETRY_SECONDS before projecting"
    assert "canonical corpus changed" in capsys.readouterr().err


def test_a_failed_scheduled_scan_is_retried_after_the_scan_backoff(service, monkeypatch):
    calls, slept = _scheduled_failure_loop(service, monkeypatch, fail_scan=True, fail_health=False,
                                           cycles=40)
    first_retry = calls.index(True, 1)
    assert sum(slept[:first_retry - 1]) >= service.SCAN_RETRY_SECONDS, "retried too early"
    assert sum(slept[:first_retry - 1]) < service.INTERVAL_SECONDS, "waited a whole interval"


def test_a_failing_health_check_still_advances_the_scan_schedule(service, monkeypatch, capsys):
    """Health reports drift; it never blocks projection or forces back-to-back full scans."""
    calls, _ = _scheduled_failure_loop(service, monkeypatch, fail_scan=False, fail_health=True)
    assert calls[:4] == [True, False, False, False], f"health failure re-forced full scans: {calls}"
    err = capsys.readouterr().err
    assert "projection health check failed: RuntimeError: count drift" in err
    assert "projection rebuild failed" not in err


def test_corpus_state_reads_the_live_epoch_and_the_in_flight_marker(service, tmp_path):
    state = tmp_path / ".okengine" / "corpus"
    assert service.corpus_state(tmp_path) == (0, False), "no corpus state yet reads as epoch 0"
    state.mkdir(parents=True)
    (state / "epoch").write_text("12\n", encoding="ascii")
    (state / "active.json").write_text("{}", encoding="utf-8")
    assert service.corpus_state(tmp_path) == (12, True)


def test_corpus_state_defaults_to_the_projector_vault(service, monkeypatch, tmp_path):
    monkeypatch.setattr(service.projector, "VAULT", tmp_path)
    assert service.corpus_state() == (0, False)


# --- the CLI ---------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def restore_sigterm():
    previous = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, previous)


def test_main_health_prints_the_report_and_returns_zero(service, capsys):
    async def health_check():
        return {"epoch": 7}

    service.health_check = health_check
    assert service.main(["--health"]) == 0
    assert json.loads(capsys.readouterr().out) == {"epoch": 7}


def test_main_verify_prints_the_report_and_returns_zero(service, capsys):
    async def verify_reproducible():
        return {"comparable": 2}

    service.verify_reproducible = verify_reproducible
    assert service.main(["--verify"]) == 0
    assert json.loads(capsys.readouterr().out) == {"comparable": 2}


def test_main_defaults_to_running_the_service(service, capsys):
    async def rebuild():
        return epoch_stats()

    service.rebuild = rebuild
    assert service.main(["--once"]) == 0


def test_main_reconcile_forces_a_single_full_scan(service, capsys):
    calls = []

    async def rebuild(*, force_reconcile=False):
        calls.append(force_reconcile)
        return epoch_stats()

    service.rebuild = rebuild
    assert service.main(["--reconcile"]) == 0
    assert calls == [True]


def test_main_turns_any_failure_into_a_named_nonzero_exit(service, capsys):
    """The container's restart policy reads the exit code; a traceback on stdout is not one."""
    async def health_check():
        raise RuntimeError("no database")

    service.health_check = health_check
    assert service.main(["--health"]) == 1
    assert "projection operation failed: RuntimeError: no database" in capsys.readouterr().err


def test_main_installs_a_sigterm_handler_that_exits_cleanly(service):
    """Compose sends SIGTERM on `down`; the default action would report an abnormal exit."""
    async def rebuild():
        return epoch_stats()

    service.rebuild = rebuild
    service.main(["--once"])
    handler = signal.getsignal(signal.SIGTERM)
    assert callable(handler)
    with pytest.raises(SystemExit) as exited:
        handler(signal.SIGTERM, None)
    assert exited.value.code == 0


def _load_service(monkeypatch, poll):
    monkeypatch.setenv("OKENGINE_PROJECTION_POLL_SECONDS", poll)
    spec = importlib.util.spec_from_file_location(
        "projection_service_poll", REPO / "okengine-projection/service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("poll, expected", [("0", 1), ("-5", 1), ("1", 1), ("15", 15)])
def test_the_poll_interval_is_at_least_one_second(monkeypatch, poll, expected):
    assert _load_service(monkeypatch, poll).POLL_SECONDS == expected


def _wait(service, monkeypatch, projected, budget, states, poll=15):
    slept, polls = [], iter(states)

    async def sleep(seconds):
        slept.append(seconds)

    service.POLL_SECONDS = poll
    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    monkeypatch.setattr(service, "corpus_state", lambda: next(polls))
    asyncio.run(service.wait_for_change(projected, budget))
    return slept


def test_an_epoch_that_moved_backwards_is_a_change(service, monkeypatch):
    """An unreadable epoch reads as 0 (read_epoch): that is a different corpus, not a quiet one."""
    assert _wait(service, monkeypatch, 10, 60, [(0, False)]) == [15]


def test_an_unchanged_epoch_is_compared_by_value(service, monkeypatch):
    big = int("10000000001")
    assert _wait(service, monkeypatch, big, 30, [(int("10000000001"), False)] * 2) == [15, 15]


def test_an_exhausted_budget_does_not_poll(service, monkeypatch):
    assert _wait(service, monkeypatch, 10, -1, []) == []
    assert _wait(service, monkeypatch, 10, 0, []) == []


def test_busy_vault_reconciles_unjournaled_files_on_schedule(service, vault, monkeypatch, capsys):
    clock = [0]
    observations = []
    rows = {}
    digests = []
    wiki = vault / "wiki/entities"
    monkeypatch.setattr(service, "monotonic", lambda: 1000.5 + clock[0])
    service.INTERVAL_SECONDS = 55
    service.POLL_SECONDS = 15
    service.corpus_state = lambda: (clock[0], False)

    async def sleep(seconds):
        # A busy event loop wakes a second late on the shortened final poll.
        clock[0] += seconds + int(clock[0] == 45)
        if clock[0] == 15:
            (wiki / "acme.md").write_text("---\nid: entity-acme\ntitle: Revised\n---\n")
            (wiki / "beta.md").unlink()
            (wiki / "new.md").write_text("---\nid: entity-new\ntitle: New\n---\n")
        if clock[0] > 60:
            raise _Stop

    async def rebuild(*, force_reconcile=False):
        if force_reconcile:
            scan = service.projector.scan_vault(vault, known=rows)
            rows.clear()
            rows.update({row["path"]: row for row in scan.pages})
        observations.append((clock[0], sorted(row["title"] for row in rows.values())))
        return epoch_stats(corpus_epoch=clock[0])

    async def health():
        digests.append(clock[0])
        return {"projected": len(rows)}

    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    service.rebuild = rebuild
    service.health_check = health
    with pytest.raises(_Stop):
        asyncio.run(service.run_service(False))
    assert observations == [(t, ["Acme", "Beta"]) for t in (0, 15, 30, 45)] + [
        (56, ["New", "Revised"])]
    assert digests == [0, 56]
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["projection_health"] for e in events if "projection_health" in e] == [
        {"projected": 2}, {"projected": 2}]
