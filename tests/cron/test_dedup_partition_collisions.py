"""dedup-partition-collisions link-rewrite count must reflect ACTUAL rewrites, not re.subn's
match count.

Regression: make_rewriter's repl returns any link NOT in move_map unchanged, but re.subn counts
every `[[ns/…]]` match as a substitution — so the tally added untouched links too. It reported
~19,675 "links rewritten" for 2 entities when only 6 actually changed.
"""
import importlib.util
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

pytest.importorskip("yaml")
REPO = Path(__file__).resolve().parent.parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "dedup_partition_collisions", REPO / "scripts/cron/dedup_partition_collisions.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["dedup_partition_collisions"] = m
    spec.loader.exec_module(m)
    return m


def test_rewrite_links_counts_only_actual_rewrites(tmp_path):
    m = _load()
    wiki = tmp_path / "wiki"
    (wiki / "entities").mkdir(parents=True)
    # one file with FOUR [[entities/…]] links; only ONE points at a dropped (move_map) path
    (wiki / "entities" / "ref.md").write_text(
        "See [[entities/8/8220-gang]] and [[entities/0-9/7-zip]] and "
        "[[entities/a/apt29]] and [[entities/m/mirai]].\n", encoding="utf-8")
    move_map = {"entities/8/8220-gang": "entities/0-9/8220-gang"}       # exactly one real rewrite
    n = m._rewrite_links(tmp_path, "entities", move_map, apply=True)
    assert n == 1, f"expected 1 actual rewrite, got {n} (subn over-count regressed)"
    txt = (wiki / "entities" / "ref.md").read_text()
    assert "[[entities/0-9/8220-gang]]" in txt                          # the one rewrite applied
    assert "[[entities/a/apt29]]" in txt and "[[entities/m/mirai]]" in txt   # non-targets untouched


def test_rewrite_links_zero_when_no_matches(tmp_path):
    m = _load()
    wiki = tmp_path / "wiki"
    (wiki / "entities").mkdir(parents=True)
    (wiki / "entities" / "ref.md").write_text("[[entities/a/apt29]] only.\n", encoding="utf-8")
    n = m._rewrite_links(tmp_path, "entities", {"entities/8/8220-gang": "entities/0-9/8220-gang"}, apply=True)
    assert n == 0                                                        # nothing pointed at the dropped path


def test_merge_frontmatter_unions_lists_case_insensitively_and_keeps_first_scalar():
    m = _load()
    merged = m._merge_fm([
        {"type": "actor", "name": "First", "aliases": ["Qilin"], "empty": ""},
        {"name": "Second", "aliases": ["qilin", "Agenda"], "tags": ["ransomware"]},
    ])
    assert merged == {
        "type": "actor",
        "name": "First",
        "aliases": ["Qilin", "Agenda"],
        "tags": ["ransomware"],
    }


def test_namespaces_reads_root_and_subdomain_partition_schemas(tmp_path):
    m = _load()
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities:\n      strategy: by-letter\n"
        "    flat-pages:\n      strategy: flat\n")
    sub = tmp_path / "wiki" / "intel"
    sub.mkdir(parents=True)
    (sub / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    reports:\n      strategy: by-date\n")
    assert m._namespaces(tmp_path, None) == ["entities", "intel/reports"]
    assert m._namespaces(tmp_path, "chosen") == ["chosen"]


def test_main_dry_run_then_apply_merges_deletes_rewrites_and_is_idempotent(tmp_path):
    m = _load()
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities:\n      strategy: by-letter\n")
    entities = tmp_path / "wiki" / "entities"
    (entities / "q").mkdir(parents=True)
    flat = entities / "qilin.md"
    shard = entities / "q" / "qilin.md"
    flat.write_text("---\ntype: actor\naliases: [Agenda]\n---\n\nShort.\n")
    shard.write_text("---\ntype: actor\naliases: [Gold Feather]\n---\n\nA materially longer body.\n")
    ref = tmp_path / "wiki" / "ref.md"
    ref.write_text("See [[entities/qilin]].\n")

    with redirect_stdout(io.StringIO()) as out:
        assert m.main(["--root", str(tmp_path)]) == 0
    assert "DRY-RUN" in out.getvalue()
    assert flat.exists() and "[[entities/qilin]]" in ref.read_text()

    with redirect_stdout(io.StringIO()) as out:
        assert m.main(["--root", str(tmp_path), "--apply"]) == 0
    assert not flat.exists()
    merged = shard.read_text()
    assert "Agenda" in merged and "Gold Feather" in merged
    assert "needs_review: true" in merged
    assert "A materially longer body." in merged
    assert "[[entities/q/qilin]]" in ref.read_text()
    assert "1 removed" in out.getvalue()

    with redirect_stdout(io.StringIO()) as out:
        assert m.main(["--root", str(tmp_path), "--apply"]) == 0
    assert "0 duplicate copy(ies)" in out.getvalue()


def test_read_namespace_and_missing_content_edges(tmp_path):
    m = _load()
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    assert m._namespaces(empty_root, None) == []
    plain = tmp_path / "plain.md"
    plain.write_text("body")
    assert m._read(plain) == ({}, "")
    malformed = tmp_path / "bad.md"
    malformed.write_text("---\n[\n---\nbody")
    assert m._read(malformed) == ({}, "body")
    assert m.dedup_namespace(tmp_path, "entities", apply=True) == ({}, [], 0)

    (tmp_path / "schema.yaml").write_text("[")
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    ordinary = wiki / "ordinary"
    ordinary.mkdir()
    bad_domain = wiki / "bad-domain"
    bad_domain.mkdir()
    (bad_domain / "schema.yaml").write_text("[")
    assert m._namespaces(tmp_path, None) == []


def test_generated_pages_unlink_and_link_io_failures(tmp_path, monkeypatch, capsys):
    m = _load()
    root = tmp_path
    base = root / "wiki/entities"
    (base / "a").mkdir(parents=True)
    for name in ("INDEX.md", "_generated.md"):
        (base / name).write_text("ignored")
        (base / "a" / name).write_text("ignored")
    for path in (base / "same.md", base / "a/same.md"):
        path.write_text("---\ntype: actor\n---\nsame body\n")
    monkeypatch.setattr(m.okf_migrate, "write_key", lambda *_a: "entities/a/same")
    original_unlink = Path.unlink
    monkeypatch.setattr(
        Path, "unlink",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("denied"))
        if self == base / "same.md" else original_unlink(self, *a, **k),
    )
    move_map, review, removed = m.dedup_namespace(root, "entities", apply=True)
    assert move_map and review == [] and removed == 0
    assert "remove failed" in capsys.readouterr().err

    git = root / "wiki/.git/ref.md"
    git.parent.mkdir()
    git.write_text("[[entities/same]]")
    unreadable = root / "wiki/unreadable.md"
    unreadable.write_text("[[entities/same]]")
    write_fail = root / "wiki/write-fail.md"
    write_fail.write_text("[[entities/same]]")
    original_read = Path.read_text
    original_write = Path.write_text
    monkeypatch.setattr(
        Path, "read_text",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("race"))
        if self == unreadable else original_read(self, *a, **k),
    )
    monkeypatch.setattr(
        Path, "write_text",
        lambda self, *a, **k: (_ for _ in ()).throw(OSError("readonly"))
        if self == write_fail else original_write(self, *a, **k),
    )
    assert m._rewrite_links(root, "entities", move_map, apply=True) >= 1
    assert "link rewrite failed" in capsys.readouterr().err
    # Dry-run counts the same rewrite without entering the writer.
    assert m._rewrite_links(root, "entities", move_map, apply=False) >= 1


def test_apply_publishes_deletions_and_references_to_incremental_projector(tmp_path):
    import os
    import subprocess
    from okengine.projection import projector

    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities: {strategy: by-letter}\n")
    folder = tmp_path / "wiki/entities/a"
    folder.mkdir(parents=True)
    for path, body in [(folder / "alpha.md", "Longer text"), (folder.parent / "alpha.md", "Old")]:
        path.write_text(f"---\nid: alpha\ntype: actor\n---\n{body}\n")
    (tmp_path / "wiki/ref.md").write_text("[[entities/alpha]]")
    command = [sys.executable, str(REPO / "scripts/cron/dedup_partition_collisions.py")]
    env = {"PATH": os.environ["PATH"], "WIKI_PATH": str(tmp_path)}
    subprocess.run(command, env=env, cwd=tmp_path, check=True, timeout=15)
    assert projector.corpus_epoch(tmp_path) == 0
    subprocess.run([*command, "--apply"], env=env, cwd=tmp_path, check=True, timeout=15)
    assert not (folder.parent / "alpha.md").exists()
    assert projector.journal_delta(tmp_path, 0) == (1, {
        "wiki/entities/alpha.md", "wiki/entities/a/alpha.md", "wiki/ref.md"})


# ------------------------------------------- the fence holds no whole-vault scan (#1119 F10)


def _collision_vault(tmp_path):
    (tmp_path / "schema.yaml").write_text(
        "partitioning:\n  namespaces:\n    entities:\n      strategy: by-letter\n")
    entities = tmp_path / "wiki" / "entities"
    (entities / "q").mkdir(parents=True)
    flat, shard = entities / "qilin.md", entities / "q" / "qilin.md"
    flat.write_text("---\ntype: actor\naliases: [Agenda]\n---\n\nShort.\n")
    shard.write_text("---\ntype: actor\n---\n\nA longer body that links [[entities/qilin]].\n")
    ref = tmp_path / "wiki" / "ref.md"
    ref.write_text("See [[entities/qilin]].\n")
    return flat, shard, ref


def _fence_hook(m, monkeypatch, on_enter):
    """Run on_enter(attempt) each time the exclusive corpus fence is entered."""
    from contextlib import contextmanager
    real = m.corpus_transaction.mutation
    entries = []

    @contextmanager
    def fenced(*args, **kwargs):
        with real(*args, **kwargs):
            entries.append(1)
            on_enter(len(entries))
            yield

    monkeypatch.setattr(m.corpus_transaction, "mutation", fenced)
    return entries


def test_apply_walks_the_vault_only_outside_the_corpus_fence(tmp_path, monkeypatch):
    m = _load()
    flat, shard, ref = _collision_vault(tmp_path)
    inside = []
    original = Path.rglob

    def rglob(self, *args, **kwargs):
        if (tmp_path / ".okengine/corpus/active.json").exists():
            inside.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", rglob)
    entries = _fence_hook(m, monkeypatch, lambda _n: None)
    with redirect_stdout(io.StringIO()):
        assert m.main(["--root", str(tmp_path), "--apply"]) == 0
    assert entries == [1]
    assert inside == [], f"whole-tree walk under the exclusive fence: {inside}"
    assert not flat.exists()
    assert "[[entities/q/qilin]]" in ref.read_text()
    # the survivor's own link to the removed copy is rewritten in the same publication
    assert "links [[entities/q/qilin]]" in shard.read_text()


@pytest.mark.parametrize("victim", ["ref", "flat"])
def test_apply_retries_when_a_page_changes_between_scan_and_fence(tmp_path, monkeypatch, victim):
    m = _load()
    flat, shard, ref = _collision_vault(tmp_path)
    page = {"ref": ref, "flat": flat}[victim]

    def edit_once(attempt):
        if attempt == 1:     # a citation edit, or a new alias on the losing copy
            page.write_text(page.read_text().replace("Agenda", "Agenda, Water Galura")
                            + "Concurrent edit.\n")

    entries = _fence_hook(m, monkeypatch, edit_once)
    with redirect_stdout(io.StringIO()):
        assert m.main(["--root", str(tmp_path), "--apply"]) == 0
    assert len(entries) == 2                     # refused once, re-planned, then published
    assert not flat.exists()
    assert "[[entities/q/qilin]]" in ref.read_text()
    if victim == "ref":
        assert ref.read_text().endswith("Concurrent edit.\n")
    else:
        assert "Water Galura" in shard.read_text()   # the edit merged, not lost


def test_apply_refuses_and_writes_nothing_while_pages_keep_changing(tmp_path, monkeypatch,
                                                                     capsys):
    m = _load()
    flat, shard, ref = _collision_vault(tmp_path)

    def edit_every_time(attempt):
        ref.write_text(ref.read_text() + f"Edit {attempt}.\n")

    entries = _fence_hook(m, monkeypatch, edit_every_time)
    before = {p: p.read_text() for p in (flat, shard)}
    assert m.main(["--root", str(tmp_path), "--apply"]) == 1
    assert len(entries) == m.APPLY_ATTEMPTS
    assert {p: p.read_text() for p in (flat, shard)} == before      # nothing published
    assert "[[entities/qilin]]" in ref.read_text()                  # never overwritten
    assert ref.read_text().endswith(f"Edit {m.APPLY_ATTEMPTS}.\n")
    captured = capsys.readouterr()
    assert "refused" in captured.err and "entities" in captured.err


def test_apply_with_nothing_to_collapse_never_takes_the_fence(tmp_path, monkeypatch):
    m = _load()
    flat, shard, ref = _collision_vault(tmp_path)
    flat.unlink()
    entries = _fence_hook(m, monkeypatch, lambda _n: None)
    with redirect_stdout(io.StringIO()):
        assert m.main(["--root", str(tmp_path), "--apply"]) == 0
    assert entries == []


def _fail_read_for(monkeypatch, victim: Path, exc: OSError) -> None:
    """Make reading one page fail as it would for a root-owned 0600 file (root can read those, so a
    chmod fixture would not hold under the root mutation lane)."""
    original = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == victim:
            raise exc
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


def test_apply_never_deletes_a_copy_it_could_not_read(tmp_path, monkeypatch, capsys):
    m = _load()
    flat, shard, ref = _collision_vault(tmp_path)
    before = {p: p.read_text() for p in (flat, shard, ref)}
    _fail_read_for(monkeypatch, flat, PermissionError(13, "Permission denied"))
    out = io.StringIO()
    with redirect_stdout(out):
        assert m.main(["--root", str(tmp_path), "--apply"]) == 1, "an unreadable group must fail the run"
    monkeypatch.undo()
    assert "1 group(s) left unmerged because a copy could not be read: entities/qilin[unreadable]" \
        in capsys.readouterr().err
    assert {p: p.read_text() for p in before} == before, "an unreadable duplicate was merged away"
    assert "unreadable: entities group qilin left unmerged" in out.getvalue()
    assert "entities/qilin.md (PermissionError)" in out.getvalue()


def test_plan_flags_an_unreadable_group_for_review_and_plans_nothing(tmp_path, monkeypatch):
    m = _load()
    flat, _shard, _ref = _collision_vault(tmp_path)
    _fail_read_for(monkeypatch, flat, OSError(5, "Input/output error"))
    with redirect_stdout(io.StringIO()):
        plan = m.plan_namespace(tmp_path, "entities")
    assert plan.review == ["qilin[unreadable]"]
    assert (plan.writes, plan.deletes, plan.move_map) == ({}, [], {})


def test_a_copy_that_vanished_after_the_walk_is_dropped_not_refused(tmp_path, monkeypatch):
    m = _load()
    flat, shard, _ref = _collision_vault(tmp_path)
    _fail_read_for(monkeypatch, flat, FileNotFoundError(2, "No such file or directory"))
    with redirect_stdout(io.StringIO()):
        plan = m.plan_namespace(tmp_path, "entities")
    assert plan.review == [] and (plan.writes, plan.deletes) == ({}, [])


def test_read_group_separates_vanished_and_unreadable_copies(tmp_path, monkeypatch):
    m = _load()
    ok, gone, bad = (tmp_path / n for n in ("ok.md", "gone.md", "bad.md"))
    ok.write_text("body")
    bad.write_text("secret")
    _fail_read_for(monkeypatch, bad, PermissionError(13, "Permission denied"))
    texts, unreadable = m._read_group([ok, gone, bad])
    assert texts == {ok: "body"}
    assert unreadable == [(bad, "PermissionError")]


def _sorted_walk(monkeypatch) -> None:
    """Walk in path order, so which collision group is planned first is deterministic."""
    original = Path.rglob
    monkeypatch.setattr(Path, "rglob", lambda self, *a, **k: sorted(original(self, *a, **k)))


@pytest.mark.parametrize("exc", [PermissionError(13, "Permission denied"),
                                 FileNotFoundError(2, "No such file or directory")])
def test_a_skipped_group_does_not_stop_the_groups_planned_after_it(tmp_path, monkeypatch, exc):
    m = _load()
    flat, _shard, _ref = _collision_vault(tmp_path)
    entities = tmp_path / "wiki/entities"
    (entities / "a").mkdir()
    early_deep, early_flat = entities / "a/aaa.md", entities / "aaa.md"
    for page in (early_deep, early_flat):
        page.write_text("---\ntype: actor\n---\n\nbody\n")
    _sorted_walk(monkeypatch)
    # The canonical copy fails: what remains of the group is one misfiled copy, never moved.
    _fail_read_for(monkeypatch, early_deep, exc)
    with redirect_stdout(io.StringIO()):
        plan = m.plan_namespace(tmp_path, "entities")
    assert plan.deletes == [flat], "the readable group after the skipped one was not planned"
    assert set(plan.writes) == {entities / "q/qilin.md"}
    assert "entities/aaa" not in plan.move_map


def test_an_unreadable_case_variant_group_is_reported_by_its_canonical_copy(tmp_path, monkeypatch):
    m = _load()
    entities = tmp_path / "wiki/entities"
    (entities / "q").mkdir(parents=True)
    deep, upper = entities / "q/qilin.md", entities / "Qilin.md"
    for page in (deep, upper):
        page.write_text("---\ntype: actor\n---\n\nbody\n")
    _fail_read_for(monkeypatch, upper, PermissionError(13, "Permission denied"))
    out = io.StringIO()
    with redirect_stdout(out):
        plan = m.plan_namespace(tmp_path, "entities")
    assert plan.review == ["qilin[unreadable]"]
    assert "unreadable: entities group qilin left unmerged" in out.getvalue()
