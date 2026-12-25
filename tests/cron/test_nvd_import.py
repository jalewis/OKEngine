"""Contract for the single engine-staged NVD lane (#267)."""
from __future__ import annotations

import importlib.util
import json
import runpy
import sys
import types
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "cron" / "nvd_import.py"


def _load(monkeypatch):
    migrate = types.ModuleType("okf_migrate")

    def find_page(root, namespace, slug, *, index=None):
        # Mirrors the real contract: the stem matches case-insensitively (okengine#883).
        base = Path(root) / "wiki" / namespace
        hits = [p for p in base.rglob("*.md") if p.stem.casefold() == slug.casefold()] \
            if base.exists() else []
        return hits[0] if hits else None

    class NamespaceIndex:
        def __init__(self, root, namespace):
            self.added = []

        def add(self, path):
            self.added.append(path)

    migrate.find_page = find_page
    migrate.NamespaceIndex = NamespaceIndex
    migrate.write_key = lambda _root, ns, slug, _fm, index=None: f"{ns}/{slug[0].lower()}/{slug}"
    guard = types.ModuleType("importer_guard")
    guard.guard = lambda fm, **_kwargs: ([] if fm.get("type") in {"cve", "vulnerability"}
                                         else ["bad type"])
    monkeypatch.setitem(sys.modules, "okf_migrate", migrate)
    monkeypatch.setitem(sys.modules, "importer_guard", guard)
    spec = importlib.util.spec_from_file_location("shared_nvd_import", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # ``module.time`` is the process-wide stdlib module.  Assigning directly
    # leaks the stub into every later test (including hard-deadline tests).
    monkeypatch.setattr(module.time, "sleep", lambda *_args: None)
    return module


def _raw(cid="CVE-2026-12345", score=9.8, severity="CRITICAL"):
    return {"id": cid, "descriptions": [{"lang": "en", "value": "description"}],
            "metrics": {"cvssMetricV31": [{"cvssData": {
                "baseScore": score, "baseSeverity": severity, "version": "3.1"}}]},
            "weaknesses": [{"description": [{"value": "CWE-79"}]}]}


def test_one_parser_serves_both_page_models(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    rec = m.nvd_record(_raw())
    assert rec["severity"] == "critical" and rec["cwe"] == ["CWE-79"]
    assert m.page_path(tmp_path, rec["cve_id"], "cve").as_posix().endswith(
        "/wiki/cves/c/CVE-2026-12345.md")
    assert m.page_path(tmp_path, rec["cve_id"], "vulnerability").as_posix().endswith(
        "/wiki/entities/c/cve-2026-12345.md")


def test_vulnerability_profile_stubs_high_and_merges_without_clobber(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    rec = m.nvd_record(_raw())
    result = m.apply_record(tmp_path, rec, "vulnerability", stub_new=True,
                            all_severities=False, today="2026-07-18", dry_run=False)
    assert result == "created"
    path = m.page_path(tmp_path, rec["cve_id"], "vulnerability")
    fm, body = m._read_page(path)
    fm["kev"] = True
    path.write_text(m._render(fm, body + "\ncurated"), encoding="utf-8")
    changed = m.nvd_record(_raw(score=8.8, severity="HIGH"))
    assert m.apply_record(tmp_path, changed, "vulnerability", stub_new=True,
                          all_severities=False, today="2026-07-19", dry_run=False) == "enriched"
    merged, merged_body = m._read_page(path)
    assert merged["kev"] is True and "curated" in merged_body
    assert merged["cvss_base"] == 8.8 and merged["severity"] == "high"


def test_cve_profile_is_enrich_only_and_backfill_targets_missing(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    rec = m.nvd_record(_raw())
    assert m.apply_record(tmp_path, rec, "cve", stub_new=False,
                          all_severities=False, today="2026-07-18", dry_run=False) == "skip"
    path = m.page_path(tmp_path, rec["cve_id"], "cve")
    path.parent.mkdir(parents=True)
    path.write_text("---\ntype: cve\ncve_id: CVE-2026-12345\nkev: true\n---\nbody\n",
                    encoding="utf-8")
    assert m.backfill_targets(tmp_path, "cve", reenrich=False) == ["CVE-2026-12345"]
    assert m.apply_record(tmp_path, rec, "cve", stub_new=False,
                          all_severities=False, today="2026-07-18", dry_run=False) == "enriched"
    fm, body = m._read_page(path)
    assert fm["kev"] is True and fm["cvss_base"] == 9.8 and body.strip() == "body"
    assert m.backfill_targets(tmp_path, "cve", reenrich=False) == []


def test_cli_fixture_is_standalone_and_boundary_clean(monkeypatch, tmp_path, capsys):
    m = _load(monkeypatch)
    fixture = tmp_path / "nvd.json"
    fixture.write_text(json.dumps({"vulnerabilities": [{"cve": _raw()}]}), encoding="utf-8")
    assert m.main(["--vault", str(tmp_path), "--page-model", "vulnerability",
                   "--stub-new", "--src", str(fixture)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["wakeAgent"] is False and payload["nvd"]["created"] == 1
    page = next((tmp_path / "wiki" / "entities").rglob("*.md"))
    fm = yaml.safe_load(page.read_text(encoding="utf-8").split("---", 2)[1])
    assert fm["type"] == "vulnerability" and fm["tlp"] == "CLEAR"


def test_optional_observation_profile_is_preserved(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    rec = m.nvd_record(_raw())
    assert m.apply_observation(tmp_path, rec, all_severities=False,
                               today="2026-07-18", dry_run=False) == "written"
    path = m.observation_path(tmp_path, rec["cve_id"])
    fm, _ = m._read_page(path)
    assert fm["source"] == "nvd" and fm["canonical"] == "cve-2026-12345"
    assert fm["reliability"] == "A" and fm["credibility"] == "2"


def test_truthy_record_metric_precedence_and_empty_shapes(monkeypatch):
    m = _load(monkeypatch)
    assert m._truthy(True) and m._truthy(" YES ") and not m._truthy(None)
    raw = _raw()
    raw["descriptions"].insert(0, {"lang": "fr", "value": "non"})
    raw["metrics"] = {
        "cvssMetricV40": [],
        "cvssMetricV31": [{"cvssData": {"baseScore": 8, "version": "3.1"},
                           "baseSeverity": "HIGH"}],
    }
    raw["weaknesses"][0]["description"].append({"value": "not-cwe"})
    rec = m.nvd_record(raw)
    assert rec["description"] == "description"
    assert (rec["cvss_base"], rec["severity"], rec["cvss_version"]) == (8, "high", "3.1")
    assert m.nvd_record({}) == {
        "cve_id": "", "description": "", "cvss_base": None,
        "cvss_version": None, "severity": None, "cwe": [],
    }


def test_request_recent_paging_and_fetch_one(monkeypatch):
    m = _load(monkeypatch)
    original_request = m._request

    class Response:
        def __init__(self, value):
            self.value = value
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps(self.value).encode()

    seen = []
    payloads = [
        {"vulnerabilities": [{"cve": _raw()}], "totalResults": 2001},
        {"vulnerabilities": [{"cve": _raw("CVE-2026-54321")}], "totalResults": 2001},
    ]

    def urlopen(req, timeout):
        seen.append((req, timeout))
        return Response(payloads.pop(0))

    monkeypatch.setattr(m.urllib.request, "urlopen", urlopen)
    records = m.fetch_recent(0, "secret", now=m.datetime(2026, 7, 1, tzinfo=m.timezone.utc))
    assert [r["cve_id"] for r in records] == ["CVE-2026-12345", "CVE-2026-54321"]
    assert seen[0][0].headers["Apikey"] == "secret" and seen[0][1] == 90

    monkeypatch.setattr(m, "_request", lambda *_a: {"vulnerabilities": []})
    assert m.fetch_one("CVE-2026-1", None) is None
    monkeypatch.setattr(m, "_request", lambda *_a: {"vulnerabilities": [{"cve": _raw()}]})
    assert m.fetch_one("CVE-2026-12345", None)["cve_id"] == "CVE-2026-12345"

    calls = iter([
        {"vulnerabilities": [{"cve": _raw()}], "totalResults": 9999},
        {"vulnerabilities": [], "totalResults": 9999},
    ])
    monkeypatch.setattr(m, "_request", lambda *_a: next(calls))
    assert len(m.fetch_recent(2, None, max_pages=2)) == 1
    assert m.fetch_recent(2, None, max_pages=0) == []
    monkeypatch.setattr(
        m, "_request",
        lambda *_a: {"vulnerabilities": [{"cve": _raw()}], "totalResults": 9999},
    )
    assert len(m.fetch_recent(2, None, max_pages=1)) == 1

    # The transport also supports the unauthenticated header shape.
    monkeypatch.setattr(
        m.urllib.request, "urlopen",
        lambda req, timeout: Response({"vulnerabilities": []}),
    )
    monkeypatch.setattr(m, "_request", original_request)
    assert m._request({}, None) == {"vulnerabilities": []}


def test_model_page_read_frontmatter_render_and_write_edges(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    with pytest.raises(ValueError, match="unsupported"):
        m._model("other")
    existing = tmp_path / "wiki" / "cves" / "x" / "CVE-2026-12345.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("plain")
    assert m.page_path(tmp_path, "CVE-2026-12345", "cve") == existing
    assert m._read_page(existing) == ({}, "plain")
    existing.write_text("---\n[\n---\nbody")
    assert m._read_page(existing)[0] == {}
    existing.write_text("---\n- one\n---\nbody")
    assert m._read_page(existing) == ({}, "body")
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_k: (_ for _ in ()).throw(OSError()))
    assert m._read_page(existing) == ({}, "")

    rec = {"cve_id": "CVE-2026-12345", "cvss_base": None, "cvss_version": "",
           "severity": "", "cwe": []}
    cve = m._frontmatter(rec, "cve", "2026-01-01")
    vuln = m._frontmatter({**rec, "cwe": ["CWE-1", "CWE-2"]},
                          "vulnerability", "2026-01-01")
    assert "cvss_base" not in cve and cve["url"].endswith(rec["cve_id"])
    assert vuln["cwe"] == ["CWE-1", "CWE-2"] and vuln["tlp"] == "CLEAR"

    monkeypatch.setattr(m.importer_guard, "guard", lambda *_a, **_k: ["blocked"])
    assert m._write(existing, cve, "body", tmp_path, "cves", False) == (False, ["blocked"])
    monkeypatch.setattr(m.importer_guard, "guard", lambda *_a, **_k: [])
    assert m._write(existing, cve, "body", tmp_path, "cves", True) == (True, [])


def test_apply_record_all_dispositions(monkeypatch, tmp_path, capsys):
    m = _load(monkeypatch)
    base = m.nvd_record(_raw())
    assert m.apply_record(tmp_path, {}, "cve", stub_new=True, all_severities=True,
                          today="2026", dry_run=True) == "skip"
    low = {**base, "severity": "medium"}
    assert m.apply_record(tmp_path, low, "vulnerability", stub_new=True,
                          all_severities=False, today="2026", dry_run=True) == "skip"
    assert m.apply_record(tmp_path, low, "vulnerability", stub_new=True,
                          all_severities=True, today="2026", dry_run=True) == "created"

    path = m.page_path(tmp_path, base["cve_id"], "cve")
    path.parent.mkdir(parents=True)
    path.write_text("not frontmatter")
    assert m.apply_record(tmp_path, base, "cve", stub_new=False, all_severities=True,
                          today="2026", dry_run=True) == "rejected"
    path.write_text(m._render(m._frontmatter(base, "cve", "old"), "body"))
    assert m.apply_record(tmp_path, base, "cve", stub_new=False, all_severities=True,
                          today="new", dry_run=True) == "unchanged"
    changed = {**base, "cvss_base": 7.7}
    monkeypatch.setattr(m, "_write", lambda *_a, **_k: (False, ["policy"]))
    assert m.apply_record(tmp_path, changed, "cve", stub_new=False, all_severities=True,
                          today="new", dry_run=False) == "rejected"
    assert "policy" in capsys.readouterr().err


def test_observation_registry_existing_reject_and_skip(monkeypatch, tmp_path, capsys):
    m = _load(monkeypatch)
    rec = m.nvd_record(_raw())
    assert m.apply_observation(tmp_path, {}, all_severities=True,
                               today="x", dry_run=True) == "skip"
    assert m.apply_observation(tmp_path, {**rec, "severity": "low"},
                               all_severities=False, today="x", dry_run=True) == "skip"
    (tmp_path / "schema.yaml").write_text(
        "source_registry:\n  nvd:\n    reliability: B\n    credibility_default: 3\n"
    )
    monkeypatch.setattr(m, "_write", lambda *_a, **_k: (False, ["bad"]))
    assert m.apply_observation(tmp_path, rec, all_severities=True,
                               today="x", dry_run=False) == "rejected"
    assert "observation reject" in capsys.readouterr().err
    existing = tmp_path / "wiki" / "observations" / "nvd" / "c" / "cve-2026-12345.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("x")
    assert m.observation_path(tmp_path, rec["cve_id"]) == existing


def test_observation_registry_failure_uses_explicit_safe_defaults(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    rec = m.nvd_record(_raw())
    captured = {}
    monkeypatch.setattr(
        m.schema_lib,
        "merged_schema",
        lambda _vault: (_ for _ in ()).throw(ValueError("invalid registry")),
    )

    def capture_write(path, frontmatter, body, vault, namespace, dry_run, batch=None):
        captured.update(
            path=path,
            frontmatter=frontmatter,
            body=body,
            vault=vault,
            namespace=namespace,
            dry_run=dry_run,
        )
        return True, []

    monkeypatch.setattr(m, "_write", capture_write)

    assert m.apply_observation(
        tmp_path, rec, all_severities=True, today="2026-09-13", dry_run=True
    ) == "written"
    assert captured["frontmatter"]["reliability"] == "A"
    assert captured["frontmatter"]["credibility"] == "2"
    assert captured["namespace"] == "observations/nvd"


def test_backfill_targets_and_run_outcomes(monkeypatch, tmp_path, capsys):
    m = _load(monkeypatch)
    assert m.backfill_targets(tmp_path, "cve", False) == []
    base = tmp_path / "wiki" / "cves"
    base.mkdir(parents=True)
    for name, frontmatter in [
        ("a.md", "type: cve\ncve_id: CVE-2026-1111"),
        ("b.md", "type: cve\ncve_id: invalid"),
        ("c.md", "type: cve\ncve_id: CVE-2026-2222\ncvss_base: 5\nseverity: medium"),
        ("d.md", "type: cve\ncve_id: CVE-2026-1111"),
    ]:
        (base / name).write_text(f"---\n{frontmatter}\n---\nbody")
    assert m.backfill_targets(tmp_path, "cve", False) == ["CVE-2026-1111"]
    assert m.backfill_targets(tmp_path, "cve", True) == [
        "CVE-2026-1111", "CVE-2026-2222"
    ]
    original_read_page = m._read_page
    monkeypatch.setattr(m, "_read_page", lambda *_a: (_ for _ in ()).throw(OSError()))
    assert m.backfill_targets(tmp_path, "cve", True) == []
    monkeypatch.setattr(m, "_read_page", original_read_page)

    args = types.SimpleNamespace(vault=str(tmp_path), page_model="cve", reenrich=True,
                                 limit=1, dry_run=True, strict=False)
    results = iter([None, _raw("CVE-2026-2222")])
    monkeypatch.setattr(m, "fetch_one", lambda *_a: next(results))
    monkeypatch.setattr(m, "apply_record", lambda *_a, **_k: "enriched")
    counts = m.run_backfill(args, None)
    assert counts["missing"] == 1
    args.limit = 0
    results = iter([None, _raw("CVE-2026-2222")])
    counts = m.run_backfill(args, None)
    assert counts["missing"] == 1 and counts["enriched"] == 1

    monkeypatch.setattr(m, "backfill_targets", lambda *_a: ["CVE-2026-1111"])
    monkeypatch.setattr(m, "fetch_one", lambda *_a: (_ for _ in ()).throw(RuntimeError("network")))
    assert m.run_backfill(args, None)["errors"] == 1
    assert "network" in capsys.readouterr().err
    args.strict = True
    with pytest.raises(RuntimeError):
        m.run_backfill(args, "key")


def test_main_network_observations_strict_and_entrypoint(monkeypatch, tmp_path, capsys):
    m = _load(monkeypatch)
    rec = m.nvd_record(_raw())
    monkeypatch.setattr(m, "fetch_recent", lambda *_a, **_k: [rec])
    monkeypatch.setattr(m, "apply_record", lambda *_a, **_k: "unexpected")
    assert m.main(["--vault", str(tmp_path), "--stub-new"]) == 0
    assert json.loads(capsys.readouterr().out)["nvd"]["skip"] == 1

    monkeypatch.setattr(m, "apply_observation", lambda *_a, **_k: "written")
    assert m.main(["--vault", str(tmp_path), "--page-model", "vulnerability",
                   "--observations"]) == 0
    assert json.loads(capsys.readouterr().out)["nvd"]["written"] == 1
    with pytest.raises(SystemExit):
        m.main(["--observations", "--page-model", "cve"])

    monkeypatch.setattr(m, "fetch_recent", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("x")))
    assert m.main([]) == 0
    assert "WARN" in capsys.readouterr().err
    assert m.main(["--strict"]) == 1
    assert "ERROR" in capsys.readouterr().err

    monkeypatch.setattr(m, "run_backfill", lambda *_a: {"errors": 0, "rejected": 1})
    assert m.main(["--backfill", "--strict"]) == 1

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--src", str(tmp_path / "missing")])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert exc.value.code == 0


def _load_real(monkeypatch):
    """nvd_import wired to the REAL okf_migrate and importer_guard (no stubs): the create-or-update
    path is only as good as the page lookup it actually calls."""
    for name in ("okf_migrate", "importer_guard"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("shared_nvd_import_real", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_second_import_run_updates_the_existing_upper_case_page_instead_of_duplicating(
        monkeypatch, tmp_path):
    """okengine#883. An agent wrote `CVE-2025-62673.md`; nvd-import asks for `cve-2025-62673`.
    Run the importer twice: both runs must land on the existing page, and the namespace must
    still hold exactly one file for the CVE."""
    m = _load_real(monkeypatch)
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n", encoding="utf-8")
    existing = tmp_path / "wiki" / "entities" / "c" / "v" / "CVE-2025-62673.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\ntype: vulnerability\ncve_id: CVE-2025-62673\ntitle: CVE-2025-62673\n"
                        "---\nagent-written body\n", encoding="utf-8")

    first = m.apply_record(tmp_path, m.nvd_record(_raw("CVE-2025-62673", 9.8, "CRITICAL")),
                           "vulnerability", stub_new=True, all_severities=True,
                           today="2026-09-24", dry_run=False)
    second = m.apply_record(tmp_path, m.nvd_record(_raw("CVE-2025-62673", 8.1, "HIGH")),
                            "vulnerability", stub_new=True, all_severities=True,
                            today="2026-09-25", dry_run=False)

    pages = sorted(p.relative_to(tmp_path / "wiki").as_posix()
                   for p in (tmp_path / "wiki" / "entities").rglob("*.md"))
    assert pages == ["entities/c/v/CVE-2025-62673.md"], f"importer duplicated the page: {pages}"
    assert (first, second) == ("enriched", "enriched")
    fm, body = m._read_page(existing)
    assert fm["cvss_base"] == 8.1 and "agent-written body" in body


def test_new_catalog_entity_and_observation_keep_ids_and_journal(monkeypatch, tmp_path):
    m = _load_real(monkeypatch)
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n")
    ids = {}
    for score in (9.8, 8.1):
        rec = m.nvd_record(_raw(score=score))
        options = dict(all_severities=True, today="2026-09-29", dry_run=False)
        m.apply_record(tmp_path, rec, "vulnerability", stub_new=True, **options)
        m.apply_observation(tmp_path, rec, **options)
        for path in (m.page_path(tmp_path, rec["cve_id"], "vulnerability"),
                     m.observation_path(tmp_path, rec["cve_id"])):
            fm, _ = m._read_page(path)
            assert fm.get("id") and fm["id"] == ids.setdefault(path, fm["id"])
            assert fm["cvss_base"] == score
    assert len(set(ids.values())) == 2
    journal = tmp_path / ".okengine/corpus/journal.jsonl"
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    assert len(records) == 4
    assert {item["path"] for row in records for item in row["affected_paths"]} == {
        path.relative_to(tmp_path).as_posix() for path in ids}


def test_local_import_batches_journal_writes_without_locking_dry_runs(monkeypatch, tmp_path):
    m = _load_real(monkeypatch)
    (tmp_path / "schema.yaml").write_text("partitioning:\n  namespaces:\n    entities: {}\n")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"vulnerabilities": [
        {"cve": _raw(f"CVE-2026-{n}")} for n in range(10000, 10003)]}))
    args = ["--vault", str(tmp_path), "--page-model", "vulnerability",
            "--stub-new", "--strict", "--src", str(fixture)]
    journal = tmp_path / ".okengine/corpus/journal.jsonl"
    assert m.main([*args, "--dry-run"]) == 0
    assert not journal.exists()
    import subprocess
    import os
    subprocess.run([sys.executable, str(SCRIPT), *args], cwd=tmp_path, timeout=15, check=True,
                   env={"PATH": os.environ["PATH"], "WIKI_PATH": str(tmp_path)})
    assert m.main(args) == 0
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    assert len(records) == 1 and len(records[0]["affected_paths"]) == 3


def test_import_releases_fence_between_bounded_batches(monkeypatch, tmp_path):
    m = _load_real(monkeypatch)
    (tmp_path / "schema.yaml").write_text("partitioning:\n  namespaces:\n    entities: {}\n")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"vulnerabilities": [
        {"cve": _raw(f"CVE-2026-{n}")} for n in range(10000, 10065)]}))
    assert m.main(["--vault", str(tmp_path), "--page-model", "vulnerability",
                   "--stub-new", "--strict", "--src", str(fixture)]) == 0
    journal = tmp_path / ".okengine/corpus/journal.jsonl"
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    assert [len(row["affected_paths"]) for row in records] == [64, 1]
    assert not (journal.parent / "active.json").exists()


def _count_walks(monkeypatch, base):
    """Count recursive walks of `base` (the defect in okengine#1124 was one per record)."""
    walks = []
    real = Path.rglob

    def rglob(self, pattern, *args, **kwargs):
        if Path(self) == base:
            walks.append(pattern)
        return real(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", rglob)
    return walks


def test_an_import_run_walks_the_target_namespace_once(monkeypatch, tmp_path):
    """okengine#1124: on a 70,000-page entities namespace a walk per record made the daily import
    time out. However many records a run applies, it walks the namespace once."""
    m = _load_real(monkeypatch)
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n", encoding="utf-8")
    existing = tmp_path / "wiki" / "entities" / "c" / "v" / "CVE-2026-10001.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\ntype: vulnerability\ncve_id: CVE-2026-10001\ntitle: CVE-2026-10001\n"
                        "---\nbody\n", encoding="utf-8")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"vulnerabilities": [
        {"cve": _raw(f"CVE-2026-{n}")} for n in range(10000, 10008)]}))
    walks = _count_walks(monkeypatch, tmp_path / "wiki" / "entities")
    assert m.main(["--vault", str(tmp_path), "--page-model", "vulnerability",
                   "--stub-new", "--strict", "--src", str(fixture)]) == 0
    assert len(walks) == 1, f"walked the namespace {len(walks)} times for 8 records"
    pages = sorted(p.stem for p in (tmp_path / "wiki" / "entities").rglob("*.md"))
    assert pages == ["CVE-2026-10001", *[f"cve-2026-{n}" for n in range(10000, 10008) if n != 10001]]


def test_a_cve_repeated_in_one_run_lands_on_the_page_the_run_created(monkeypatch, tmp_path):
    """A page created after the walk is added to the run's index, so a repeated record in the same
    run enriches it rather than minting a second copy."""
    m = _load_real(monkeypatch)
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n", encoding="utf-8")
    index = m.namespace_index(tmp_path, "entities")
    options = dict(stub_new=True, all_severities=True, today="2026-12-15", dry_run=False, index=index)
    first = m.apply_record(tmp_path, m.nvd_record(_raw("CVE-2026-20000", 9.8)), "vulnerability", **options)
    second = m.apply_record(tmp_path, m.nvd_record(_raw("CVE-2026-20000", 7.5, "HIGH")),
                            "vulnerability", **options)
    assert (first, second) == ("created", "enriched")
    pages = list((tmp_path / "wiki" / "entities").rglob("*.md"))
    assert len(pages) == 1 and m._read_page(pages[0])[0]["cvss_base"] == 7.5


def test_observations_and_backfill_walk_their_namespace_once(monkeypatch, tmp_path):
    m = _load_real(monkeypatch)
    (tmp_path / "schema.yaml").write_text("partitioning:\n  namespaces:\n    entities: {}\n")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"vulnerabilities": [
        {"cve": _raw(f"CVE-2026-{n}")} for n in range(30000, 30004)]}))
    obs = tmp_path / "wiki" / "observations" / "nvd"
    obs.mkdir(parents=True)
    walks = _count_walks(monkeypatch, obs)
    assert m.main(["--vault", str(tmp_path), "--page-model", "vulnerability", "--observations",
                   "--strict", "--src", str(fixture)]) == 0
    assert len(walks) == 1 and len(list(obs.rglob("*.md"))) == 4

    for n in range(30000, 30003):
        page = tmp_path / "wiki" / "entities" / f"cve-2026-{n}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f"---\ntype: vulnerability\ncve_id: CVE-2026-{n}\ntitle: x\n---\nb\n")
    monkeypatch.setattr(m, "fetch_one", lambda cid, _key: m.nvd_record(_raw(cid)))
    walks = _count_walks(monkeypatch, tmp_path / "wiki" / "entities")
    args = types.SimpleNamespace(vault=str(tmp_path), page_model="vulnerability", reenrich=True,
                                 limit=0, dry_run=False, strict=True)
    counts = m.run_backfill(args, "key")
    assert counts["enriched"] == 3
    assert len(walks) == 2, f"targets scan + one index walk expected, got {walks}"
