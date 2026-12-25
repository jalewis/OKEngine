"""okengine#811: a composed member with no ownership manifest was invisible to drift detection.

`all_installed_drift` walks the manifests on disk, so a member composed before #270 (or by hand)
contributed nothing to walk, and `framework validate` reported "N ownership manifest(s) match" while
the member's lanes ran stale code: okcti-test's assessment lane did, for a month. These tests
reconcile the host's LANES against the manifests instead.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tests"))
from test_framework_install_domain import _host, _taxonomy_pack, mod  # noqa: E402


def _sibling(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_811", REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{name}_811"] = module
    spec.loader.exec_module(module)
    return module


STATE = _sibling("composed_pack_state")
VALIDATE = _sibling("framework_validate")
RUNTIME = _sibling("framework_validate_runtime")
CHECK = "composed pack drift"
MANIFESTS = Path(".okengine") / "installed-domains"


def _rows(host: Path) -> list[tuple[str, str]]:
    report = VALIDATE.Report()
    RUNTIME.check_installed_domain_drift(host, report)
    return [(sev, detail) for sev, check, detail in report.rows if check == CHECK]


def _warns(host: Path) -> list[str]:
    return [detail for sev, detail in _rows(host) if sev == "WARN"]


def _installed(tmp_path) -> tuple[Path, Path]:
    host, pack = _host(tmp_path), _taxonomy_pack(tmp_path)
    assert mod.main([str(host), str(pack), "--apply"]) == 0
    return host, pack


def _jobs(host: Path) -> list:
    return json.loads((host / "crons" / "domain-crons.json").read_text())


def _set_jobs(host: Path, jobs) -> None:
    (host / "crons" / "domain-crons.json").write_text(json.dumps(jobs))


def _add_job(host: Path, name: str) -> None:
    _set_jobs(host, _jobs(host) + [{"id": name[:12], "name": name}])


def _pack_yaml(host: Path, **fields) -> None:
    meta = yaml.safe_load((host / "pack.yaml").read_text()) or {}
    meta.update(fields)
    (host / "pack.yaml").write_text(yaml.safe_dump(meta))


def _manifest(host: Path, pack: str, cron_jobs) -> None:
    (host / MANIFESTS).mkdir(parents=True, exist_ok=True)
    (host / MANIFESTS / f"{pack}.json").write_text(json.dumps({"pack": pack, "cron_jobs": cron_jobs}))


# --- the defect: a member with no manifest -------------------------------------------------------


def test_an_installed_guest_reconciles_clean(tmp_path):
    host, _ = _installed(tmp_path)
    assert _rows(host) == [("OK", "1 ownership manifest(s) match; every composed lane is recorded")]


def test_a_composed_member_whose_manifest_is_gone_is_reported_by_its_lane(tmp_path):
    """Red on main: with the manifest deleted the directory is empty, and main reported
    `0 ownership manifest(s) match` as OK."""
    host, _ = _installed(tmp_path)
    (host / MANIFESTS / "okpack-tax.json").unlink()
    warns = _warns(host)
    assert len(warns) == 1, warns
    assert "no ownership manifest" in warns[0] and "'okpack-tax-feed-fetch'" in warns[0], warns
    assert "--refresh --apply" in warns[0] and "owns.lane_prefixes" in warns[0], warns
    assert not [d for s, d in _rows(host) if s == "OK"], "an unrecorded lane must not also pass"


def test_a_host_that_never_had_a_manifest_directory_is_still_checked(tmp_path):
    """Two live hosts had no installed-domains directory at all,
    and main returned before looking (red on main: no row whatsoever)."""
    host, _ = _installed(tmp_path)
    (host / MANIFESTS / "okpack-tax.json").unlink()
    (host / MANIFESTS).rmdir()
    assert not (host / ".okengine" / "installed-domains").exists()
    assert any("'okpack-tax-feed-fetch'" in w for w in _warns(host))


def test_every_unmanifested_lane_is_named(tmp_path):
    host, _ = _installed(tmp_path)
    _add_job(host, "okpack-sec-kev-import")
    _add_job(host, "okpack-sec-nvd-import")
    (warn,) = _warns(host)
    assert warn.startswith("2 composed lane(s)"), warn
    assert "['okpack-sec-kev-import', 'okpack-sec-nvd-import']" in warn, warn


# --- a manifested pack whose snapshot does not cover a lane ---------------------------------------


def test_a_lane_a_plain_reinstall_appended_is_reported_against_its_pack(tmp_path):
    """A plain re-install appends a new pack lane but keeps the accepted snapshot, so drift in the
    new lane was never checked. --refresh accepts it and the report clears."""
    host, pack = _installed(tmp_path)
    src = json.loads((pack / "crons" / "domain-crons.json").read_text())
    src.append({"id": "newlane0001", "name": "okpack-tax-new-lane"})
    (pack / "crons" / "domain-crons.json").write_text(json.dumps(src))
    assert mod.main([str(host), str(pack), "--apply"]) == 0
    assert "okpack-tax-new-lane" in {j["name"] for j in _jobs(host)}
    (warn,) = _warns(host)
    assert warn.startswith("okpack-tax: lane(s) ['okpack-tax-new-lane'] are not in its"), warn

    assert mod.main([str(host), str(pack), "--refresh", "--apply"]) == 0
    assert _warns(host) == []


def test_an_unrecorded_lane_goes_to_the_longest_matching_pack(tmp_path):
    host, _ = _installed(tmp_path)
    _manifest(host, "okpack-tax-plus", {})
    _add_job(host, "okpack-tax-plus-lane")
    (warn,) = _warns(host)
    assert warn.startswith("okpack-tax-plus: lane(s) ['okpack-tax-plus-lane']"), warn


def test_a_guest_whose_name_extends_the_hosts_is_not_mistaken_for_the_host(tmp_path):
    host, _ = _installed(tmp_path)
    _manifest(host, "okpack-host-extra", {"okpack-host-extra-a": "x"})
    _add_job(host, "okpack-host-extra-a")
    _add_job(host, "okpack-host-extra-b")
    lanes = [w for w in _warns(host) if " lane(s) " in w]
    assert len(lanes) == 1 and lanes[0].startswith(
        "okpack-host-extra: lane(s) ['okpack-host-extra-b']"), lanes


def test_a_manifest_whose_cron_jobs_are_malformed_still_owns_its_prefix(tmp_path):
    host, _ = _installed(tmp_path)
    _manifest(host, "okpack-odd", ["not", "a", "mapping"])
    _add_job(host, "okpack-odd-lane")
    warns = _warns(host)
    assert any(w.startswith("okpack-odd: lane(s) ['okpack-odd-lane']") for w in warns), warns
    assert any(w.startswith("okpack-odd: malformed ownership manifest") for w in warns), warns


def test_a_manifest_names_its_pack_not_its_file(tmp_path):
    """A manifest's `pack` decides whose prefix it owns; the file stem is only a fallback."""
    host, _ = _installed(tmp_path)
    (host / MANIFESTS).joinpath("renamed.json").write_text(
        json.dumps({"pack": "okpack-odd", "cron_jobs": {}}))
    (host / MANIFESTS).joinpath("okpack-stem.json").write_text(json.dumps({"cron_jobs": {}}))
    _add_job(host, "okpack-odd-lane")
    _add_job(host, "okpack-stem-lane")
    warns = _warns(host)
    assert any(w.startswith("okpack-odd: lane(s) ['okpack-odd-lane']") for w in warns), warns
    assert any(w.startswith("okpack-stem: lane(s) ['okpack-stem-lane']") for w in warns), warns
    assert not any("no ownership manifest" in w for w in warns), warns


def test_a_bad_manifest_does_not_stop_the_ones_after_it(tmp_path):
    host, _ = _installed(tmp_path)
    (host / MANIFESTS / "a-list.json").write_text("[]")
    (host / "crons" / "scripts" / "okpack_tax_feed_fetch.py").write_text("# hand edit\n")
    warns = _warns(host)
    assert any("invalid installed-domain manifest: a-list.json" in w for w in warns), warns
    assert any("okpack-tax: modified crons/scripts/okpack_tax_feed_fetch.py" in w
               for w in warns), warns


def test_an_unreadable_manifest_is_reported_once_and_grants_nothing(tmp_path):
    host, _ = _installed(tmp_path)
    (host / MANIFESTS / "broken.json").write_text("{ not json")
    (host / MANIFESTS / "list.json").write_text("[]")
    warns = _warns(host)
    assert sum("invalid installed-domain manifest: broken.json" in w for w in warns) == 1, warns
    assert sum("invalid installed-domain manifest: list.json" in w for w in warns) == 1, warns
    assert not any(w.startswith("detector failed") for w in warns), warns
    assert not any("okpack-tax-feed-fetch" in w for w in warns), warns


# --- the reverse: a manifest whose member is gone ------------------------------------------------


def test_a_manifest_whose_lane_was_removed_from_the_host_is_reported(tmp_path):
    host, _ = _installed(tmp_path)
    _set_jobs(host, [j for j in _jobs(host) if j["name"] != "okpack-tax-feed-fetch"])
    warns = _warns(host)
    assert any("okpack-tax: missing cron job okpack-tax-feed-fetch" in w for w in warns), warns


# --- the host's own lanes are never findings -----------------------------------------------------


def test_host_lanes_are_its_own_whether_prefixed_or_named_freely(tmp_path):
    """A deployed pack ships `actor-diagnostic-*`; install-domain never composes a job
    without its guest prefix, so an unprefixed job is the host's own."""
    host, _ = _installed(tmp_path)
    _add_job(host, "actor-diagnostic-grade")
    _add_job(host, "okpack-host-second")
    assert _warns(host) == []


def test_a_standalone_pack_reports_nothing(tmp_path):
    host = _host(tmp_path)
    _add_job(host, "free-named-lane")
    assert _rows(host) == []


def test_a_declared_lane_prefix_is_the_hosts_own(tmp_path):
    """A market pack owns `okpack-sec-*`: lanes folded in from a retired pack (okengine#1032)."""
    host, _ = _installed(tmp_path)
    _add_job(host, "okpack-sec-kev-import")
    assert _warns(host)
    _pack_yaml(host, owns={"types": ["vendor"], "lane_prefixes": ["okpack-sec"]})
    assert _warns(host) == []


def test_a_declared_prefix_matches_whole_segments_only(tmp_path):
    host, _ = _installed(tmp_path)
    _pack_yaml(host, owns={"lane_prefixes": ["okpack-sec"]})
    _add_job(host, "okpack-security-lane")
    assert any("'okpack-security-lane'" in w for w in _warns(host))


def test_a_malformed_lane_prefixes_declares_nothing(tmp_path):
    host, _ = _installed(tmp_path)
    _pack_yaml(host, owns={"lane_prefixes": "okpack-sec"})
    _add_job(host, "okpack-sec-kev-import")
    assert any("'okpack-sec-kev-import'" in w for w in _warns(host))


def test_a_lane_from_another_family_is_the_hosts_own(tmp_path):
    host, _ = _installed(tmp_path)
    _add_job(host, "other-family-lane")
    assert _warns(host) == []


def test_malformed_job_rows_are_skipped(tmp_path):
    host, _ = _installed(tmp_path)
    _set_jobs(host, _jobs(host) + ["scalar", None, {"id": "x"}, {"name": ""}])
    assert [s for s, _ in _rows(host)] == ["OK"]


def test_a_jobs_mapping_is_read(tmp_path):
    host, _ = _installed(tmp_path)
    _set_jobs(host, {"jobs": _jobs(host) + [{"name": "okpack-zz-lane"}]})
    assert any("'okpack-zz-lane'" in w for w in _warns(host))


# --- undetectable inputs warn, never pass --------------------------------------------------------


def _undetectable(host: Path) -> list[str]:
    rows = _rows(host)
    assert not [d for s, d in rows if s == "OK"], f"an undetectable check must not pass: {rows}"
    return [d for s, d in rows if d.startswith("undetectable: ")]


def test_an_unparseable_cron_file_is_undetectable(tmp_path):
    host, _ = _installed(tmp_path)
    (host / "crons" / "domain-crons.json").write_text("{ not json")
    (warn,) = _undetectable(host)
    assert "does not parse" in warn


def test_a_cron_file_without_a_job_list_is_undetectable(tmp_path):
    host, _ = _installed(tmp_path)
    _set_jobs(host, {"jobs": "none"})
    (warn,) = _undetectable(host)
    assert "holds no job list" in warn


def test_a_host_with_no_pack_name_is_undetectable_when_it_has_lanes(tmp_path):
    host, _ = _installed(tmp_path)
    (host / "pack.yaml").write_text("owns: {}\n")
    (warn,) = _undetectable(host)
    assert "names no pack" in warn and "2 lane(s)" in warn


def test_an_unreadable_pack_yaml_is_undetectable(tmp_path):
    host, _ = _installed(tmp_path)
    (host / "pack.yaml").write_text("name: [unclosed\n")
    assert _undetectable(host)
    (host / "pack.yaml").unlink()
    assert _undetectable(host)
    (host / "pack.yaml").write_text("- a list\n")
    assert _undetectable(host)


def test_a_nameless_host_with_no_lanes_reports_nothing(tmp_path):
    host = _host(tmp_path)
    (host / "pack.yaml").write_text("owns: {}\n")
    _set_jobs(host, [])
    assert _rows(host) == []


def test_a_host_with_no_cron_file_reports_nothing(tmp_path):
    host = _host(tmp_path)
    (host / "crons" / "domain-crons.json").unlink()
    assert _rows(host) == []


def test_a_host_name_with_no_family_prefix_is_undetectable_for_unprefixed_lanes(tmp_path):
    host = _host(tmp_path)
    _pack_yaml(host, name="solo")
    _set_jobs(host, [{"name": "solo-own"}, {"name": "okpack-x-lane"}, {"name": "free"}])
    (warn,) = [w for w in _warns(host)]
    assert warn.startswith("undetectable: pack name 'solo' has no family prefix"), warn
    assert "2 lane(s)" in warn and "['free', 'okpack-x-lane']" in warn, warn


def test_a_host_name_with_no_family_prefix_passes_when_every_lane_is_its_own(tmp_path):
    host = _host(tmp_path)
    _pack_yaml(host, name="solo")
    _set_jobs(host, [{"name": "solo-own"}])
    assert _rows(host) == []


def test_a_detector_crash_is_reported_not_passed(tmp_path, monkeypatch):
    host, _ = _installed(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(RUNTIME.Path, "resolve", boom)
    assert _rows(host) == [("WARN", "detector failed: boom")]


def test_framework_validate_runs_the_reconciliation(tmp_path):
    host, _ = _installed(tmp_path)
    (host / MANIFESTS / "okpack-tax.json").unlink()
    report = VALIDATE.validate(host)
    assert any(sev == "WARN" and check == CHECK and "'okpack-tax-feed-fetch'" in detail
               for sev, check, detail in report.rows)
