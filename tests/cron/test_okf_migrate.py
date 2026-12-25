"""okf_migrate (okengine#165): the mover follows the governing schema's partitioning —
flat AND wrongly-nested pages re-nest to the canonical key; duplicate-slug collisions
are held back for the dedup pass; link rewrite covers nested old paths."""
import importlib
import pathlib
import sys

import pytest

yaml = pytest.importorskip("yaml")
REPO = pathlib.Path(__file__).resolve().parents[2]


def _mod():
    sys.path.insert(0, str(REPO / "scripts" / "cron"))
    import okf_migrate
    return importlib.reload(okf_migrate)


def _vault(tmp_path):
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n"
        "types:\n  vendor: {}\n  malware: {}\n")
    w = tmp_path / "wiki" / "entities"
    # flat page -> by-letter
    (w / "flatcorp.md").parent.mkdir(parents=True, exist_ok=True)
    (w / "flatcorp.md").write_text("---\ntype: vendor\n---\n")
    # legacy type-dir page -> re-nest to by-letter
    (w / "vendor" / "a").mkdir(parents=True)
    (w / "vendor" / "a" / "acme.md").write_text("---\ntype: vendor\n---\n")
    # already canonical -> untouched
    (w / "g").mkdir()
    (w / "g" / "goodco.md").write_text("---\ntype: vendor\n---\n")
    # duplicate slug: legacy AND canonical both exist -> collision, held back
    (w / "malware" / "d").mkdir(parents=True)
    (w / "malware" / "d" / "dupbot.md").write_text("---\ntype: malware\n---\nlegacy copy\n")
    (w / "d").mkdir()
    (w / "d" / "dupbot.md").write_text("---\ntype: malware\n---\ncanonical copy\n")
    # a page linking the legacy paths
    (tmp_path / "wiki" / "concepts").mkdir()
    (tmp_path / "wiki" / "concepts" / "note.md").write_text(
        "---\ntype: concept\n---\nsee [[entities/vendor/a/acme|Acme]] and "
        "[[entities/flatcorp]] and [[entities/malware/d/dupbot]]\n")
    return tmp_path


def test_build_map_renests_and_holds_collisions(tmp_path):
    m = _mod()
    root = _vault(tmp_path)
    move_map, collisions = m.build_map(root, "entities")
    assert move_map["entities/flatcorp"] == "entities/f/flatcorp"
    assert move_map["entities/vendor/a/acme"] == "entities/a/acme"
    assert "entities/g/goodco" not in move_map              # canonical already
    assert ("entities/malware/d/dupbot", "entities/d/dupbot") in collisions
    assert "entities/malware/d/dupbot" not in move_map      # held back, not clobbered


def test_apply_moves_and_rewrites_nested_links(tmp_path):
    m = _mod()
    root = _vault(tmp_path)
    rc = m.main(["--namespace", "entities", "--apply", "--root", str(root)])
    assert rc == 0
    assert (root / "wiki" / "entities" / "a" / "acme.md").is_file()
    assert not (root / "wiki" / "entities" / "vendor" / "a" / "acme.md").exists()
    assert (root / "wiki" / "entities" / "f" / "flatcorp.md").is_file()
    note = (root / "wiki" / "concepts" / "note.md").read_text()
    assert "[[entities/a/acme|Acme]]" in note               # alias preserved
    assert "[[entities/f/flatcorp]]" in note
    assert "[[entities/malware/d/dupbot]]" in note          # collision link untouched
    # both dupbot copies still exist — nothing clobbered
    assert (root / "wiki" / "entities" / "malware" / "d" / "dupbot.md").is_file()
    assert (root / "wiki" / "entities" / "d" / "dupbot.md").read_text().endswith("canonical copy\n")


def test_two_sources_one_destination_both_held(tmp_path):
    m = _mod()
    root = tmp_path
    (root / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\ntypes:\n  vendor: {}\n")
    w = root / "wiki" / "entities"
    (w / "vendor" / "x").mkdir(parents=True)
    (w / "vendor" / "x" / "xcorp.md").write_text("---\ntype: vendor\n---\nA\n")
    (w / "xcorp.md").write_text("---\ntype: vendor\n---\nB\n")
    move_map, collisions = m.build_map(root, "entities")
    assert "entities/vendor/x/xcorp" not in move_map
    assert "entities/xcorp" not in move_map
    assert len([c for c in collisions if c[1] == "entities/x/xcorp"]) == 2


def test_canonical_key_and_find_page_agree_with_the_drain(tmp_path):
    """okengine#54: the public helpers no_agent importers use must place a page EXACTLY where the
    reshelve drain would (canonical_key), and must locate an existing page wherever it sits so the
    importer merges in place instead of re-creating a flat duplicate (find_page)."""
    m = _mod()
    root = tmp_path
    (root / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n"
        "    cves: {strategy: by-date, date_field: date_added, reshard_by: year}\n"
        "types:\n  cve: {}\n")

    # is_partitioned: cves declares a strategy; an undeclared/flat namespace does not
    assert m.is_partitioned(root, "cves") is True
    assert m.is_partitioned(root, "dashboards") is False

    # canonical_key: by-date on date_added -> cves/YYYY/MM/slug (matches _new_key/the drain)
    fm = {"type": "cve", "cve_id": "CVE-2026-45659", "date_added": "2026-07-01"}
    assert m.canonical_key(root, "cves", "CVE-2026-45659", fm) == "cves/2026/07/CVE-2026-45659"
    # no usable date -> falls back to flat, exactly where the drain would leave it
    assert m.canonical_key(root, "cves", "CVE-2000-1", {"type": "cve"}) == "cves/CVE-2000-1"

    w = root / "wiki" / "cves"
    (w / "2026" / "07").mkdir(parents=True)
    (w / "2026" / "07" / "CVE-2026-45659.md").write_text("---\ntype: cve\n---\ncanonical\n")
    # only the sharded copy exists -> found despite the importer historically probing the flat root
    got = m.find_page(root, "cves", "CVE-2026-45659")
    assert got == w / "2026" / "07" / "CVE-2026-45659.md"
    # duplicate (the bug): a stale flat copy alongside the shard -> the DEEPEST (canonical) wins,
    # so repeated importer runs converge on the shard rather than ping-ponging
    (w / "CVE-2026-45659.md").write_text("---\ntype: cve\n---\nstale flat\n")
    assert m.find_page(root, "cves", "CVE-2026-45659") == w / "2026" / "07" / "CVE-2026-45659.md"
    # absent -> None
    assert m.find_page(root, "cves", "CVE-1999-9999") is None


def test_write_key_respects_reshard_contract_without_forking_existing_pages(tmp_path):
    """okengine#243: once a namespace declares a reshard, new direct-writer pages go straight to
    that deeper bucket. A lone pre-reshard page is still updated in place until the migration moves
    it, while an already-resharded page wins over a stale base-bucket duplicate."""
    m = _mod()
    root = tmp_path
    (root / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n"
        "    entities: {strategy: by-letter, reshard_by: second-letter}\n"
        "types:\n  vulnerability: {}\n")
    fm = {"type": "vulnerability"}

    assert m.canonical_key(root, "entities", "cve-2026-1", fm) == "entities/c/cve-2026-1"
    assert m.write_key(root, "entities", "cve-2026-1", fm) == "entities/c/v/cve-2026-1"

    base = root / "wiki" / "entities" / "c"
    base.mkdir(parents=True)
    (base / "cve-2026-1.md").write_text("---\ntype: vulnerability\n---\nold\n")
    assert m.write_key(root, "entities", "cve-2026-1", fm) == "entities/c/cve-2026-1"

    (base / "v").mkdir()
    (base / "v" / "cve-2026-1.md").write_text("---\ntype: vulnerability\n---\ncanonical\n")
    assert m.write_key(root, "entities", "cve-2026-1", fm) == "entities/c/v/cve-2026-1"


def test_dedup_partition_collisions_collapses_to_canonical(tmp_path):
    """okengine#54 cleanup: same-slug copies at a flat root AND a wrong-shaped shard collapse onto
    the ONE canonical path (chosen by write_key — same contract the importer uses), frontmatter is
    union-merged, losers deleted, and [[links]] to a dropped path are rewritten."""
    sys.path.insert(0, str(REPO / "scripts" / "cron"))
    import dedup_partition_collisions as dd
    import importlib
    dd = importlib.reload(dd)
    root = tmp_path
    (root / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n"
        "    security-incidents: {strategy: by-date, date_field: incident_date, reshard_by: year}\n"
        "types:\n  incident: {}\n")
    w = root / "wiki" / "security-incidents"
    # wrong-shape (year-only, from a partition-unaware writer) carries a curated field ...
    (w / "2014").mkdir(parents=True)
    (w / "2014" / "inc-x.md").write_text(
        "---\ntype: incident\nincident_date: '2014-07-02'\nseverity: high\n---\nshort\n")
    # ... and the canonical shard carries the fuller body
    (w / "2014" / "07").mkdir(parents=True)
    (w / "2014" / "07" / "inc-x.md").write_text(
        "---\ntype: incident\nincident_date: '2014-07-02'\n---\nthe full incident writeup body\n")
    # a page linking the wrong-shape path -> must be rewritten to canonical
    (root / "wiki" / "notes").mkdir()
    (root / "wiki" / "notes" / "n.md").write_text(
        "---\ntype: note\n---\nsee [[security-incidents/2014/inc-x]]\n")

    mm, review, removed = dd.dedup_namespace(root, "security-incidents", apply=True)
    dd._rewrite_links(root, "security-incidents", mm, apply=True)

    canonical = w / "2014" / "07" / "inc-x.md"
    assert canonical.is_file() and not (w / "2014" / "inc-x.md").exists()   # collapsed to shard
    assert removed == 1
    fm, body = dd._read(canonical)
    assert fm.get("severity") == "high"          # curated field merged in from the wrong-shape copy
    assert "full incident writeup" in body       # longest body kept
    note = (root / "wiki" / "notes" / "n.md").read_text()
    assert "[[security-incidents/2014/07/inc-x]]" in note   # link rewritten to canonical


def test_unknown_partition_strategy_raises(tmp_path):  # invariant-audit #25
    """An unrecognized strategy (typo `by_date`, invented `by-year`) silently degraded to flat while
    every 'is partitioned?' matcher treated it as partitioned — forking canonicals. Fail loud."""
    m = _mod()
    with pytest.raises(ValueError):
        m._new_key("sources", "x", {"type": "source", "published": "2026-06-01"},
                   {"strategy": "by_date", "date_field": "published"}, set())


def test_schema_date_and_partition_helper_edges(tmp_path, monkeypatch):
    m = _mod()
    m._SCHEMA_CACHE.clear()
    (tmp_path / "schema.yaml").write_text("[bad")
    assert m._governing_schema(tmp_path, "entities") == {}
    assert m._governing_schema(tmp_path / "missing", "entities") == {}
    assert m._ym("no-date", {}) is None
    assert m._ym("1999-13-invalid", {}) is None
    assert m._new_key("x", "slug", {}, {"strategy": "flat"}, set()) is None
    assert m._new_key("x", "slug", {"type": "unknown"}, {"strategy": "by-type"}, {"known"}) is None
    assert m._new_key(
        "x", "slug", {"type": "known"},
        {"strategy": "by-type", "sharded_types": ["known"]}, {"known"},
    ) == "x/known/s/slug"
    assert m._new_key(
        "x", "slug", {"type": "known"}, {"strategy": "by-type"}, {"known"},
    ) == "x/known/slug"


def test_build_map_skips_structural_malformed_filtered_and_raced_pages(tmp_path, monkeypatch):
    m = _mod()
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    sources: {strategy: by-date}\n"
        "types: {source: {}}\n")
    base = tmp_path / "wiki" / "sources"
    base.mkdir(parents=True)
    for name, content in {
        "INDEX.md": "---\ntype: source\n---\n",
        "plain.md": "body",
        "bad.md": "---\n[bad\n---\n",
        "list.md": "---\n- item\n---\n",
        "wrong.md": "---\ntype: other\npublished: 2026-01-01\n---\n",
        "other-year.md": "---\ntype: source\npublished: 2025-01-01\n---\n",
        "raced.md": "---\ntype: source\npublished: 2026-01-01\n---\n",
    }.items():
        (base / name).write_text(content)
    raced = base / "raced.md"
    original = m.Path.read_text
    monkeypatch.setattr(
        m.Path, "read_text",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("race"))
        if self == raced else original(self, *a, **k),
    )
    moves, collisions = m.build_map(tmp_path, "sources", {"source"}, "2026")
    assert moves == {} and collisions == []


def test_main_dry_run_collision_overflow_and_apply_errors(tmp_path, monkeypatch, capsys):
    m = _mod()
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    note = wiki / "note.md"
    note.write_text("[[entities/old]]")
    git_note = wiki / ".git" / "ignored.md"
    git_note.parent.mkdir()
    git_note.write_text("[[entities/old]]")
    raced_note = wiki / "raced.md"
    raced_note.write_text("[[entities/old]]")
    unmatched = wiki / "unmatched.md"
    unmatched.write_text("[[entities/not-in-map]]")
    collisions = [(f"entities/old-{i}", f"entities/new-{i}") for i in range(41)]
    monkeypatch.setattr(m, "build_map", lambda *_a: ({"entities/old": "entities/new"}, collisions))
    assert m.main(["--root", str(tmp_path), "--namespace", "entities"]) == 0
    out = capsys.readouterr().out
    assert "and 1 more" in out and "would move: 1" in out

    monkeypatch.setattr(m, "build_map", lambda *_a: ({}, []))
    assert m.main(["--root", str(tmp_path), "--namespace", "entities"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(m, "build_map", lambda *_a: ({"entities/old": "entities/new"}, collisions))

    original_read = m.Path.read_text
    monkeypatch.setattr(
        m.Path, "read_text",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("race"))
        if self == raced_note else original_read(self, *a, **k),
    )
    original_write = m.Path.write_text
    monkeypatch.setattr(
        m.Path, "write_text",
        lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
        if self == note else original_write(self, *a, **k),
    )
    monkeypatch.setattr(m.os, "rename", lambda *_a: (_ for _ in ()).throw(OSError("move denied")))
    assert m.main(["--root", str(tmp_path), "--namespace", "entities", "--apply"]) == 0
    out = capsys.readouterr()
    assert "not writable" in out.out and "move failed" in out.err


def test_namespace_discovery_and_frontmatter_edges(tmp_path):
    m = _mod()
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n",
        encoding="utf-8")
    m._SCHEMA_CACHE.clear()
    assert m.partitioned_namespaces(tmp_path) == ["entities"]

    sub = tmp_path / "wiki" / "domain"
    sub.mkdir(parents=True)
    (tmp_path / "wiki" / "no-schema").mkdir()
    (sub / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n"
        "    flat: {strategy: flat}\n", encoding="utf-8")
    assert m.partitioned_namespaces(tmp_path) == ["entities", "domain/entities"]

    malformed = tmp_path / "wiki" / "bad.md"
    malformed.write_text("---\nx: [\n---\n", encoding="utf-8")
    scalar = tmp_path / "wiki" / "scalar.md"
    scalar.write_text("---\nvalue\n---\n", encoding="utf-8")
    plain = tmp_path / "wiki" / "plain.md"
    plain.write_text("body", encoding="utf-8")
    assert m._fm_at(tmp_path, "bad") == {}
    assert m._fm_at(tmp_path, "scalar") == {}
    assert m._fm_at(tmp_path, "plain") == {}
    # Warning is once per namespace.
    m._UNDECLARED_WARNED.clear()
    schema = {"partitioning": {"namespaces": {"entities": {"strategy": "by-letter"}}}}
    assert m._partition_cfg(schema, "sources") == {"strategy": "flat"}
    assert m._partition_cfg(schema, "sources") == {"strategy": "flat"}
    empty_pat, unchanged = m.make_path_rewriter({})
    assert empty_pat.search("anything") is None
    pat, repl = m.make_path_rewriter({"entities/a/old": "entities/a/new"})
    assert pat.sub(repl, "entities/a/old entities/a/missing") == \
        "entities/a/new entities/a/missing"


# ---- okengine#883: the same slug under another CASE is the same page -----------------------

def _entity(root, rel, body="---\ntype: vulnerability\n---\n"):
    p = root / "wiki" / "entities" / f"{rel}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    return p


def test_find_page_finds_an_upper_case_page_by_its_lower_case_slug(tmp_path):
    """nvd-import looked up `cve-2025-62673`, missed an agent's `CVE-2025-62673.md`, and wrote a
    lowercase duplicate every day -- which the separator guard then quarantined every day."""
    m = _mod()
    upper = _entity(tmp_path, "c/v/CVE-2025-62673")
    assert m.find_page(tmp_path, "entities", "cve-2025-62673") == upper


def test_find_page_prefers_the_exact_spelling_when_both_cases_exist(tmp_path):
    m = _mod()
    _entity(tmp_path, "c/v/CVE-2025-62673")
    lower = _entity(tmp_path, "c/cve-2025-62673")      # shallower, but the exact spelling
    assert m.find_page(tmp_path, "entities", "cve-2025-62673") == lower


def test_find_page_does_not_fold_separators(tmp_path):
    """Case is the only thing ignored: `agent_tesla` is a collision for review, never the same seat
    as `agent-tesla` (slug_identity detects it but never authorizes a merge)."""
    m = _mod()
    _entity(tmp_path, "a/agent_tesla")
    assert m.find_page(tmp_path, "entities", "agent-tesla") is None


def test_find_page_matches_case_insensitively_without_rglob_case_sensitive(tmp_path, monkeypatch):
    """Python 3.11 (still supported) has no Path.rglob(case_sensitive=...): the fallback scan must
    give the same answer."""
    m = _mod()
    upper = _entity(tmp_path, "c/v/CVE-2025-62673")
    real_rglob = pathlib.Path.rglob

    def rglob_311(self, pattern, **kwargs):
        if kwargs:
            raise TypeError("rglob() got an unexpected keyword argument 'case_sensitive'")
        return real_rglob(self, pattern)
    monkeypatch.setattr(pathlib.Path, "rglob", rglob_311)
    assert m.find_page(tmp_path, "entities", "cve-2025-62673") == upper
    assert m.find_page(tmp_path, "entities", "agent-tesla") is None


def test_find_page_fallback_scan_ignores_every_other_page(tmp_path, monkeypatch):
    """The 3.11 fallback scans EVERY page in the namespace, so the stem comparison alone decides
    what counts: pages that sort before or after the slug -- and sit deeper, so they would win the
    depth tie-break if admitted -- must never be returned."""
    m = _mod()
    upper = _entity(tmp_path, "c/v/CVE-2025-62673")
    _entity(tmp_path, "a/a/a/a/aaa-sorts-before")
    _entity(tmp_path, "z/z/z/z/zzz-sorts-after")
    real_rglob = pathlib.Path.rglob

    def rglob_311(self, pattern, **kwargs):
        if kwargs:
            raise TypeError("rglob() got an unexpected keyword argument 'case_sensitive'")
        return real_rglob(self, pattern)
    monkeypatch.setattr(pathlib.Path, "rglob", rglob_311)
    assert m.find_page(tmp_path, "entities", "cve-2025-62673") == upper
    assert m.find_page(tmp_path, "entities", "CVE-2025-62673") == upper


def test_find_page_prefers_the_exact_upper_case_spelling_over_a_deeper_lower_case_copy(tmp_path):
    """Exact-spelling preference is symmetric: an upper-case slug keeps its own page even when a
    lower-case copy sits deeper (which would otherwise win the depth tie-break)."""
    m = _mod()
    upper = _entity(tmp_path, "c/CVE-2025-62673")
    _entity(tmp_path, "c/v/e/cve-2025-62673")
    assert m.find_page(tmp_path, "entities", "CVE-2025-62673") == upper


def test_find_page_picks_one_case_variant_deterministically_when_neither_is_exact(tmp_path):
    """Two case variants of one slug already on disk is a duplicate; neither is the requested
    spelling. The choice must not depend on directory order: same depth, so the path order
    decides, and asking in any case returns the same page every run."""
    m = _mod()
    first = _entity(tmp_path, "c/v/CVE-2025-62673")
    _entity(tmp_path, "c/v/Cve-2025-62673")
    assert m.find_page(tmp_path, "entities", "cve-2025-62673") == first
    assert m.find_page(tmp_path, "entities", "cVe-2025-62673") == first


def test_write_key_never_creates_a_third_copy_beside_two_case_variants(tmp_path):
    """The seat a direct writer gets for a slug that already exists in two other cases is one of
    the existing copies, never a fresh lowercase third."""
    m = _mod()
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n")
    first = _entity(tmp_path, "c/v/CVE-2025-62673")
    _entity(tmp_path, "c/v/Cve-2025-62673")
    key = m.write_key(tmp_path, "entities", "cve-2025-62673", {"type": "vulnerability"})
    assert key == "entities/c/v/CVE-2025-62673"
    assert tmp_path / "wiki" / f"{key}.md" == first


# ---- okengine#994: a bare reference that opens a YAML flow list is a reference ---------------

@pytest.mark.parametrize(("text", "expected"), [
    ("related: [entities/a/old]", "related: [entities/a/new]"),
    ("related: [entities/a/old, entities/a/old]", "related: [entities/a/new, entities/a/new]"),
    ("see [[entities/a/old]]", "see [[entities/a/old]]"),          # a wikilink: not this rewriter's
    ("see [[entities/a/old|Old]]", "see [[entities/a/old|Old]]"),
    ("x/entities/a/old", "x/entities/a/old"),                      # a segment of a longer path
    ("-entities/a/old", "-entities/a/old"),
    ("entities/a/old-er", "entities/a/old-er"),                    # a longer slug
])
def test_the_path_rewriter_takes_a_flow_list_item_and_leaves_wikilinks(text, expected):
    m = _mod()
    pat, repl = m.make_path_rewriter({"entities/a/old": "entities/a/new"})
    assert pat.sub(repl, text) == expected


# ---- okengine#1124: one namespace walk per run, same answers as a fresh walk ------------------

def _both(m, root, slug, index):
    return m.find_page(root, "entities", slug), m.find_page(root, "entities", slug, index=index)


def test_an_index_gives_find_pages_answer_for_every_lookup_rule(tmp_path):
    """Case folding, exact-spelling preference, depth and tombstone ranking, separators and
    engine-generated files: an indexed lookup answers exactly what a fresh walk answers."""
    m = _mod()
    _entity(tmp_path, "c/v/CVE-2025-62673")
    _entity(tmp_path, "c/cve-2025-62673")
    _entity(tmp_path, "a/agent_tesla")
    _entity(tmp_path, "d/e/deep")
    _entity(tmp_path, "deep")
    _entity(tmp_path, "t/tomb", "---\ntype: vulnerability\nstatus: tombstoned\n---\n")
    _entity(tmp_path, "tomb")
    _entity(tmp_path, "i/INDEX", "# generated\n")
    index = m.NamespaceIndex(tmp_path, "entities")
    for slug in ("cve-2025-62673", "CVE-2025-62673", "agent-tesla", "agent_tesla", "deep",
                 "tomb", "index", "absent"):
        fresh, indexed = _both(m, tmp_path, slug, index)
        assert indexed == fresh, f"{slug}: index {indexed} != walk {fresh}"


def test_an_index_drops_removed_pages_and_sees_pages_it_is_told_about(tmp_path):
    m = _mod()
    gone = _entity(tmp_path, "g/gone")
    index = m.NamespaceIndex(tmp_path, "entities")
    gone.unlink()
    assert m.find_page(tmp_path, "entities", "gone", index=index) is None
    late = _entity(tmp_path, "l/late")
    assert m.find_page(tmp_path, "entities", "late", index=index) is None   # created after the walk
    index.add(late)
    index.add(late)
    assert m.find_page(tmp_path, "entities", "late", index=index) == late
    assert index.candidates("late") == [late]


def test_an_index_of_another_namespace_is_refused(tmp_path):
    m = _mod()
    _entity(tmp_path, "x/x")
    with pytest.raises(ValueError, match="not"):
        m.find_page(tmp_path, "entities", "x", index=m.NamespaceIndex(tmp_path, "cves"))


def test_an_index_of_a_missing_namespace_is_empty(tmp_path):
    m = _mod()
    index = m.NamespaceIndex(tmp_path, "entities")
    assert index.candidates("x") == [] and m.find_page(tmp_path, "entities", "x", index=index) is None


def test_write_key_uses_the_index_for_an_existing_page(tmp_path, monkeypatch):
    """write_key resolves an existing off-seat page through the run's index, not a fresh walk."""
    m = _mod()
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n")
    flat = _entity(tmp_path, "cve-2026-1")                 # not on its by-letter seat
    index = m.NamespaceIndex(tmp_path, "entities")
    calls = []
    real = pathlib.Path.rglob
    monkeypatch.setattr(pathlib.Path, "rglob",
                        lambda self, *a, **k: calls.append(self) or real(self, *a, **k))
    key = m.write_key(tmp_path, "entities", "cve-2026-1", {"type": "vulnerability"}, index=index)
    assert key == flat.relative_to(tmp_path / "wiki").as_posix()[:-3]
    assert tmp_path / "wiki" / "entities" not in calls, "write_key walked the namespace again"
