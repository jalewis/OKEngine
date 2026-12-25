#!/usr/bin/env python3
"""Discover and run pack/extension operations through the framework CLI."""
from __future__ import annotations

import argparse
import datetime as dt
import json
from json import JSONDecodeError
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml
from yaml import YAMLError

from okengine.compat import engine_root
from okengine.operations.run import TERMINAL


_NAME = re.compile(r"^[a-z][a-z0-9-]{1,79}\Z")
_RUN_ID = re.compile(r"^[A-Za-z0-9._:-]{1,160}\Z")
_LOCK = re.compile(r"^[a-z0-9][a-z0-9/_.-]{0,120}\Z")
_ARG_TYPES = {"boolean", "string", "int", "float", "page-ref", "enum"}
_EXECUTION = {"deterministic", "model", "mixed"}


def _safe_glob(value: Any, field: str, source: Path) -> list[str]:
    """A list of safe deployment-relative glob patterns (inputs/outputs). Globs (`*`, `**`) are
    allowed; absolute paths and `..` traversal are not."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise OperationsError(f"operation {field} must be a list of paths: {source}")
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        parts = Path(text).parts
        if not text or Path(text).is_absolute() or ".." in parts:
            raise OperationsError(
                f"operation {field} entry must be a safe deployment-relative path: {item!r} ({source})")
        out.append(text)
    return out


class OperationsError(ValueError):
    pass


def _json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _deployment(value: str | Path) -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_dir() or not (path / "wiki").is_dir():
        raise OperationsError(f"not an OKEngine deployment: {path}")
    return path


def _safe_relative(value: Any, field: str) -> Path:
    path = Path(str(value or ""))
    if not str(path) or path.is_absolute() or ".." in path.parts:
        raise OperationsError(f"operation {field} must be a safe deployment-relative path")
    return path


def _validate(raw: Any, source: Path, deployment: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise OperationsError(f"operation manifest must be a mapping: {source}")
    if raw.get("operation_api") != 1:
        raise OperationsError(f"unsupported operation_api in {source}")
    name = str(raw.get("name") or "")
    if not _NAME.fullmatch(name):
        raise OperationsError(f"invalid operation name in {source}: {name!r}")
    owner = str(raw.get("owner") or "").strip()
    if not owner:
        raise OperationsError(f"operation owner is required: {source}")
    entrypoint = _safe_relative(raw.get("entrypoint"), "entrypoint")
    resolved = (deployment / entrypoint).resolve()
    try:
        resolved.relative_to(deployment)
    except ValueError as exc:
        raise OperationsError(f"operation entrypoint escapes deployment: {source}") from exc
    if not resolved.is_file():
        raise OperationsError(f"operation entrypoint is missing: {entrypoint}")

    # supports: plan/resume/cancel are booleans (the runner reads these to gate --dry-run/resume/cancel)
    supports = raw.get("supports") or {}
    if not isinstance(supports, dict):
        raise OperationsError(f"operation supports must be a mapping: {source}")
    for key in ("plan", "resume", "cancel"):
        if key in supports and not isinstance(supports[key], bool):
            raise OperationsError(f"operation supports.{key} must be true/false: {source}")

    # consequence classification — the runner uses these to decide plan-before-mutate + confirmation
    execution = raw.get("execution")
    if execution is not None and execution not in _EXECUTION:
        raise OperationsError(
            f"operation execution must be one of {sorted(_EXECUTION)}: {source} (got {execution!r})")
    if "mutates" in raw and not isinstance(raw["mutates"], bool):
        raise OperationsError(f"operation mutates must be true/false: {source}")

    # arguments: {name: {type, repeatable, ...}} — the CLI/API validate args against this schema
    arguments = raw.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise OperationsError(f"operation arguments must be a mapping: {source}")
    for arg, spec in arguments.items():
        if not isinstance(spec, dict):
            raise OperationsError(f"operation argument {arg!r} spec must be a mapping: {source}")
        if spec.get("type") is not None and spec["type"] not in _ARG_TYPES:
            raise OperationsError(
                f"operation argument {arg!r} has unknown type {spec['type']!r} "
                f"(allowed: {sorted(_ARG_TYPES)}): {source}")
        if "repeatable" in spec and not isinstance(spec["repeatable"], bool):
            raise OperationsError(f"operation argument {arg!r} repeatable must be true/false: {source}")
        _validate_scope_rules(arg, spec, arguments, source)

    # locks: durable resource identifiers the runner must acquire before mutating (#402)
    locks = raw.get("locks") or []
    if not isinstance(locks, list):
        raise OperationsError(f"operation locks must be a list: {source}")
    for lock in locks:
        if not isinstance(lock, str) or not _LOCK.fullmatch(lock):
            raise OperationsError(f"operation lock resource invalid: {lock!r} ({source})")

    # inputs/outputs: safe deployment-relative globs — inputs feed the engine snapshot digest (#402),
    # outputs are validated to exist before a run may report `succeeded`.
    inputs = _safe_glob(raw.get("inputs"), "inputs", source)
    outputs = _safe_glob(raw.get("outputs"), "outputs", source)

    # permissions.capability: the authorization the runner checks before starting
    permissions = raw.get("permissions") or {}
    if not isinstance(permissions, dict):
        raise OperationsError(f"operation permissions must be a mapping: {source}")
    capability = permissions.get("capability")
    if capability is not None and (not isinstance(capability, str) or not capability.strip()):
        raise OperationsError(f"operation permissions.capability must be a non-empty string: {source}")

    # receipt_schema: optional safe-relative path (shape-checked; existence is a runtime concern)
    if raw.get("receipt_schema") is not None:
        _safe_relative(raw["receipt_schema"], "receipt_schema")

    # timeout: optional positive seconds
    timeout = raw.get("timeout")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                or not 0 < timeout < math.inf):
        raise OperationsError(f"operation timeout must be a positive number of seconds: {source}")

    return {**raw, "name": name, "owner": owner, "entrypoint": entrypoint.as_posix(),
            "inputs": inputs, "outputs": outputs, "locks": list(locks),
            "manifest_path": source.relative_to(deployment).as_posix()}


def _validate_scope_rules(arg: str, spec: dict[str, Any], arguments: dict[str, Any],
                         source: Path) -> None:
    """`required_unless` names declared alternatives that satisfy a required argument;
    `resume_default` marks a boolean the resume command supplies when no scope is given."""
    if "required_unless" in spec:
        alternatives = spec["required_unless"]
        if not isinstance(alternatives, list):
            raise OperationsError(
                f"operation argument {arg!r} required_unless must be a list: {source}")
        for alternative in alternatives:
            if alternative == arg:
                raise OperationsError(
                    f"operation argument {arg!r} required_unless cannot name itself: {source}")
            if not isinstance(alternative, str) or alternative not in arguments:
                raise OperationsError(
                    f"operation argument {arg!r} required_unless names undeclared argument "
                    f"{alternative!r}: {source}")
    if "resume_default" in spec:
        if not isinstance(spec["resume_default"], bool):
            raise OperationsError(
                f"operation argument {arg!r} resume_default must be true/false: {source}")
        if spec["resume_default"] and spec.get("type") != "boolean":
            raise OperationsError(
                f"operation argument {arg!r} resume_default requires type boolean: {source}")


def _scope_rules(manifest: dict[str, Any]) -> tuple[dict[str, list[str]], list[str], bool]:
    """The manifest's (required_unless, resume_default arguments, inferred-from-legacy-shape).

    Compatibility for one release (okengine#1119): a manifest that declares neither field but has
    exactly one required boolean and a repeatable page-ref selector keeps the behavior the engine
    used to grant one operation by name: a selection satisfies the boolean, and resume supplies it.
    Callers warn when the inference decides an outcome; the inference is removed next release.
    """
    schema = {name: spec for name, spec in (manifest.get("arguments") or {}).items()
              if isinstance(spec, dict)}
    declared = any("required_unless" in spec or "resume_default" in spec
                   for spec in schema.values())
    required = [name for name, spec in schema.items()
                if spec.get("required") and spec.get("type") == "boolean"]
    selectors = [name for name, spec in schema.items()
                 if spec.get("type") == "page-ref" and spec.get("repeatable")]
    if not declared and selectors:
        match required:
            case [only]:
                return {only: selectors}, [only], True
    # Declared (or no legacy shape): the manifest's own rules, possibly none. Discovery has
    # already checked that resume_default is a bool.
    unless = {name: list(spec.get("required_unless") or []) for name, spec in schema.items()}
    return unless, [name for name, spec in schema.items() if spec.get("resume_default")], False


def _warn_inferred(manifest: dict[str, Any], argument: str, declaration: str) -> None:
    print(f"WARNING: operation {manifest['name']!r} relies on an inferred argument rule that is "
          f"deprecated and will be removed in the next release; declare `{declaration}` on "
          f"argument {argument!r} in its operation.yaml (okengine#1119)", file=sys.stderr)


def resume_arguments(manifest: dict[str, Any], arguments: list[str]) -> list[str]:
    """Prefix each declared `resume_default` boolean the resumed call does not already scope."""
    unless, defaults, inferred = _scope_rules(manifest)
    given = {token.partition("=")[0].removeprefix("--") for token in arguments
             if token.startswith("--")}
    inserted = [name for name in defaults
                if name not in given and not given.intersection(unless.get(name, []))]
    for name in inserted if inferred else []:
        _warn_inferred(manifest, name, "resume_default: true")
    return [*(f"--{name}" for name in inserted), *arguments]


def discover(deployment: Path) -> dict[str, dict[str, Any]]:
    candidates = []
    for base in (deployment / "operations", deployment / ".okengine/operations"):
        if base.is_dir():
            candidates.extend(base.glob("*/operation.yaml"))  # glob-ok: operation/name/manifest contract
    operations: dict[str, dict[str, Any]] = {}
    for source in sorted(set(candidates)):
        try:
            raw = yaml.safe_load(source.read_text(encoding="utf-8"))
        except (OSError, YAMLError) as exc:
            raise OperationsError(f"cannot read operation manifest {source}: {exc}") from exc
        manifest = _validate(raw, source, deployment)
        previous = operations.get(manifest["name"])
        if previous:
            comparable = {key: value for key, value in manifest.items() if key != "manifest_path"}
            prior = {key: value for key, value in previous.items() if key != "manifest_path"}
            if comparable != prior:
                raise OperationsError(
                    f"operation name collision: {manifest['name']} ({previous['manifest_path']} vs "
                    f"{manifest['manifest_path']})")
            # The deployed effective registry is preferred to the source copy.
            if manifest["manifest_path"].startswith(".okengine/"):
                operations[manifest["name"]] = manifest
        else:
            operations[manifest["name"]] = manifest
    return operations


def _operation(deployment: Path, name: str) -> dict[str, Any]:
    manifest = discover(deployment).get(name)
    if manifest is None:
        raise OperationsError(f"operation not found: {name}")
    return manifest


def validate_arguments(manifest: dict[str, Any], arguments: list[str]) -> None:
    # argparse accepts unique long-option prefixes, including with inline values.
    for token in arguments:
        flag = token.partition("=")[0]
        if "\0" in token or (flag.startswith("--") and any(
                owned.startswith(flag) for owned in ("--target-vault", "--dry-run", "--resume"))):
            raise OperationsError("invalid or engine-owned operation argument")
    if "arguments" not in manifest:
        return
    schema = manifest["arguments"] or {}
    seen = set()
    tokens = iter(arguments)
    for token in tokens:
        flag, inline, value = token.partition("=")
        name = flag.removeprefix("--")
        if not flag.startswith("--") or name not in schema:
            raise OperationsError("undeclared operation argument")
        spec = schema[name]
        if name in seen and not spec.get("repeatable"):
            raise OperationsError(f"duplicate argument {flag}")
        seen.add(name)
        kind = spec.get("type")
        if kind == "boolean":
            if inline:
                raise OperationsError(f"{flag} takes no value")
            continue
        if not inline:
            value = next(tokens, "")
        if not value.strip() or value.startswith("--"):
            raise OperationsError(f"missing value for {flag}")
        try:
            if kind == "int":
                int(value)
            elif kind == "float" and not math.isfinite(float(value)):
                raise ValueError
            elif kind == "page-ref":
                _safe_relative(value, flag)
            elif kind == "enum" and value not in (spec.get("choices") or spec.get("values") or []):
                raise ValueError
        except ValueError as exc:
            raise OperationsError(f"invalid {kind} for {flag}") from exc
    unless, _defaults, inferred = _scope_rules(manifest)
    for name, spec in schema.items():
        if spec.get("required") and name not in seen:
            alternatives = unless.get(name, [])
            if not seen.intersection(alternatives):
                raise OperationsError(f"missing required argument --{name}")
            if inferred:
                _warn_inferred(manifest, name, f"required_unless: [{', '.join(alternatives)}]")


def operation_command(deployment: Path, manifest: dict[str, Any], arguments: list[str],
                      *, plan: bool = False, source: str = "cli",
                      resume_id: str | None = None) -> tuple[list[str], dict[str, str]]:
    """Build the one governed command used by CLI, API, Cockpit, and schedulers."""
    supports = manifest.get("supports") or {}
    if plan and not supports.get("plan"):
        raise OperationsError(f"operation does not support planning: {manifest['name']}")
    validate_arguments(manifest, arguments)
    forwarded = list(arguments)
    if resume_id is not None:
        forwarded.extend(["--resume", resume_id])
    if plan:
        forwarded.append("--dry-run")
    command = [sys.executable, str(deployment / manifest["entrypoint"]),
               "--target-vault", str(deployment), *forwarded]
    env = os.environ.copy()
    env.update({"WIKI_PATH": str(deployment), "OKENGINE_ROOT": str(engine_root()),
                "OKENGINE_OPERATION_NAME": manifest["name"],
                "OKENGINE_OPERATION_OWNER": manifest["owner"],
                "OKENGINE_OPERATION_SOURCE": source})
    return command, env


def result_from_output(output: str) -> dict[str, Any] | None:
    for line in reversed(output.splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _find_receipt(deployment: Path, run_id: str) -> tuple[Path, dict[str, Any]]:
    if not _RUN_ID.fullmatch(run_id):
        raise OperationsError("invalid run id")
    base = deployment / ".okengine/operations/runs"
    # glob-ok: receipt namespace is operation/run.json by contract
    matches = list(base.glob(f"*/{run_id}.json")) if base.is_dir() else []
    if len(matches) != 1:
        raise OperationsError("operation receipt not found" if not matches else "ambiguous run id")
    try:
        receipt = json.loads(matches[0].read_text(encoding="utf-8"))
    except (OSError, JSONDecodeError) as exc:
        raise OperationsError(f"invalid operation receipt: {matches[0]}") from exc
    return matches[0], receipt


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="framework operations", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("list", "history"):
        p = sub.add_parser(command)
        p.add_argument("deployment")
        p.add_argument("--json", action="store_true")
        if command == "history":
            p.add_argument("--operation")
    inspect = sub.add_parser("inspect")
    inspect.add_argument("deployment"); inspect.add_argument("operation")
    inspect.add_argument("--json", action="store_true")
    for command in ("plan", "run"):
        p = sub.add_parser(command)
        p.add_argument("deployment"); p.add_argument("operation")
        p.add_argument("arguments", nargs=argparse.REMAINDER)
    status = sub.add_parser("status")
    status.add_argument("deployment"); status.add_argument("run_id")
    status.add_argument("--watch", action="store_true"); status.add_argument("--json", action="store_true")
    logs = sub.add_parser("logs")
    logs.add_argument("deployment"); logs.add_argument("run_id")
    logs.add_argument("--follow", action="store_true")
    resume = sub.add_parser("resume")
    resume.add_argument("deployment"); resume.add_argument("run_id")
    resume.add_argument("arguments", nargs=argparse.REMAINDER)
    cancel = sub.add_parser("cancel")
    cancel.add_argument("deployment"); cancel.add_argument("run_id")
    cancel.add_argument("--reason", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        deployment = _deployment(args.deployment)
        if args.command == "list":
            rows = [{key: manifest.get(key) for key in
                     ("name", "owner", "title", "description", "execution", "mutates", "supports")}
                    for manifest in discover(deployment).values()]
            if args.json: _json({"operations": rows})
            elif rows:
                for row in rows: print(f"{row['name']:<24} {row['owner']:<36} {row.get('title') or ''}")
            else: print("no operations discovered")
            return 0
        if args.command == "inspect":
            manifest = _operation(deployment, args.operation)
            _json(manifest) if args.json else print(yaml.safe_dump(manifest, sort_keys=False).rstrip())
            return 0
        if args.command in {"plan", "run"}:
            from okengine.operations import run as operation_run
            manifest = _operation(deployment, args.operation)
            code, result = operation_run.run(deployment, manifest, args.arguments,
                                             source="cli", dry_run=args.command == "plan")
            _json(result)
            return code
        if args.command == "history":
            base = deployment / ".okengine/operations/runs"
            rows = []
            # glob-ok: receipt namespace is operation/run.json by contract
            for path in sorted(base.glob("*/*.json"), reverse=True) if base.is_dir() else []:
                try: row = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, JSONDecodeError): continue
                if args.operation and row.get("operation") != args.operation: continue
                rows.append({key: row.get(key) for key in
                             ("run_id", "operation", "status", "started_at", "finished_at")})
            if args.json: _json({"runs": rows})
            else:
                for row in rows:
                    print(f"{row['run_id']:<24} {row['operation']:<24} {row['status']:<12} "
                          f"{row.get('finished_at') or row.get('started_at') or '—'}")
            return 0
        if args.command in {"status", "logs"}:
            while True:
                path, receipt = _find_receipt(deployment, args.run_id)
                _json(receipt)
                terminal = receipt.get("status") in TERMINAL
                if args.command == "logs":
                    events = path.with_suffix(".jsonl")
                    if events.is_file(): print(events.read_text(encoding="utf-8"), end="")
                    return 0
                if not args.watch or terminal: return 0 if receipt.get("status") != "failed" else 1
                time.sleep(2)
        if args.command == "resume":
            from okengine.operations import run as operation_run
            _path, receipt = _find_receipt(deployment, args.run_id)
            manifest = _operation(deployment, str(receipt.get("operation") or ""))
            if not (manifest.get("supports") or {}).get("resume"):
                raise OperationsError(f"operation does not support resume: {manifest['name']}")
            forwarded = resume_arguments(manifest, list(args.arguments))
            # Re-use the SAME engine-owned run id + receipt so status/history stay coherent across resume.
            code, result = operation_run.run(deployment, manifest, forwarded,
                                             source="cli", run_id=args.run_id, resume=True)
            _json(result)
            return code
        if args.command == "cancel":
            _path, receipt = _find_receipt(deployment, args.run_id)
            manifest = _operation(deployment, str(receipt.get("operation") or ""))
            if not (manifest.get("supports") or {}).get("cancel"):
                raise OperationsError(f"operation does not support cancel: {manifest['name']}")
            request = {"run_id": args.run_id, "operation": manifest["name"], "reason": args.reason,
                       "requested_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()}
            target = deployment / ".okengine/operations/cancel" / f"{args.run_id}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                prior = json.loads(target.read_text(encoding="utf-8"))
                if prior != request:
                    raise OperationsError("a different cancel request already exists")
            else:
                target.write_text(json.dumps(request, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            _json(request)
            return 0
    except (OperationsError, OSError, YAMLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
