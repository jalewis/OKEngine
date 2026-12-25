"""okengine#1087 / #1088: who owns what in a composed host.

#1087: install-domain copies a guest's addition types into the host's schema.yaml but never writes
`owner:` (and must not: it is the principal the write path enforces). Before the guest's manifest
recorded its types, a guest that did not author `owner:` itself had every type reported as the
host's, and a host that also claimed one went unnoticed: the okengine#811 double claim again.

#1088: contested types and namespaces are reported apart, and a manifest that records ownership
of something the schema no longer declares is reported instead of silently granting it.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tests"))
from test_framework_install_domain import _host, _subtree_pack, _taxonomy_pack, mod  # noqa: E402


def _sibling(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_1087", REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{name}_1087"] = module
    spec.loader.exec_module(module)
    return module


STATE = _sibling("composed_pack_state")
VALIDATE = _sibling("framework_validate")


def _rows(host: Path) -> list[tuple[str, str, str]]:
    r = VALIDATE.Report()
    VALIDATE.check_owns_covers_schema(host, r)
    return r.rows


def _warns(host: Path, check: str) -> list[str]:
    return [d for s, c, d in _rows(host) if s == "WARN" and c == check]


def _host_claims(host: Path, types=(), namespaces=()) -> None:
    pm = yaml.safe_load((host / "pack.yaml").read_text()) or {}
    owns = pm.setdefault("owns", {})
    owns["types"] = list(owns.get("types") or []) + list(types)
    if namespaces:
        owns["namespaces"] = list(owns.get("namespaces") or []) + list(namespaces)
    (host / "pack.yaml").write_text(yaml.safe_dump(pm))


def _installed(tmp_path) -> tuple[Path, Path]:
    host, pack = _host(tmp_path), _taxonomy_pack(tmp_path)
    assert mod.main([str(host), str(pack), "--apply"]) == 0
    return host, pack


# --- what the manifest records (#1087) ------------------------------------------------------


def test_a_taxonomy_guest_records_the_types_it_claims_and_merges(tmp_path):
    host, _ = _installed(tmp_path)
    assert STATE.load(host, "okpack-tax")["owned_types"] == ["intrusion-set"]


def test_an_addition_the_guest_does_not_claim_is_not_recorded(tmp_path):
    """okpack-tax lists `vendor` in its additions only to match the host contract (host wins). It
    does not claim it, so recording it would report a double claim that is not one."""
    host, _ = _installed(tmp_path)
    assert "vendor" not in STATE.load(host, "okpack-tax")["owned_types"]
    assert _warns(host, "pack.yaml owns.types vs installed domains") == []


def test_a_claimed_type_the_guest_does_not_merge_is_not_recorded(tmp_path):
    pack = _taxonomy_pack(tmp_path)
    (pack / "pack.yaml").write_text("name: okpack-tax\nowns:\n  types: [intrusion-set, only-here]\n")
    assert STATE.owned_types(pack, "taxonomy") == ["intrusion-set"]


def test_a_subtree_guest_records_no_types(tmp_path):
    pack = _subtree_pack(tmp_path)
    assert "owned_types" not in STATE.source_manifest(pack, "subtree")


def test_a_subtree_guest_records_no_types_even_when_it_ships_taxonomy_additions(tmp_path):
    """Only the taxonomy shape merges the additions file, so only it records their types."""
    pack = _taxonomy_pack(tmp_path)
    assert STATE.owned_types(pack, "taxonomy") == ["intrusion-set"]
    assert STATE.owned_types(pack, "subtree") == []


def test_an_unreadable_additions_file_or_pack_yaml_records_no_types(tmp_path):
    pack = _taxonomy_pack(tmp_path)
    (pack / "subdomain" / "host-schema-additions.yaml").write_text("types: [unclosed\n")
    assert STATE.owned_types(pack, "taxonomy") == []
    pack = _taxonomy_pack(tmp_path / "second")
    (pack / "pack.yaml").write_text("owns: [unclosed\n")
    assert STATE.owned_types(pack, "taxonomy") == []


def test_additions_without_a_types_mapping_record_no_types(tmp_path):
    pack = _taxonomy_pack(tmp_path)
    (pack / "subdomain" / "host-schema-additions.yaml").write_text("types: [a, b]\n")
    assert STATE.owned_types(pack, "taxonomy") == []


def test_a_reinstall_that_holds_the_runtime_hashes_still_records_new_owned_types(tmp_path):
    """A plain re-install merges a new addition type, so the record must name it even while the
    accepted runtime hashes wait for --refresh."""
    host, pack = _installed(tmp_path)
    before = STATE.load(host, "okpack-tax")
    jobs = json.loads((pack / "crons" / "domain-crons.json").read_text())
    jobs.append({"id": "dd", "name": "okpack-tax-second", "script": "okpack_tax_feed_fetch.py"})
    (pack / "crons" / "domain-crons.json").write_text(json.dumps(jobs))
    additions = yaml.safe_load((pack / "subdomain" / "host-schema-additions.yaml").read_text())
    additions["types"]["campaign"] = {"required": ["type", "id"]}
    (pack / "subdomain" / "host-schema-additions.yaml").write_text(yaml.safe_dump(additions))
    (pack / "pack.yaml").write_text("name: okpack-tax\nowns:\n  types: [intrusion-set, campaign]\n"
                                    "  namespaces: [tax-events, tax-register]\n")
    assert mod.main([str(host), str(pack), "--apply"]) == 0
    after = STATE.load(host, "okpack-tax")
    assert after["owned_types"] == ["campaign", "intrusion-set"]
    assert after["cron_jobs"] == before["cron_jobs"], "runtime hashes must still wait for --refresh"


# --- what the host's validate makes of it (#1087) -------------------------------------------


def test_a_guest_type_without_owner_is_accounted_for_by_the_manifest(tmp_path):
    host, _ = _installed(tmp_path)
    schema = yaml.safe_load((host / "schema.yaml").read_text())
    assert "intrusion-set" in schema["types"]
    assert "owner" not in schema["types"]["intrusion-set"], "the fixture must not author owner:"
    assert not any("'intrusion-set'" in d for d in _warns(host, "pack.yaml owns.types")), _rows(host)


def test_without_the_record_the_same_type_is_reported_as_unaccounted_for(tmp_path):
    """The canary: strip owned_types and the original warning returns, so the record is what
    accounts for the type."""
    host, _ = _installed(tmp_path)
    path = STATE.manifest_path(host, "okpack-tax")
    manifest = json.loads(path.read_text())
    del manifest["owned_types"]
    path.write_text(json.dumps(manifest))
    assert any("'intrusion-set'" in d for d in _warns(host, "pack.yaml owns.types")), _rows(host)


def test_a_host_claiming_a_recorded_guest_type_is_reported(tmp_path):
    host, _ = _installed(tmp_path)
    _host_claims(host, types=["intrusion-set"])
    warns = _warns(host, "pack.yaml owns.types vs installed domains")
    assert len(warns) == 1 and "BOTH claim: ['intrusion-set']" in warns[0], _rows(host)


# --- contested types and namespaces are reported apart (#1088) ------------------------------


def test_a_namespace_claimed_by_host_and_guest_is_reported_as_a_namespace(tmp_path):
    host, _ = _installed(tmp_path)
    _host_claims(host, namespaces=["tax-events"])
    ns = _warns(host, "pack.yaml owns.namespaces vs installed domains")
    assert len(ns) == 1 and "owns.namespaces" in ns[0] and "['tax-events']" in ns[0], _rows(host)
    assert _warns(host, "pack.yaml owns.types vs installed domains") == []


def test_a_type_and_a_namespace_sharing_a_spelling_are_reported_apart(tmp_path):
    host, _ = _installed(tmp_path)
    schema = yaml.safe_load((host / "schema.yaml").read_text())
    schema["types"]["tax-events"] = {"required": ["type", "id"]}
    (host / "schema.yaml").write_text(yaml.safe_dump(schema))
    path = STATE.manifest_path(host, "okpack-tax")
    manifest = json.loads(path.read_text())
    manifest["owned_types"] = ["intrusion-set", "tax-events"]
    path.write_text(json.dumps(manifest))
    _host_claims(host, types=["tax-events"], namespaces=["tax-events"])
    types = _warns(host, "pack.yaml owns.types vs installed domains")
    nss = _warns(host, "pack.yaml owns.namespaces vs installed domains")
    assert len(types) == 1 and "owns.types" in types[0], _rows(host)
    assert len(nss) == 1 and "owns.namespaces" in nss[0], _rows(host)


# --- a manifest grants only what the schema declares (#1088) --------------------------------


def test_a_manifest_recording_ownership_the_schema_no_longer_declares_is_reported(tmp_path):
    host, _ = _installed(tmp_path)
    path = STATE.manifest_path(host, "okpack-tax")
    manifest = json.loads(path.read_text())
    manifest["owned_types"] = ["intrusion-set", "gone-type"]
    manifest["owned_namespaces"]["gone-ns"] = {"partitioning": {"strategy": "flat"}}
    path.write_text(json.dumps(manifest))
    stale = _warns(host, "installed-domain manifest")
    assert len(stale) == 1, _rows(host)
    assert path.name in stale[0] and "type 'gone-type'" in stale[0] \
        and "namespace 'gone-ns'" in stale[0], stale
    assert "intrusion-set" not in stale[0], "a type the schema still declares is not stale"


def test_a_stale_record_does_not_make_a_host_claim_contested(tmp_path):
    """Granting what the schema no longer declares would report a double claim over nothing."""
    host, _ = _installed(tmp_path)
    path = STATE.manifest_path(host, "okpack-tax")
    manifest = json.loads(path.read_text())
    manifest["owned_types"] = ["intrusion-set", "gone-type"]
    path.write_text(json.dumps(manifest))
    _host_claims(host, types=["gone-type"])
    assert _warns(host, "pack.yaml owns.types vs installed domains") == []


def test_a_current_manifest_is_not_reported_stale(tmp_path):
    host, _ = _installed(tmp_path)
    assert _warns(host, "installed-domain manifest") == []


def test_owner_naming_a_pack_with_no_manifest_grants_nothing(tmp_path):
    """Another guest IS installed, so the owner: path is consulted, but `owner:` naming a pack with
    no manifest is not evidence of anything installed."""
    host, _ = _installed(tmp_path)
    schema = yaml.safe_load((host / "schema.yaml").read_text())
    schema["types"]["orphan-type"] = {"required": ["type", "id"], "owner": "okpack-not-installed"}
    (host / "schema.yaml").write_text(yaml.safe_dump(schema))
    assert any("'orphan-type'" in d for d in _warns(host, "pack.yaml owns.types")), _rows(host)


def test_a_malformed_owned_types_record_grants_nothing(tmp_path):
    host, _ = _installed(tmp_path)
    path = STATE.manifest_path(host, "okpack-tax")
    manifest = json.loads(path.read_text())
    manifest["owned_types"] = {"intrusion-set": True}
    path.write_text(json.dumps(manifest))
    assert any("'intrusion-set'" in d for d in _warns(host, "pack.yaml owns.types")), _rows(host)


def test_a_subtree_guest_is_not_reported_stale_for_namespaces_under_its_own_root(tmp_path):
    """A subtree guest's namespaces nest under wiki/<slug>/ and never reach the host's root
    schema. Its record is current; calling it left behind would fire on every healthy install."""
    host, pack = _host(tmp_path), _subtree_pack(tmp_path)
    (pack / "pack.yaml").write_text("name: okpack-doct\nowns:\n  types: [assumption]\n"
                                    "  namespaces: [assumptions, decisions]\n")
    assert mod.main([str(host), str(pack), "--apply"]) == 0
    manifest = STATE.load(host, "okpack-doct")
    assert manifest["shape"] == "subtree" and set(manifest["owned_namespaces"]) == {
        "assumptions", "decisions"}, "the fixture must record namespaces the root does not declare"
    assert _warns(host, "installed-domain manifest") == [], _rows(host)


def test_a_subtree_record_does_not_grant_a_root_namespace_of_the_same_name(tmp_path):
    """The host's own root `assumptions` is not the subtree guest's wiki/doct/assumptions."""
    host, pack = _host(tmp_path), _subtree_pack(tmp_path)
    (pack / "pack.yaml").write_text("name: okpack-doct\nowns:\n  namespaces: [assumptions]\n")
    assert mod.main([str(host), str(pack), "--apply"]) == 0
    schema = yaml.safe_load((host / "schema.yaml").read_text())
    schema.setdefault("partitioning", {}).setdefault("namespaces", {})["assumptions"] = {
        "strategy": "flat"}
    (host / "schema.yaml").write_text(yaml.safe_dump(schema))
    assert any("'assumptions'" in d for d in _warns(host, "pack.yaml owns.namespaces")), _rows(host)


def _strip_owned_types(host: Path) -> None:
    path = STATE.manifest_path(host, "okpack-tax")
    manifest = json.loads(path.read_text())
    manifest.pop("owned_types")
    path.write_text(json.dumps(manifest))


def test_a_manifest_from_before_owned_types_gains_it_on_a_plain_reinstall(tmp_path):
    """#1087's upgrade path: an existing host is the same or better once its guest is reinstalled."""
    host, pack = _installed(tmp_path)
    _strip_owned_types(host)
    assert any("'intrusion-set'" in d for d in _warns(host, "pack.yaml owns.types"))
    assert mod.main([str(host), str(pack), "--apply"]) == 0
    assert STATE.load(host, "okpack-tax")["owned_types"] == ["intrusion-set"]
    assert not any("'intrusion-set'" in d for d in _warns(host, "pack.yaml owns.types"))


def test_a_manifest_from_before_owned_types_gains_it_on_refresh(tmp_path):
    host, pack = _installed(tmp_path)
    _strip_owned_types(host)
    assert mod.main([str(host), str(pack), "--apply", "--refresh"]) == 0
    assert STATE.load(host, "okpack-tax")["owned_types"] == ["intrusion-set"]


def test_a_current_manifest_is_not_stale_when_the_host_declares_namespaces_of_its_own(tmp_path):
    """Staleness is what the record names beyond the schema, never the host's own namespaces."""
    host, _ = _installed(tmp_path)
    schema = yaml.safe_load((host / "schema.yaml").read_text())
    schema.setdefault("partitioning", {}).setdefault("namespaces", {})["host-only"] = {
        "strategy": "flat"}
    (host / "schema.yaml").write_text(yaml.safe_dump(schema))
    assert _warns(host, "installed-domain manifest") == [], _rows(host)


def test_a_recorded_namespace_the_host_excludes_is_not_stale(tmp_path):
    """schema.exclude is a declaration too: a shared render tree the guest owns is still there."""
    host, _ = _installed(tmp_path)
    path = STATE.manifest_path(host, "okpack-tax")
    manifest = json.loads(path.read_text())
    manifest["owned_namespaces"]["tax-render"] = {"partitioning": {"strategy": "flat"}}
    path.write_text(json.dumps(manifest))
    schema = yaml.safe_load((host / "schema.yaml").read_text())
    # tax-events is both partitioned AND excluded: declared either way, so still not stale
    schema["exclude"] = list(schema.get("exclude") or []) + ["wiki/tax-render/", "wiki/tax-events/"]
    (host / "schema.yaml").write_text(yaml.safe_dump(schema))
    assert "tax-events" in schema["partitioning"]["namespaces"]
    assert _warns(host, "installed-domain manifest") == [], _rows(host)


def test_a_subtree_guest_does_not_stop_the_scan_of_later_manifests(tmp_path):
    """okpack-doct (subtree) sorts before okpack-tax; skipping it must not skip the rest."""
    host = _host(tmp_path)
    doct, tax = _subtree_pack(tmp_path), _taxonomy_pack(tmp_path)
    assert mod.main([str(host), str(doct), "--apply"]) == 0
    assert mod.main([str(host), str(tax), "--apply"]) == 0
    names = sorted(p.name for p in (host / ".okengine" / "installed-domains").glob("*.json"))
    assert names == ["okpack-doct.json", "okpack-tax.json"], names
    assert not any("'intrusion-set'" in d for d in _warns(host, "pack.yaml owns.types")), _rows(host)
    assert not any("'tax-events'" in d for d in _warns(host, "pack.yaml owns.namespaces")), _rows(host)
