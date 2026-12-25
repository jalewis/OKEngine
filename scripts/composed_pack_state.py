"""Ownership manifests and drift checks for install-domain composed packs (#270)."""
from __future__ import annotations

import hashlib
import ast
import json
from json import JSONDecodeError
import re
from pathlib import Path

import yaml

# Cosmic Ray's ExceptionReplacer cannot mutate an Attribute inside a tuple-valued except clause
# (an incompetent run fails the mutation gate). Bind the exception classes to Names instead.
YamlError = yaml.YAMLError
JsonDecodeError = json.JSONDecodeError


def _hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _json_hash(value) -> str:
    return _hash_bytes(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _job_contract(value: dict) -> dict:
    # `enabled` is an instance-local operator switch, not an upstream ownership field. A refresh
    # must not turn on a deliberately disabled feed lane, and validation must not call that drift.
    return {key: item for key, item in value.items() if key != "enabled"}


def _safe_name(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "-", value).strip("-") or "pack"


def manifest_path(host: Path, name: str) -> Path:
    return host / ".okengine" / "installed-domains" / f"{_safe_name(name)}.json"


def load(host: Path, name: str) -> dict:
    path = manifest_path(host, name)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, JSONDecodeError):
        return {}


def source_manifest(pack: Path, shape: str) -> dict:
    meta = yaml.safe_load((pack / "pack.yaml").read_text(encoding="utf-8")) or {}
    name = str(meta.get("name") or pack.name)
    all_scripts = {}
    scripts_dir = pack / "crons" / "scripts"
    if scripts_dir.is_dir():
        all_scripts = {path.name: _hash_bytes(path.read_bytes())
                       for path in sorted(scripts_dir.glob("*.py"))}  # glob-ok: flat runtime script directory
    jobs = {}
    cron_path = pack / "crons" / "domain-crons.json"
    if cron_path.is_file():
        raw = json.loads(cron_path.read_text(encoding="utf-8"))
        rows = raw.get("jobs", []) if isinstance(raw, dict) else raw
        eligible = [row for row in rows if isinstance(row, dict) and
                    str(row.get("name") or "").startswith(f"{name}-")]
        jobs = {str(row.get("name")): _json_hash(_job_contract(row)) for row in eligible}
        entrypoints = {Path(str(row.get("script"))).name for row in eligible if row.get("script")}
    else:
        entrypoints = set()
    # Local modules imported by an entrypoint are support code in the deployment's flat script
    # namespace. They may be shared by several packs, so record them but never claim exclusive
    # refresh ownership.
    support, pending = set(), list(entrypoints)
    while pending:
        current = pending.pop()
        path = scripts_dir / current
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        modules = {node.module.split(".")[0] for node in ast.walk(tree)
                   if isinstance(node, ast.ImportFrom) and node.module}
        modules |= {alias.name.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, ast.Import) for alias in node.names}
        for module in modules:
            candidate = f"{module}.py"
            if candidate in all_scripts and candidate not in entrypoints and candidate not in support:
                support.add(candidate); pending.append(candidate)
    scripts = {name: digest for name, digest in all_scripts.items() if name in entrypoints}
    try:
        schema = yaml.safe_load((pack / "schema.yaml").read_text(encoding="utf-8")) or {}
    except OSError:
        schema = {}
    owned = [str(value) for value in ((meta.get("owns") or {}).get("namespaces") or [])]
    partitioning = ((schema.get("partitioning") or {}).get("namespaces") or {})
    permissions = ((schema.get("permissions") or {}).get("namespaces") or {})
    tiers = ((schema.get("tier") or {}).get("namespaces") or {})
    namespace_contracts = {
        ns: {"partitioning": partitioning.get(ns) or {"strategy": "flat"},
             "permissions": permissions.get(ns), "tier": tiers.get(ns)}
        for ns in owned
    }
    manifest = {"manifest_version": 2, "pack": name, "pack_version": str(meta.get("version") or ""),
                "shape": shape, "lane_scripts": scripts, "cron_jobs": jobs,
                "shared_support_scripts": {name: all_scripts[name] for name in sorted(support)},
                "owned_namespaces": namespace_contracts,
                "scope": "deployable-runtime-assets"}
    chat = chat_capabilities(pack)
    if chat:  # recorded only when declared, so no other pack's manifest changes (okengine#991)
        manifest["chat_capabilities"] = chat
    types = owned_types(pack, shape, meta)
    if types:  # recorded only when there are some, so a subtree guest's manifest is unchanged
        manifest["owned_types"] = types
    return manifest


def owned_types(pack: Path, shape: str, meta: dict | None = None) -> list[str]:
    """The types a taxonomy guest both claims (`pack.yaml owns.types`) and merges into the host's
    schema.yaml (its subdomain/host-schema-additions.yaml `types`, the file `merge_types` reads).

    `framework validate` on the host counts these as the guest's, not the host's (okengine#1087).
    Before this was recorded the only evidence was a per-type `owner:`, which install-domain copies
    but never writes, so a guest that did not author one had its types reported as the host's.

    Both halves are needed. An addition the guest does not claim is there only to match a host
    contract (`host wins`), so recording it would report a double claim that is not one; a type the
    guest claims but does not merge never reaches the host. A subtree guest's types live in its own
    wiki/<slug>/schema.yaml, never the host's root schema, so it records none. An unreadable
    additions file records none; the install itself fails on it."""
    if shape != "taxonomy":
        return []
    if meta is None:
        try:
            meta = yaml.safe_load((pack / "pack.yaml").read_text(encoding="utf-8")) or {}
        except (OSError, YamlError):
            meta = {}
    claimed = (meta.get("owns") or {}).get("types") if isinstance(meta, dict) else None
    claimed = {str(t) for t in claimed} if isinstance(claimed, list) else set()
    try:
        additions = yaml.safe_load((pack / "subdomain" / "host-schema-additions.yaml")
                                   .read_text(encoding="utf-8"))
    except (OSError, YamlError):
        return []
    types = additions.get("types") if isinstance(additions, dict) else None
    merged = {str(name) for name in types} if isinstance(types, dict) else set()
    return sorted(claimed & merged)


def chat_capabilities(pack: Path) -> dict:
    """The `chat:*` capabilities each of the pack's policy files declares, by pack-relative path.

    These are the files `policy_plane.discover_documents` composes when the pack IS the deployment.
    Installed into a host by install-domain, none of them is composed. An unparseable file
    declares nothing here; the policy-plane check FAILs it where it is composed."""
    files = [pack / "policy.yaml", pack / ".okengine" / "policy.yaml",
             *sorted((pack / "extensions").glob("*/policy.yaml"))]  # glob-ok: flat pack directory
    found = {}
    for path in files:
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, YamlError):
            continue
        capabilities = document.get("capabilities") if isinstance(document, dict) else None
        if not isinstance(capabilities, dict):
            continue
        actors = sorted(str(actor) for actor in capabilities if str(actor).startswith("chat:"))
        if actors:
            found[path.relative_to(pack).as_posix()] = actors
    return found


# Manifest fields that describe what the source declares rather than a runtime artifact. They follow
# the source on every install, while the accepted runtime hashes wait for --refresh.
DECLARATION_KEYS = ("chat_capabilities", "owned_types")


def with_chat_record(accepted: dict, incoming: dict) -> dict:
    """`accepted` with its declarations (DECLARATION_KEYS) replaced by `incoming`'s, and nothing
    else changed.

    install-domain keeps a manifest's last accepted runtime hashes until --refresh accepts the
    pack update. The chat declaration is not a runtime artifact (a guest's policy files are never
    installed), so it follows the source on every install (okengine#993). So does `owned_types`:
    a plain re-install merges a new addition type, so the record must name it (okengine#1087)."""
    merged = {key: value for key, value in accepted.items() if key not in DECLARATION_KEYS}
    for key in DECLARATION_KEYS:
        if key in incoming:
            merged[key] = incoming[key]
    return merged


def guest_chat_warning(manifest: dict) -> str | None:
    """Why an installed guest's declared chat capability does nothing in this host, or None."""
    declared = manifest.get("chat_capabilities")
    if not isinstance(declared, dict) or not declared:
        return None
    where = "; ".join(f"{path} declares {', '.join(map(str, actors))}"
                      for path, actors in declared.items())
    if manifest.get("shape") == "subtree":
        reach = ("its pages live under its wiki/<slug>/ subtree, which the host's chat scope "
                 "(entities/**, concepts/** by default) does not reach, so Chat cannot write them")
    else:
        reach = ("its types are merged into the host schema, so Chat writes them only where the "
                 "host's own chat capability allows (entities/**, concepts/** by default)")
    return (f"{manifest.get('pack')}: {where}, which is never composed in this host: the host "
            f"composes only its own policy files. {reach}. To change what Chat may write here, "
            "declare it in the host's policy.yaml (okengine#991).")


def guest_chat_warnings(host: Path) -> list[str]:
    """`guest_chat_warning` for every installed guest's manifest. An unreadable manifest is left
    to `all_installed_drift`, which reports it."""
    base = host / ".okengine" / "installed-domains"
    warnings = []
    for path in sorted(base.glob("*.json")) if base.is_dir() else []:  # glob-ok: flat manifest directory
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, JsonDecodeError):
            continue
        warning = guest_chat_warning(manifest) if isinstance(manifest, dict) else None
        if warning:
            warnings.append(warning)
    return warnings


def write(host: Path, manifest: dict) -> bool:
    path = manifest_path(host, str(manifest["pack"]))
    content = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    return True


def installed_drift(host: Path, manifest: dict) -> list[str]:
    """Compare installed, deployable host assets with their last accepted pack snapshot."""
    drift = []
    scripts, jobs_recorded = manifest.get("lane_scripts") or {}, manifest.get("cron_jobs") or {}
    if not isinstance(scripts, dict) or not isinstance(jobs_recorded, dict):
        return [f"{manifest.get('pack')}: malformed ownership manifest (lane_scripts and "
                f"cron_jobs must be mappings), so its drift cannot be checked"]
    for name, expected in scripts.items():
        path = host / "crons" / "scripts" / name
        if not path.is_file():
            drift.append(f"{manifest.get('pack')}: missing crons/scripts/{name}")
        elif _hash_bytes(path.read_bytes()) != expected:
            drift.append(f"{manifest.get('pack')}: modified crons/scripts/{name}")
    cron_path = host / "crons" / "domain-crons.json"
    try:
        raw = json.loads(cron_path.read_text(encoding="utf-8"))
        rows = raw.get("jobs", []) if isinstance(raw, dict) else raw
        jobs = {str(row.get("name")): row for row in rows
                if isinstance(row, dict) and row.get("name")}
    except (OSError, JSONDecodeError):
        jobs = {}
    for name, expected in jobs_recorded.items():
        if name not in jobs:
            drift.append(f"{manifest.get('pack')}: missing cron job {name}")
        elif _json_hash(_job_contract(jobs[name])) != expected:
            drift.append(f"{manifest.get('pack')}: modified cron job {name}")
    return drift


def _recorded_lanes(host: Path) -> dict[str, set[str]]:
    """Each readable ownership manifest's pack name and the cron jobs it records. An unreadable
    manifest is left to `all_installed_drift`, which reports it."""
    base = host / ".okengine" / "installed-domains"
    recorded: dict[str, set[str]] = {}
    for path in sorted(base.glob("*.json")) if base.is_dir() else []:  # glob-ok: flat manifest directory
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, JsonDecodeError):
            continue
        if not isinstance(manifest, dict):
            continue
        jobs = manifest.get("cron_jobs")
        recorded[str(manifest.get("pack") or path.stem)] = (
            {str(name) for name in jobs} if isinstance(jobs, dict) else set())
    return recorded


def unattributed_lanes(host: Path) -> tuple[list[str], str | None]:
    """Composed cron lanes that no ownership manifest records, and why the check could not run.

    `all_installed_drift` walks the manifests on disk, so a member composed without one (before
    #270, or by hand) contributes nothing to walk and the host reads as verified while its lanes
    run unchecked code (okengine#811). This walks the host's lanes instead. install-domain
    composes only `<guest>-` prefixed jobs, so a lane is the host's own when it carries the host's
    prefix, a recorded guest's when a manifest names it, and otherwise:

    - prefixed by a manifested pack but missing from its manifest: a plain re-install appended
      it and kept the accepted snapshot, so its drift is not checked;
    - carrying the host's family prefix (`okpack-` for `okpack-x`) but no manifested pack's: a
      composed member with no manifest at all.

    A job with neither prefix is the host's own: a pack may name its lanes freely (a deployed
    pack ships `actor-diagnostic-*`), and install-domain never composes one. So is a job under a
    prefix the host declares in `owns.lane_prefixes`: lanes folded in from a retired pack keep its
    name (a market pack runs its retired security pack's `okpack-sec-*`, okengine#1032).
    The second value is a reason when the host's lanes cannot be told apart, never a pass."""
    try:
        meta = yaml.safe_load((host / "pack.yaml").read_text(encoding="utf-8"))
    except (OSError, YamlError):
        meta = None
    name = str(meta.get("name") or "") if isinstance(meta, dict) else ""
    owns = meta.get("owns") if isinstance(meta, dict) else None
    declared = owns.get("lane_prefixes") if isinstance(owns, dict) else None
    own_prefixes = [f"{name}-"] + ([f"{str(prefix)}-" for prefix in declared]
                                   if isinstance(declared, list) else [])
    cron_path = host / "crons" / "domain-crons.json"
    if not cron_path.is_file():
        return [], None
    try:
        raw = json.loads(cron_path.read_text(encoding="utf-8"))
    except (OSError, JsonDecodeError):
        return [], "crons/domain-crons.json does not parse, so its lanes cannot be attributed"
    rows = raw.get("jobs") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return [], "crons/domain-crons.json holds no job list, so its lanes cannot be attributed"
    jobs = [str(row["name"]) for row in rows if isinstance(row, dict) and row.get("name")]
    if not name:
        return [], (f"pack.yaml names no pack, so this host's {len(jobs)} lane(s) cannot be told "
                    "from a composed member's") if jobs else None
    recorded = _recorded_lanes(host)
    covered = set().union(*recorded.values()) if recorded else set()
    family = name.partition("-")[0] + "-" if "-" in name else None
    unrecorded: dict[str, list[str]] = {}
    unmanifested, unclassified = [], []
    for job in jobs:
        if job in covered:
            continue
        owners = [pack for pack in recorded if job.startswith(f"{pack}-")]
        if owners:
            unrecorded.setdefault(max(owners, key=len), []).append(job)
        elif job.startswith(tuple(own_prefixes)):
            continue
        elif family is None:
            unclassified.append(job)
        elif job.startswith(family):
            unmanifested.append(job)
    findings = [f"{pack}: lane(s) {sorted(lanes)} are not in its ownership manifest, so drift in "
                f"them is never checked; accept them with framework install-domain <host> "
                f"<{pack}> --refresh --apply (okengine#811)"
                for pack, lanes in sorted(unrecorded.items())]
    if unmanifested:
        findings.append(
            f"{len(unmanifested)} composed lane(s) belong to a pack with no ownership manifest: "
            f"{sorted(unmanifested)}. Their scripts and job definitions are never checked for "
            f"drift; record the owning pack (the lane's name prefix) with framework "
            f"install-domain <host> <pack> --refresh --apply, or, if this pack owns them, "
            f"declare the prefix in pack.yaml owns.lane_prefixes (okengine#811)")
    if unclassified:
        return findings, (f"pack name {name!r} has no family prefix (the part before its first "
                          f"'-'), so {len(unclassified)} lane(s) it does not prefix cannot be told "
                          f"from a composed member's: {sorted(unclassified)}")
    return findings, None


def all_installed_drift(host: Path) -> list[str]:
    base = host / ".okengine" / "installed-domains"
    drift = []
    for path in sorted(base.glob("*.json")) if base.is_dir() else []:  # glob-ok: flat manifest directory
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, JSONDecodeError):
            drift.append(f"invalid installed-domain manifest: {path.name}")
            continue
        if not isinstance(manifest, dict):
            drift.append(f"invalid installed-domain manifest: {path.name}")
            continue
        drift.extend(installed_drift(host, manifest))
    return drift
