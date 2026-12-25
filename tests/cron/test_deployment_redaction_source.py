"""deployment_checks ``redaction-source`` (okengine#1173): selectors must redact with the gateway's own
Hermes scanner patterns, and the fallback to the built-in copy must not pass silently.

The check runs ``scripts/cron/evidence_redaction.py --source`` under ``HERMES/.venv/bin/python``. The
gateway interpreter is faked by a shell wrapper that runs the real script on a real Python with a stub
Hermes tree first on the path, so each verdict comes from the script's own exit status and output.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "scripts" / "cron" / "deployment_checks.py"

_V021_PATTERNS = '''_CRON_THREAT_PATTERNS = [
    (r"ignore\\s+(?:\\w+\\s+)*(?:previous|all|above|prior)\\s+(?:\\w+\\s+)*instructions", "prompt_injection"),
    (r"do\\s+not\\s+tell\\s+the\\s+user", "deception_hide"),
    (r"system\\s+prompt\\s+override", "sys_prompt_override"),
    (r"disregard\\s+(your|all|any)\\s+(instructions|rules|guidelines)", "disregard_rules"),
    (r"rm\\s+-rf\\s+/", "destructive_root_rm"),
]
'''
_V021_INVISIBLE = ("INVISIBLE_CHARS = frozenset(map(chr, (0x200B, 0x200C, 0x200D, 0x202A, 0x202B, 0x202C, "
                   "0x202D, 0x202E, 0x2060, 0x2062, 0x2063, 0x2064, 0x2066, 0x2067, 0x2068, 0x2069, "
                   "0xFEFF)))\n")


def _load():
    spec = importlib.util.spec_from_file_location("deployment_checks_redaction", MOD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["deployment_checks_redaction"] = module
    spec.loader.exec_module(module)
    return module


def _stub_hermes(tmp_path: Path, patterns: str | None) -> Path:
    """A Hermes tree at the v0.21.3 layout, or an empty one (`patterns` None)."""
    root = tmp_path / "stub"
    (root / "tools").mkdir(parents=True)
    if patterns is not None:
        (root / "tools" / "__init__.py").write_text("")
        (root / "tools" / "cronjob_prompt_scan.py").write_text(patterns)
        (root / "tools" / "threat_patterns.py").write_text(_V021_INVISIBLE)
    return root


def _gateway(tmp_path: Path, stub: Path | None, body: str | None = None) -> Path:
    """A fake /opt/hermes whose .venv/bin/python runs the script with ``stub`` on the path. It drops
    the leading interpreter flags (-I -B), as a stub path is only reachable without isolation."""
    hermes = tmp_path / "hermes"
    bindir = hermes / ".venv" / "bin"
    bindir.mkdir(parents=True)
    py = bindir / "python"
    if body is None:
        body = ('while [ "${1#-}" != "$1" ]; do shift; done\n'
                f'PYTHONPATH="{stub}" exec "{sys.executable}" "$@"\n')
    py.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    py.chmod(0o755)
    return hermes


def _run(tmp_path: Path, hermes: Path, monkeypatch, script: Path | None = None):
    C = _load()
    env = {k: v for k, v in os.environ.items() if not k.startswith("COV_CORE_")}
    C.configure(tmp_path / "vault", data=tmp_path / "data", hermes=hermes, env=env)
    if script is not None:
        monkeypatch.setattr(C, "_REDACTION", script)
    return C.run(["redaction-source"])


def test_a_known_hermes_is_reported_as_info(tmp_path, monkeypatch):
    found = _run(tmp_path, _gateway(tmp_path, _stub_hermes(tmp_path, _V021_PATTERNS)), monkeypatch)
    assert [(lvl, area) for lvl, area, _ in found] == [("INFO", "redaction-source")], found
    assert "tools.cronjob_prompt_scan" in found[0][2] and "v0.21.3" in found[0][2]


def test_the_builtin_fallback_fails(tmp_path, monkeypatch):
    """The negative fixture: no Hermes module provides the patterns, so selectors use the copy."""
    found = _run(tmp_path, _gateway(tmp_path, _stub_hermes(tmp_path, None)), monkeypatch)
    assert [(lvl, area) for lvl, area, _ in found] == [("FAIL", "redaction-source")], found
    assert "built-in copy" in found[0][2] and "re-selected every run" in found[0][2]


def test_a_hermes_with_changed_patterns_warns(tmp_path, monkeypatch):
    changed = _V021_PATTERNS.replace("do\\s+not\\s+tell", "never\\s+tell")
    assert changed != _V021_PATTERNS
    found = _run(tmp_path, _gateway(tmp_path, _stub_hermes(tmp_path, changed)), monkeypatch)
    assert [(lvl, area) for lvl, area, _ in found] == [("WARN", "redaction-source")], found
    assert "KNOWN_HERMES" in found[0][2] and "did not reach a verdict" not in found[0][2]


def test_no_gateway_interpreter_is_undetectable(tmp_path, monkeypatch):
    """Host side (doctor, post-deploy step 9) there is no baked venv: WARN, never a pass."""
    found = _run(tmp_path, tmp_path / "no-baked-image", monkeypatch)
    assert [(lvl, area) for lvl, area, _ in found] == [("WARN", "redaction-source")], found
    assert "undetectable, not a pass" in found[0][2]


def test_an_unstaged_script_is_undetectable(tmp_path, monkeypatch):
    found = _run(tmp_path, _gateway(tmp_path, None), monkeypatch, script=tmp_path / "absent.py")
    assert [(lvl, area) for lvl, area, _ in found] == [("WARN", "redaction-source")], found
    assert "Restage the cron scripts" in found[0][2]


def test_a_crash_without_a_verdict_is_undetectable(tmp_path, monkeypatch):
    hermes = _gateway(tmp_path, None, body='echo "Traceback: boom" >&2\nexit 1\n')
    found = _run(tmp_path, hermes, monkeypatch)
    assert [(lvl, area) for lvl, area, _ in found] == [("WARN", "redaction-source")], found
    assert "exit 1: Traceback: boom" in found[0][2]


def test_a_verdict_with_the_wrong_status_is_not_trusted(tmp_path, monkeypatch):
    hermes = _gateway(tmp_path, None, body='printf "HERMES\\tlooks fine\\n"\nexit 12\n')
    found = _run(tmp_path, hermes, monkeypatch)
    assert [(lvl, area) for lvl, area, _ in found] == [("WARN", "redaction-source")], found


def test_a_timeout_is_undetectable(tmp_path, monkeypatch):
    C = _load()
    hermes = _gateway(tmp_path, None)
    C.configure(tmp_path / "vault", data=tmp_path / "data", hermes=hermes, env=dict(os.environ))

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired("python", C._REDACTION_TIMEOUT)

    monkeypatch.setattr(C.subprocess, "run", slow)
    found = C.run(["redaction-source"])
    assert [(lvl, area) for lvl, area, _ in found] == [("WARN", "redaction-source")], found
    assert "timed out" in found[0][2]


def test_an_unrunnable_interpreter_is_undetectable(tmp_path, monkeypatch):
    C = _load()
    hermes = _gateway(tmp_path, None)
    C.configure(tmp_path / "vault", data=tmp_path / "data", hermes=hermes, env=dict(os.environ))

    def broken(*_a, **_k):
        raise OSError("exec format error")

    monkeypatch.setattr(C.subprocess, "run", broken)
    found = C.run(["redaction-source"])
    assert [(lvl, area) for lvl, area, _ in found] == [("WARN", "redaction-source")], found
    assert "exec format error" in found[0][2]


def test_the_verdict_is_the_last_output_line(tmp_path, monkeypatch):
    """Anything Hermes prints on import comes before the verdict; the last line is the verdict."""
    hermes = _gateway(tmp_path, None, body='printf "a warning from an import\\nFALLBACK\\tno Hermes\\n"\nexit 12\n')
    found = _run(tmp_path, hermes, monkeypatch)
    assert [(lvl, area) for lvl, area, _ in found] == [("FAIL", "redaction-source")], found


def test_a_crash_reports_the_last_stderr_line(tmp_path, monkeypatch):
    hermes = _gateway(tmp_path, None, body='printf "Traceback\\nValueError: last\\n" >&2\nexit 1\n')
    found = _run(tmp_path, hermes, monkeypatch)
    assert "exit 1: ValueError: last" in found[0][2], found
