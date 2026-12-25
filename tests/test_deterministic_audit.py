"""Smoke test for scripts/audit/deterministic_audit.py (okengine#334).

scripts/audit/ is EXCLUDED from the public snapshot, so this test SKIPS (not errors) when the script
is absent — the publish-tree-divergence convention the script itself detects. Runs the non-network
checks directly (no git ls-remote) and asserts the finding contract.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "audit" / "deterministic_audit.py"
pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(), reason="scripts/audit excluded from the public snapshot — runs in the source repo")


def _load():
    spec = importlib.util.spec_from_file_location("deterministic_audit", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m._findings.clear()
    return m


@pytest.mark.timeout(180)   # walks the whole repo four times; timed out at the 30s default on loaded runners
                            # in MR pipelines 12994, 12993, 12995 and 13021 (file measured at ~50s on CI)
def test_findings_have_the_contract_shape():
    m = _load()
    # non-network checks against the real repo — must run without raising and emit well-formed findings
    m.check_scrub_parity()
    m.check_publish_tree_divergence()
    m.check_test_skip_blindspots()
    m.check_constant_drift()
    assert isinstance(m._findings, list)
    for f in m._findings:
        assert set(f) == {"severity", "dimension", "file", "detail"}, f
        assert f["severity"] in ("critical", "high", "medium", "low")
        assert f["detail"]


def test_publish_tree_divergence_is_clean_on_source():
    """The known publish-EXCLUDED-file reads are all guarded (test_issue204 skipif, etc.), so this
    dimension should report nothing on the current tree — a regression here means a new unguarded
    read of an excluded path (green locally, red in public CI)."""
    m = _load()
    m.check_publish_tree_divergence()
    hits = [f for f in m._findings if f["dimension"] == "publish-tree-divergence"]
    assert not hits, f"unguarded reads of publish-EXCLUDED paths: {[h['file'] for h in hits]}"


def test_publish_divergence_checks_only_retained_readers(tmp_path):
    m = _load()
    m.REPO = tmp_path
    m.PUBLISH = tmp_path / "publish.sh"
    m.PUBLISH.write_text(
        'EXCLUDE=(\n"private/secret.md" # comments may contain ) and "fake/path"\n'
        '"tests/private/" "tests/test_private.py"\n)\n'
    )
    readers = (
        "tests/private/test_nested.py", "tests/test_private.py",
        "tests/private_extra.py", "tests/test_private.py.extra.py", "scripts/public.py",
    )
    for name in readers:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('Path("private/secret.md").read_text()\n')
    (tmp_path / "tests/test_other.py").write_text('Path("secret.md.backup").read_text()\n')
    (tmp_path / "tests/test_root.py").write_text('(REPO / "secret.md").read_text()\n')
    (tmp_path / "tests/test_parts.py").write_text('(ROOT / "private" / "secret.md").read_text()\n')
    (tmp_path / "tests/test_fixture.py").write_text('(pack / "secret.md").read_text()\n')
    (tmp_path / "tests/test_guarded.py").write_text(
        'if Path("private/secret.md").is_file():\n'
        '    Path("private/secret.md").read_text()\n'
    )

    m.check_publish_tree_divergence()

    assert {f["file"] for f in m._findings} == {
        "tests/private_extra.py:1", "tests/test_private.py.extra.py:1", "scripts/public.py:1",
        "tests/test_root.py:1", "tests/test_parts.py:1",
    }


def test_publish_divergence_rejects_unterminated_exclusions(tmp_path):
    m = _load()
    m.PUBLISH = tmp_path / "publish.sh"
    m.PUBLISH.write_text('EXCLUDE=("private/secret.md"\n')
    with pytest.raises(ValueError, match="unterminated"):
        m.check_publish_tree_divergence()


def test_importorskip_dependencies_are_bound_to_the_full_suite():
    """Every conditional test import must be covered by the loud full-dependency guard."""
    m = _load()
    m.check_test_skip_blindspots()
    hits = [f for f in m._findings if f["dimension"] == "test-skip-blindspots"]
    assert not hits, f"unbound importorskip dependencies: {[h['detail'] for h in hits]}"


def test_importorskip_audit_handles_malformed_and_unbound_dynamic_tests(tmp_path, monkeypatch):
    m = _load()
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_conformance_full_deps.py").write_text('REQUIRED_FULL_DEPS = {"yaml"}\n')
    (tests / "test_bad.py").write_text("def broken(:\n")
    (tests / "test_dynamic.py").write_text(
        "import pytest\nname = 'new_optional_dep'\npytest.importorskip(name)\n"
        "pytest.importorskip(resolve_dependency())\n")
    monkeypatch.setattr(m, "REPO", tmp_path)
    m.check_test_skip_blindspots()
    hits = [f for f in m._findings if f["dimension"] == "test-skip-blindspots"]
    assert len(hits) == 1 and "new_optional_dep" in hits[0]["detail"]


def test_constant_drift_default_token_agrees():
    """The built-in default MCP token must agree across server.py / hardening_lib / write_server /
    compose (the fail-closed guards compare against it)."""
    m = _load()
    m.check_constant_drift()
    drift = [f for f in m._findings if f["dimension"] == "constant-drift" and "TOKEN" in f["detail"]]
    assert not drift, drift


def test_record_run_tracks_recurrence(tmp_path):  # okengine#352
    """Persist audit findings run-over-run so 'same bug rediscovered' is a NUMBER: record_run appends
    the run's findings to a tracked history and returns each finding's recurrence (# of PRIOR runs
    that surfaced the same dimension|file|detail key). Idempotent per run_id."""
    m = _load()
    hist = tmp_path / "findings-history.jsonl"
    m._findings.clear()
    m.add("high", "scrub-parity", ".scrub-patterns", "token X scrubbed at publish but not pre-commit")
    m.add("medium", "pin-lag", "engine-manifest.yaml", "cron-plus pin behind upstream")
    rec1 = m.record_run("run1", hist)
    assert set(rec1.values()) == {0}, f"first run: nothing recurs — {rec1}"

    m._findings.clear()
    m.add("high", "scrub-parity", ".scrub-patterns", "token X scrubbed at publish but not pre-commit")  # REPEAT
    m.add("high", "constant-drift", "okengine-mcp/server.py", "default token disagreement")             # NEW
    rec2 = m.record_run("run2", hist)
    scrub_key = next(k for k in rec2 if k.startswith("scrub-parity|"))
    drift_key = next(k for k in rec2 if k.startswith("constant-drift|"))
    assert rec2[scrub_key] == 1, f"repeated finding must show 1 prior run — {rec2}"
    assert rec2[drift_key] == 0, f"new finding recurs 0 — {rec2}"

    # idempotent: re-recording run2 does not double-count, and history stays at 2 runs (not 3)
    rec2b = m.record_run("run2", hist)
    assert rec2b[scrub_key] == 1, rec2b
    assert len(m._load_history(hist)) == 2

    # the raw detail is NOT persisted (leak-safe for a tracked file)
    assert "token X scrubbed" not in hist.read_text()


def test_pin_lag_reports_unverifiable_when_ls_remote_fails(tmp_path, monkeypatch):
    m = _load()
    m.MANIFEST = tmp_path / "engine-manifest.yaml"
    m.MANIFEST.write_text(f"one:\n  upstream: https://one.invalid/repo\n  pinned_sha: {'a' * 40}\n")
    monkeypatch.setattr(m, "_git", lambda *a, **kw: (1, "offline"))

    m.check_pin_lag()

    assert [f["detail"][:13] for f in m._findings] == ["UNVERIFIABLE:"]


def _isolated_git(monkeypatch, tmp_path):
    """A git that reads no operator or system config, with a fixed identity (CI mutation lanes run
    as root; the full suite as a user)."""
    import subprocess
    home = tmp_path / "home"
    home.mkdir()
    for key, value in {"HOME": str(home), "GIT_CONFIG_GLOBAL": str(home / "gitconfig"),
                       "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "fixture",
                       "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "fixture",
                       "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}.items():
        monkeypatch.setenv(key, value)

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                              text=True).stdout.strip()
    return git


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    """A local bare upstream: main = c1 -> c2 (HEAD); a tag on a commit off main; a side branch."""
    git = _isolated_git(monkeypatch, tmp_path)
    work = tmp_path / "work"
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    shas = {}
    for name in ("c1", "c2"):
        git(work, "commit", "-q", "--allow-empty", "-m", name)
        shas[name] = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", "-b", "tagged", shas["c1"])
    git(work, "commit", "-q", "--allow-empty", "-m", "tagged")
    shas["tagged"] = git(work, "rev-parse", "HEAD")
    git(work, "tag", "-a", "v1", "-m", "v1")
    git(work, "checkout", "-q", "-b", "side", shas["c1"])
    git(work, "commit", "-q", "--allow-empty", "-m", "side")
    shas["side"] = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", "main")
    git(work, "branch", "-q", "-D", "tagged")
    bare = tmp_path / "upstream.git"
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    return bare, shas


def _pin_findings(m, tmp_path, url, sha):
    m.MANIFEST = tmp_path / "engine-manifest.yaml"
    m.MANIFEST.write_text(f"dep:\n  upstream: {url}\n  pinned_sha: {sha}\n")
    m._findings.clear()
    m.check_pin_lag()
    return [(f["severity"], f["dimension"], f["detail"]) for f in m._findings]


def test_pin_on_upstream_head_is_clean(tmp_path, upstream):
    bare, shas = upstream
    assert _pin_findings(_load(), tmp_path, bare, shas["c2"]) == []


def test_pin_behind_default_branch_is_behind(tmp_path, upstream):
    bare, shas = upstream
    [(severity, dimension, detail)] = _pin_findings(_load(), tmp_path, bare, shas["c1"])
    assert (severity, dimension) == ("medium", "pin-lag") and "BEHIND" in detail


def test_pin_only_on_a_side_branch_is_unreachable(tmp_path, upstream):
    """okengine#1119 F16: a pin that diverged onto a side branch was reported as BEHIND. Deleting
    that branch breaks every fresh install, so it is its own HIGH finding."""
    bare, shas = upstream
    [(severity, dimension, detail)] = _pin_findings(_load(), tmp_path, bare, shas["side"])
    assert (severity, dimension) == ("high", "pin-unreachable"), detail
    assert "BEHIND" not in detail and "refs/heads/side" in detail


def test_pin_off_default_but_tagged_is_reachable(tmp_path, upstream):
    bare, shas = upstream
    [(severity, dimension, detail)] = _pin_findings(_load(), tmp_path, bare, shas["tagged"])
    assert (severity, dimension) == ("medium", "pin-lag")
    assert "v1" in detail and "BEHIND" not in detail


def test_pin_reachability_fetch_failure_is_unverifiable_not_unreachable(
        tmp_path, upstream, monkeypatch):
    bare, shas = upstream
    m = _load()
    real = m._git
    monkeypatch.setattr(m, "_git", lambda *a, **kw: (128, "fetch refused")
                        if "fetch" in a else real(*a, **kw))
    [(severity, dimension, detail)] = _pin_findings(m, tmp_path, bare, shas["side"])
    assert (severity, dimension) == ("medium", "pin-lag")
    assert detail.startswith("UNVERIFIABLE") and "fetch refused" in detail


def test_scrub_parity_reports_missing_pattern_file_and_token(tmp_path):
    m = _load()
    m.PUBLISH = tmp_path / "publish.sh"
    m.SCRUB = tmp_path / ".scrub-patterns"
    m.PUBLISH.write_text("grep -riIlE 'secret-token|192[.]168' .\n")
    m.check_scrub_parity()
    assert any("absent" in f["detail"] for f in m._findings)

    m._findings.clear()
    m.SCRUB.write_text("something-else\n")
    m.check_scrub_parity()
    assert any("'secret-token'" in f["detail"] for f in m._findings)


def test_history_loader_ignores_blank_and_malformed_lines(tmp_path):
    m = _load()
    history = tmp_path / "history.jsonl"
    history.write_text('\n{broken}\n{"run":"ok","findings":[]}\n')
    assert m._load_history(history) == [{"run": "ok", "findings": []}]


def test_main_json_record_and_human_modes(monkeypatch, tmp_path, capsys):
    m = _load()
    checks = ["check_pin_lag", "check_scrub_parity", "check_publish_tree_divergence",
              "check_test_skip_blindspots", "check_constant_drift"]
    for name in checks:
        monkeypatch.setattr(m, name, lambda: None)

    monkeypatch.setattr(sys, "argv", ["audit", "--json"])
    assert m.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"] == [] and payload["count"] == 0
    assert "sha" in payload["source_context"]

    m.add("high", "dimension", "file", "detail")
    monkeypatch.setattr(sys, "argv", ["audit"])
    assert m.main() == 0
    assert "[HIGH] dimension" in capsys.readouterr().out

    m.REPO = tmp_path
    m.HISTORY = tmp_path / "history.jsonl"
    monkeypatch.setattr(sys, "argv", ["audit", "--record", "--run-id", "run-x"])
    assert m.main() == 0
    assert "recorded 1 finding" in capsys.readouterr().out


def test_git_and_pin_lag_remaining_edges(tmp_path, monkeypatch):
    m = _load()
    monkeypatch.setattr(
        m.subprocess, "run",
        lambda *_a, **_k: type("Result", (), {"returncode": 0, "stdout": "ok", "stderr": ""})(),
    )
    assert m._git("status") == (0, "ok")
    monkeypatch.setattr(
        m.subprocess, "run",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("git absent")),
    )
    assert m._git("status") == (1, "git absent")

    sha = "a" * 40
    m.MANIFEST = tmp_path / "manifest.yaml"
    m.MANIFEST.write_text(
        "one:\n  upstream: u1\n  no_pin: true\n"
        f"two:\n  upstream: same\n  pinned_sha: {sha}\n"
        f"three:\n  upstream: same\n  pinned_sha: {sha}\n"
    )
    monkeypatch.setattr(m, "_git", lambda *_a, **_k: (0, f"{sha} HEAD\n"))
    m.check_pin_lag()
    assert m._findings == []


def test_scrub_and_publish_divergence_unverifiable_and_finding(tmp_path):
    m = _load()
    m.PUBLISH = tmp_path / "publish.sh"
    m.PUBLISH.write_text("no scrub expression here\n")
    m.check_scrub_parity()
    assert any("could not find" in f["detail"] for f in m._findings)

    m._findings.clear()
    m.check_publish_tree_divergence()
    assert m._findings == []

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "tests" / "test_read.py").write_text('Path("private/secret.md").read_text()\n')
    m.REPO = repo
    m.PUBLISH.write_text('EXCLUDE=("private/secret.md")\n')
    m.check_publish_tree_divergence()
    assert any(f["dimension"] == "publish-tree-divergence" for f in m._findings)


def test_constant_drift_reports_token_and_supply_chain_mismatch(tmp_path):
    m = _load()
    m.REPO = tmp_path
    m.MANIFEST = tmp_path / "engine-manifest.yaml"
    sha = "1" * 40
    m.MANIFEST.write_text(f"cron-plus:\n  pinned_sha: {sha}\n")
    files = {
        "okengine-mcp/server.py": 'DEFAULT_LOCAL_TOKEN = "one"\n',
        "scripts/cron/hardening_lib.py": 'DEFAULT_LOCAL_TOKEN = "two"\n',
        "okengine-mcp/write_server.py": 'DEFAULT_LOCAL_TOKEN = "one"\n',
        "templates/pack/skeleton/docker-compose.yml": "OKENGINE_MCP_TOKEN=${OKENGINE_MCP_TOKEN:-one}\n",
        "docs/supply-chain.md": "different pin\n",
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    m.check_constant_drift()
    details = "\n".join(f["detail"] for f in m._findings)
    assert "disagree across surfaces" in details
    assert "not cited" in details

    (tmp_path / "okengine-mcp" / "server.py").write_text("no token here\n")
    m.MANIFEST.write_text("no cron pin\n")
    m._findings.clear()
    m.check_constant_drift()


def test_history_run_id_and_record_output_edges(tmp_path, monkeypatch, capsys):
    m = _load()
    history = tmp_path / "history.jsonl"
    history.write_text(json.dumps({"run": "old", "findings": [{}, {"key": "known"}]}) + "\n")
    m._findings.clear()
    assert m.record_run("new", history) == {}

    monkeypatch.setattr(sys, "argv", ["audit", "--run-id"])
    monkeypatch.setattr(m, "_git", lambda *_a: (0, "abc123\n"))
    assert m._run_id() == "abc123"
    monkeypatch.setattr(m, "_git", lambda *_a: (1, ""))
    assert m._run_id() == "unknown"
    monkeypatch.setattr(sys, "argv", ["audit"])
    assert m._run_id() == "unknown"

    checks = ["check_pin_lag", "check_scrub_parity", "check_publish_tree_divergence",
              "check_test_skip_blindspots", "check_constant_drift"]
    for name in checks:
        monkeypatch.setattr(m, name, lambda: None)
    m._findings.clear()
    monkeypatch.setattr(sys, "argv", ["audit"])
    assert m.main() == 0
    assert "mechanical dimensions are clean" in capsys.readouterr().out

    m.add("high", "dim", "file", "detail")
    key = m._finding_key(m._findings[0])
    monkeypatch.setattr(m, "record_run", lambda _run: {key: 2})
    monkeypatch.setattr(sys, "argv", ["audit", "--record", "--run-id", "now"])
    assert m.main() == 0
    assert "×3" in capsys.readouterr().out


def test_remote_refs_skips_malformed_lines():
    m = _load()
    assert m._remote_refs(f"warning: noise here\n{'a' * 40}\tHEAD\n\n") == {"HEAD": "a" * 40}


@pytest.mark.parametrize("where,why,expected", [
    ("unverifiable", "net down", ("medium", "pin-lag",
     "UNVERIFIABLE: u HEAD is 111111111111, pinned_sha is 888888888888, and its history could "
     "not be fetched to place the pin (net down). Re-run with network.")),
    ("unreachable", "", ("high", "pin-unreachable",
     "u pinned_sha 888888888888 is reachable from neither the default branch nor any tag "
     "(branch tip of: refs/heads/a-side, refs/heads/z-side). A fresh install depends on that "
     "side branch surviving; pin a commit on the default branch or a tag.")),
    ("tag", "v1, v2", ("medium", "pin-lag",
     "u pinned_sha 888888888888 is not on the default branch (HEAD 111111111111) but is "
     "reachable from tag(s) v1, v2. Confirm the tagged line is the intended one.")),
    ("default", "", ("medium", "pin-lag",
     "u HEAD is 111111111111, pinned_sha is 888888888888 — pin is BEHIND upstream HEAD. Review "
     "the intervening commits for a relevant fix (`git log 888888888888..111111111111` in a "
     "clone); a deliberate lag is fine, an unnoticed one is the class this catches.")),
])
def test_pin_lag_finding_text_per_placement(tmp_path, monkeypatch, where, why, expected):
    """Exact findings: 12-char shas, and only the branches whose tip IS the pin (refs with tips
    sorting below and above the pin are not named)."""
    m = _load()
    pin, head = "8" * 40, "1" * 40
    m.MANIFEST = tmp_path / "engine-manifest.yaml"
    m.MANIFEST.write_text(f"dep:\n  upstream: u\n  pinned_sha: {pin}\n")
    refs = (f"{head}\tHEAD\n{head}\trefs/heads/main\n{'0' * 40}\trefs/heads/low\n"
            f"{'f' * 40}\trefs/heads/high\n{pin}\trefs/heads/z-side\n{pin}\trefs/heads/a-side\n")
    monkeypatch.setattr(m, "_git", lambda *a, **kw: (0, refs))
    monkeypatch.setattr(m, "_pin_reachability", lambda url, sha: (where, why))
    m.check_pin_lag()
    assert [(f["severity"], f["dimension"], f["detail"]) for f in m._findings] == [expected]


def test_unreachable_pin_that_is_no_branch_tip_says_so(tmp_path, monkeypatch):
    m = _load()
    m.MANIFEST = tmp_path / "engine-manifest.yaml"
    m.MANIFEST.write_text(f"dep:\n  upstream: u\n  pinned_sha: {'8' * 40}\n")
    monkeypatch.setattr(m, "_git", lambda *a, **kw: (0, f"{'1' * 40}\tHEAD\n"))
    monkeypatch.setattr(m, "_pin_reachability", lambda url, sha: ("unreachable", ""))
    m.check_pin_lag()
    assert "(branch tip of: no branch)" in m._findings[0]["detail"]


def test_pin_at_head_does_not_stop_later_pins(tmp_path, upstream):
    bare, shas = upstream
    m = _load()
    m.MANIFEST = tmp_path / "engine-manifest.yaml"
    m.MANIFEST.write_text(f"one:\n  upstream: {bare}\n  pinned_sha: {shas['c2']}\n"
                          f"two:\n  upstream: {bare}/.\n  pinned_sha: {shas['side']}\n")
    m.check_pin_lag()
    assert [f["dimension"] for f in m._findings] == ["pin-unreachable"]


def test_pin_reachability_fetch_uses_long_timeout_and_bounded_reason(upstream, monkeypatch):
    bare, shas = upstream
    m = _load()
    real, timeouts = m._git, []

    def git(*a, **kw):
        timeouts.append(kw.get("timeout"))
        return (1, f"  {'x' * 200}  ") if "fetch" in a else real(*a, **kw)
    monkeypatch.setattr(m, "_git", git)
    assert m._pin_reachability(str(bare), shas["side"]) == ("unverifiable", "x" * 120)
    assert timeouts == [600, 600, 600]


def test_pin_reachability_names_at_most_five_tags(upstream):
    import subprocess
    bare, shas = upstream
    for name in ("a1", "a2", "a3", "a4", "a5"):
        subprocess.run(["git", "-C", str(bare), "tag", name, shas["tagged"]], check=True)
    assert _load()._pin_reachability(str(bare), shas["tagged"]) == ("tag", "a1, a2, a3, a4, a5")


def test_pin_sorting_below_head_is_still_placed(tmp_path, monkeypatch):
    """Only an equal pin is skipped; a pin whose sha sorts below HEAD's is still placed."""
    m = _load()
    m.MANIFEST = tmp_path / "engine-manifest.yaml"
    m.MANIFEST.write_text(f"dep:\n  upstream: u\n  pinned_sha: {'1' * 40}\n")
    monkeypatch.setattr(m, "_git", lambda *a, **kw: (0, f"{'f' * 40}\tHEAD\n"))
    monkeypatch.setattr(m, "_pin_reachability", lambda url, sha: ("default", ""))
    m.check_pin_lag()
    assert [f["detail"][-55:] for f in m._findings] == [
        "deliberate lag is fine, an unnoticed one is the class this catches."[-55:]]
