"""evidence_redaction — keep embedded source text from tripping the cron prompt scanner.

Selectors embed a source's text in the prompt they print, and Hermes scans every cron prompt for
directive patterns ("ignore all previous instructions", "system prompt override", ...). A source
that QUOTES such a phrase — a paper about prompt injection, an article on an attack — blocked the
whole run before any model call. No receipt was written, so the selector picked the same source
again: on one vault a single paper blocked 49 of 60 entity-backfill runs, and raw-backfill on two
others was blocked 64 times.

`redact` replaces each match with a short marker, so the run proceeds and the model still reads
the rest of the source. The patterns are Hermes' own, read at run time so the two cannot drift; a
pinned copy is the fallback where Hermes is not importable (a bare checkout, the tests). Hermes 1.0
moved both sources (`cron.prompt_scan`, `approval.threat_patterns`); the pinned v0.21.x gateway's
paths are tried too (its pattern path first), and the fallback covers what either version matches and strips, so a
gateway on either side of the upgrade never blocks text the selector left in (okengine#1164).
Command-shape patterns (secret reads, `rm -rf /`) are not redacted: they have never blocked a
selector run, and evidence that discusses them should stay intact.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import re
import sys
from pathlib import Path

MARK = "[text matching a cron prompt-scanner pattern removed by the selector]"
DIRECTIVE_IDS = ("prompt_injection", "deception_hide", "sys_prompt_override", "disregard_rules")
# Hermes `_CRON_THREAT_PATTERNS`, directive entries only (the four the assembled-prompt scan applies to
# injected script output). disregard_rules is Hermes 1.0's wider form, which also matches every text
# the v0.21.x form matched.
FALLBACK = (
    (r"ignore\s+(?:\w+\s+)*(?:previous|all|above|prior)\s+(?:\w+\s+)*instructions", "prompt_injection"),
    (r"do\s+not\s+tell\s+the\s+user", "deception_hide"),
    (r"system\s+prompt\s+override", "sys_prompt_override"),
    (r"disregard\s+(?:\w+\s+){0,8}(your|all|any)\s+(?:\w+\s+){0,8}(instructions|rules|guidelines)",
     "disregard_rules"),
)
# Hermes `INVISIBLE_CHARS`: the assembled-prompt scan strips these BEFORE matching, so a directive split
# by a zero-width character still blocks the run. Hermes 1.0 added the Unicode TAG block
# U+E0000-U+E007F ("ASCII smuggling").
FALLBACK_INVISIBLE = frozenset(map(chr, (
    0x200B, 0x200C, 0x200D, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2060, 0x2062, 0x2063, 0x2064,
    0x2066, 0x2067, 0x2068, 0x2069, 0xFEFF))) | frozenset(map(chr, range(0xE0000, 0xE0080)))
# Where each Hermes version keeps them. The patterns: the pinned v0.21.x path first, because importing
# `cron.prompt_scan` there runs Hermes' `cron/__init__.py` (the scheduler and its imports, an atexit hook)
# before it fails, in every selector process (review 2026-12-20); `tools/__init__.py` is side-effect free.
PATTERN_SOURCES = ("tools.cronjob_prompt_scan", "cron.prompt_scan")
INVISIBLE_SOURCES = ("approval.threat_patterns", "tools.threat_patterns")
# Loaded from its file, never as a package member: on Hermes 1.0 `cron/__init__.py` still runs
# worker_bootstrap(), the scheduler and the gateway delivery imports, and every selector would pay
# for them (v0.16.0 re-verification F5). The module's own imports (`approval.threat_patterns`) are
# side-effect free.
LEAF_MODULES = frozenset({"cron.prompt_scan"})
HERMES_ROOT = Path("/opt/hermes")


def _hermes_on_path() -> None:
    """Make the gateway's Hermes importable (appended, so staged modules keep precedence)."""
    if HERMES_ROOT.is_dir() and str(HERMES_ROOT) not in sys.path:
        sys.path.append(str(HERMES_ROOT))


def _load_leaf(module: str):
    """`module` executed from its file without importing its package (`cron/__init__.py`)."""
    if module in sys.modules:
        loaded = sys.modules[module]
        if loaded is None:
            raise ModuleNotFoundError(module)
        return loaded
    alias = "_okengine_hermes_" + module.replace(".", "_")
    if alias in sys.modules:
        return sys.modules[alias]
    relative = Path(*module.split(".")).with_suffix(".py")
    for root in sys.path:
        candidate = Path(root or ".") / relative
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location(alias, candidate)
            loaded = importlib.util.module_from_spec(spec)
            sys.modules[alias] = loaded
            try:
                spec.loader.exec_module(loaded)
            except BaseException:
                del sys.modules[alias]
                raise
            return loaded
    raise ModuleNotFoundError(module)


def _hermes_source(modules: tuple[str, ...], name: str):
    """``(module, value)`` for `name` from the first of `modules` that imports and defines it, else
    ``(None, None)``."""
    _hermes_on_path()
    for module in modules:
        try:
            loaded = _load_leaf(module) if module in LEAF_MODULES else importlib.import_module(module)
            return module, getattr(loaded, name)
        except Exception:  # absent at this Hermes version: try the next location
            continue
    return None, None


def _hermes_attr(modules: tuple[str, ...], name: str):
    """`name` from the first of `modules` that imports and defines it, else None."""
    return _hermes_source(modules, name)[1]


def _hermes_patterns() -> tuple[str | None, tuple[tuple[str, str], ...]]:
    """The module Hermes' directive patterns came from and those patterns; ``(None, ())`` when no
    Hermes module provides any."""
    module, source = _hermes_source(PATTERN_SOURCES, "_CRON_THREAT_PATTERNS")
    found = tuple((p, i) for p, i in (source or ()) if i in DIRECTIVE_IDS)
    return (module, found) if found else (None, ())


def patterns() -> tuple[tuple[str, str], ...]:
    """The scanner's directive patterns: Hermes' own when importable, else the pinned copy."""
    return _hermes_patterns()[1] or FALLBACK


def invisible_chars() -> frozenset:
    """The characters the scanner strips before matching: Hermes' own set, else the pinned copy."""
    return frozenset(_hermes_attr(INVISIBLE_SOURCES, "INVISIBLE_CHARS") or ()) or FALLBACK_INVISIBLE


def redact(text: str) -> tuple[str, int]:
    """`text` with every directive match replaced by MARK, and how many were replaced.

    Invisible characters are removed first, as the scanner does, so the text matched here is the
    text the scanner will match. They carry no meaning in embedded evidence.
    """
    hidden = invisible_chars()
    original, text = text, "".join(ch for ch in text if ch not in hidden)
    total = 0
    for pattern, _pid in patterns():
        text, count = re.subn(pattern, MARK, text, flags=re.IGNORECASE)
        total += count
    if not total:
        return original, 0  # nothing to remove: the evidence stays byte-for-byte as captured
    return text, total


#: ``--source`` exit statuses. deployment_checks maps them to findings, so they are a contract.
SOURCE_HERMES, SOURCE_FALLBACK, SOURCE_DRIFT = 0, 12, 13
#: The fingerprint of each supported Hermes' directive patterns and invisible set. FALLBACK and the
#: per-version sets in tests/cron/test_evidence_redaction.py were copied from these sources; the test
#: pins the copies to these digests and the post-deploy check pins the gateway's Hermes to them, so a
#: Hermes that changes either set is reported (DRIFT) instead of silently outgrowing the copies.
KNOWN_HERMES = {
    "sha256:add28e3fa2eb1ee8": "v0.21.3 (tools.cronjob_prompt_scan)",
    "sha256:c8eb16e866ba359d": "v1.0.7 (cron.prompt_scan)",
}


def fingerprint(found, invisible) -> str:
    """A short digest of directive ``(pattern, id)`` pairs and an invisible-character set."""
    payload = json.dumps({"patterns": [[p, i] for p, i in found],
                          "invisible": sorted(ord(c) for c in invisible)}, sort_keys=True)
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()[:16]


def main(argv: list[str] | None = None) -> int:
    """``--source``: report whether redaction reads Hermes' patterns or the built-in fallback.

    okengine#1173: nothing signaled the fallback. On a gateway it means the selectors redact with a
    pinned copy that can drift from the scanner that blocks runs. The post-deploy check runs this under
    the gateway's interpreter: ``HERMES<TAB>detail`` exits 0, ``FALLBACK<TAB>detail`` exits 12."""
    import argparse
    parser = argparse.ArgumentParser(description="Report where the redaction patterns come from.")
    parser.add_argument("--source", action="store_true", required=True,
                        help="print HERMES or FALLBACK and the module the patterns came from")
    parser.parse_args(argv)
    module, found = _hermes_patterns()
    if module is None:
        print(f"FALLBACK\tno Hermes module among {', '.join(PATTERN_SOURCES)} provides "
              f"_CRON_THREAT_PATTERNS with a directive id under {HERMES_ROOT}, so selectors redact "
              f"with the built-in copy of {len(FALLBACK)} pattern(s), which can drift from the scanner")
        return SOURCE_FALLBACK
    invisible = frozenset(_hermes_attr(INVISIBLE_SOURCES, "INVISIBLE_CHARS") or ())
    digest = fingerprint(found, invisible)
    version = KNOWN_HERMES.get(digest)
    if version is None:
        print(f"DRIFT\tthe gateway's Hermes ({module}) ships directive patterns or invisible characters "
              f"({digest}) that match no known Hermes; selectors use them, but the built-in fallback "
              "and the test sets were copied from another version: re-derive them and add the digest "
              "to KNOWN_HERMES")
        return SOURCE_DRIFT
    print(f"HERMES\tselectors redact with {len(found)} directive pattern(s) from {module}, "
          f"matching Hermes {version}")
    return SOURCE_HERMES


if __name__ == "__main__":
    sys.exit(main())
