#!/usr/bin/env python3
"""Dedup pass for partition collisions (okengine#54).

When a partition-unaware writer put the same slug at more than one path (the flat root AND the
canonical shard, or a wrong-shaped shard like `security-incidents/YYYY/` vs the canonical
`YYYY/MM/`), this collapses every copy onto the ONE canonical page: union-merge the frontmatter,
keep the fullest body, delete the losers, and rewrite `[[links]]` (and bare path refs such as a
frontmatter `subject: entities/a/foo`) that pointed at a dropped path.

CASE-ONLY variants are the same page (okengine#883): `entities/c/v/CVE-x.md` beside
`entities/c/v/cve-x.md` is one subject on a case-sensitive filesystem. okf_migrate.find_page is
case-insensitive but prefers the EXACT spelling when both exist, so an agent updating one spelling
and an importer updating the other never converge on their own. Copies are therefore grouped by
their stem with CASE folded (see _case_key) and collapsed onto one canonical spelling (see
_canonical_stem). Only case is folded: separators and other characters are NOT, because
id_lib.slug_identity's folding (`ip-10-1-11-1` vs `ip-10-11-1-1`) detects collisions but never
authorizes a merge.

This is the "dedup pass" that okf_migrate.build_map deliberately HOLDS collisions back for (it
refuses to move a page onto an occupied seat). The winning path is chosen by
okf_migrate.write_key — the SAME function direct importers use — so cleanup, importer, reshard,
and drain agree and the duplication loop
cannot re-open. deployment_validate.check_partition_dups() FAILs until this has run.

Safety: bodies are union-merged by keeping the LONGEST; if two copies carry materially different
bodies the merged page is stamped `needs_review: true` and logged, so nothing is silently dropped.
Pure script / no_agent. Idempotent (a second run is a no-op). Dry-run by DEFAULT.

--apply plans each namespace and scans the vault for links OUTSIDE the exclusive corpus fence,
then, under it, rechecks every page it read or will write and publishes only if none changed
(okengine#1119): the fence never holds a whole-vault walk. A changed page is never overwritten;
the namespace is re-planned, then refused (exit 1) after APPLY_ATTEMPTS.

Env: WIKI_PATH (default /opt/vault).
Usage: dedup_partition_collisions.py [--namespace NS] [--apply]
       (no --namespace = every partitioned namespace declared by root + sub-domain schemas)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine_package  # noqa: E402
engine_package.ensure()
from okengine import corpus_transaction  # noqa: E402
import okf_migrate  # noqa: E402  — single source of the canonical-path logic
import corpus_audit_identity  # noqa: E402  — the lifecycle-field contract (okengine#1163)

_FM_RE = re.compile(r"\A---[ \t]*\n(.*?\n)---[ \t]*\n?(.*)\Z", re.S)
_UNION = frozenset({"aliases", "tags", "related", "sources", "platforms", "related_actors"})
_SKIP = {"index", "log", "README"}
# Scalars that legitimately differ between copies of the same page (stamps, counters, the review
# flag itself). Any OTHER scalar that disagrees between LIVE copies is a material conflict:
# `status: live` vs `retracted`, two different `id`s. Depth must not decide those silently
# (okengine#663 — the assessments incident: 9 of 48 duplicated records disagreed about whether a
# judgment was live or retracted, and the answer depended on which directory a consumer walked).
_VOLATILE = frozenset({
    "updated", "last_updated", "created", "modified", "last_modified", "last_modified_by",
    "maintained_by", "discovered_by", "version", "page_version", "content_hash", "sha256",
    "needs_review", "reviewed_by", "reviewed_on", "reviewed_at", "tier", "activity_tier",
})


def _scalar_conflicts(copies: list[dict]) -> dict[str, list]:
    """{field: [distinct values]} for every non-volatile, non-union scalar that LIVE copies
    disagree on. Empty values never count as a disagreement."""
    seen: dict[str, list] = {}
    for fm in copies:
        for k, v in fm.items():
            if k in _UNION or k in _VOLATILE or isinstance(v, (list, dict)) or v in (None, ""):
                continue
            vals = seen.setdefault(k, [])
            if v not in vals:
                vals.append(v)
    return {k: v for k, v in seen.items() if len(v) > 1}


_RESERVED_FOLDED = frozenset(s.lower() for s in _SKIP)
_PAGINATED_INDEX = re.compile(r"index-p\d+")


def _is_content(slug: str) -> bool:
    # generated per-directory artifacts (INDEX, paginated INDEX-p02/03, _* scaffolding) are NOT
    # addressable content — the same stem legitimately recurs in every shard dir, so they must
    # never be treated as duplicate content (matches okf_migrate.build_map's skip list).
    # Now that copies are grouped with case folded, the reserved names are matched case-folded
    # too: `Log.md`/`LOG.md` or `Index.md`/`index.md` are generated/reserved files, never a
    # duplicate page to delete. Only the EXACT reserved names (and paginated `index-pNN`) fold;
    # a real page such as `Indexing-attacks` stays content.
    folded = slug.lower()
    return not (slug.startswith("_") or slug.startswith("INDEX") or folded in _RESERVED_FOLDED
                or _PAGINATED_INDEX.fullmatch(folded))


def _case_key(stem: str) -> str:
    """The grouping key for case-only variants: each character lower-cased ONLY where that is a
    one-to-one case mapping. Deliberately not str.casefold(), which is a character fold as well
    (`ß` -> `ss`), and never a separator fold (id_lib.slug_identity): two stems share a key iff
    they have the same length and differ at most in the case of individual characters."""
    return "".join(ch if (lo := ch.lower())[1:] else lo for ch in stem)   # [1:]: lower() expanded


def _canonical_stem(stems: list[str]) -> str:
    """The surviving spelling for a group of case-only variants. Deterministic, never by mtime.

    Why this rule, rather than okf_migrate.canonical_key()/write_key(): those keys fold only the
    SHARD directories (`_letter`/`_second` lower-case them), and echo the slug they are given, so
    they place a page but cannot choose between `CVE-x` and `cve-x`. The spelling is chosen here:

      1. the fewest capitals, so the all-lowercase spelling wins whenever the group has one.
         That is the engine's identity form: id_lib.normalize_key lower-cases every id key
         (`cve:cve-2024-1234`, `entities:arxiv`), so it is the one spelling that equals the
         page's own `id` key, and it is the slug nvd-import writes for the `entities` page model
         (`cve_id.lower()`). Without an all-lowercase spelling, the fewest capitals is the
         closest to that form;
      2. then code-point order, so the choice never depends on walk order.

    Any stable choice converges now: find_page folds case, so once one spelling is left every
    writer, including one whose own slug is spelled differently (nvd-import's upper-case `cves`
    model), finds and updates it instead of minting another copy."""
    return min(stems, key=lambda s: (sum(ch.isupper() for ch in s), s))


def _same_file(a: Path, b: Path) -> bool:
    # On a case-insensitive filesystem the capitalized "loser" IS the destination file; unlinking
    # it would delete the merged page.
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _read(p: Path) -> tuple[dict, str]:
    return _parse(p.read_text(encoding="utf-8", errors="replace"))


def _parse(text: str) -> tuple[dict, str]:
    m = _FM_RE.match(text)
    if not m:
        return {}, ""
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        fm = None
    return (fm if isinstance(fm, dict) else {}), (m.group(2) or "")


def _merge_fm(copies: list[dict]) -> dict:
    """Union of every copy's frontmatter: first non-empty scalar wins; list fields in _UNION are
    unioned (order-preserving). Deterministic — copies are pre-sorted by the caller."""
    out: dict = {}
    for fm in copies:
        for k, v in fm.items():
            if v in (None, "", [], {}):
                continue
            if k in _UNION and isinstance(v, list):
                seen = {str(x).lower() for x in out.get(k, [])}
                out.setdefault(k, list(out.get(k, [])))
                for x in v:
                    if str(x).lower() not in seen:
                        seen.add(str(x).lower())
                        out[k].append(x)
            elif k not in out:
                out[k] = v
    return out


def _strip_retirement(fm: dict, own: set) -> dict:
    """A merge survivor is LIVE, so it never keeps a retirement field (okengine#1163).

    Only live copies are merged (okengine#663), but a live copy can already carry a loser's
    `tombstone_reason`/`redirect_to`, or a `superseded_by` naming the merge itself, from a pre-#663
    run: the union would carry them onto the survivor, which then redirects to itself. A
    `superseded_by` survives only on a status that names a successor and only when it points
    outside this merge."""
    out = {k: v for k, v in fm.items() if k not in corpus_audit_identity.RETIREMENT_FIELDS}
    successor = corpus_audit_identity.lifecycle_ref(out.get("superseded_by"))
    status = str(out.get("status") or "").strip().lower()
    if successor and (successor in own or status not in corpus_audit_identity.SUCCESSOR_STATUSES):
        out.pop("superseded_by")
    return out


def _namespaces(root: Path, only: str | None) -> list[str]:
    if only:
        return [only]
    return okf_migrate.partitioned_namespaces(root)


class _Plan(NamedTuple):
    """One namespace's collapse, computed from a read-only scan."""
    move_map: dict[str, str]          # dropped key -> canonical key, for the link rewrite
    review: list[str]                 # review-flagged slugs
    writes: dict[Path, str]           # canonical page -> merged content
    deletes: list[Path]               # losing copies, in publication order
    snapshot: dict[Path, str | None]  # every copy read and every seat written -> digest (None: absent)


def _digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _current(p: Path) -> str | None:
    """The page's text as the scan reads it, or None when it is absent or unreadable."""
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _read_group(paths: list[Path]) -> tuple[dict[Path, str], list[tuple[Path, str]]]:
    """Read every copy of a collision group: (texts of the readable copies, unreadable copies).

    A copy that no longer exists is simply absent from both. Any other read failure is reported,
    so the caller refuses the group instead of treating the copy as an empty page."""
    texts: dict[Path, str] = {}
    unreadable: list[tuple[Path, str]] = []
    for p in paths:
        try:
            texts[p] = p.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        except OSError as exc:
            unreadable.append((p, type(exc).__name__))
    return texts, unreadable


def plan_namespace(root: Path, ns: str) -> _Plan:
    """Plan the collapse of same-slug collisions in <ns>. Reads only: nothing is written."""
    wiki = root / "wiki"
    base = wiki / ns
    plan = _Plan({}, [], {}, [], {})
    if not base.is_dir():
        return plan
    by_slug: dict[str, list[Path]] = {}
    for p in base.rglob("*.md"):
        if not _is_content(p.stem):
            continue
        by_slug.setdefault(_case_key(p.stem), []).append(p)

    move_map, review = plan.move_map, plan.review
    for paths in by_slug.values():
        if len(paths) < 2:
            continue
        # deterministic order: deepest (most-canonical-looking) first, then lexical
        paths = sorted(paths, key=lambda p: (-len(p.parts), p.as_posix()))
        texts, unreadable = _read_group(paths)
        if unreadable:
            # An unreadable copy is unknown, not empty: merging around it would delete content
            # nobody read (unlink needs only the directory's permission). Leave the group whole.
            review.append(f"{paths[0].stem}[unreadable]")
            print(f"   unreadable: {ns} group {paths[0].stem} left unmerged; cannot read "
                  + ", ".join(f"{p.relative_to(wiki).as_posix()} ({err})"
                              for p, err in unreadable), file=sys.stdout)
            continue
        paths = [p for p in paths if p in texts]     # a copy that vanished since the walk
        if len(paths) < 2:
            continue
        parsed = [(p, *_parse(texts[p])) for p in paths]
        key_of = lambda p: p.relative_to(wiki).as_posix()[:-3]  # noqa: E731
        # A tombstone never occupies a seat and never wins a merge (okengine#663) — the same rule
        # okf_migrate.build_map applies. Only LIVE copies are merge candidates.
        live = [t for t in parsed if not okf_migrate.is_tombstoned(t[1])]
        tombs = [t for t in parsed if okf_migrate.is_tombstoned(t[1])]
        if not live:
            continue        # duplicate tombstones: redirects are load-bearing, not this drain's call
        # One spelling for the group; an exact-name group has exactly one stem already.
        slug = _canonical_stem(sorted({p.stem for p, _fm, _b in live}))
        merged_fm = _merge_fm([fm for _p, fm, _b in live])
        conflicts = _scalar_conflicts([fm for _p, fm, _b in live])
        survivor_id = str(merged_fm.get("id") or "").strip()
        live_keys = {key_of(p) for p, _fm, _b in live}
        # A REDUNDANT tombstone points at the survivor (by path or id): once the live page holds
        # the seat the redirect is superfluous, so it is a loser like any other copy. This is the
        # exact call build_map defers to the dedup pass. Anything else the tombstone points at is
        # still load-bearing: never overwritten, never merged, only reported.
        redundant, blocking = [], []
        for p, fm, _b in tombs:
            sup = str(fm.get("superseded_by") or "").strip()
            hits_survivor = bool(sup) and (sup in live_keys or (bool(survivor_id) and sup == survivor_id))
            (redundant if hits_survivor else blocking).append((p, sup))
        redundant = [p for p, _sup in redundant]
        desired = okf_migrate.desired_key(root, ns, slug, merged_fm)
        if (wiki / (desired + ".md")) in {p for p in redundant}:
            canonical = desired                      # take the seat a redundant redirect held
        elif desired not in live_keys and any(_case_key(k) == _case_key(desired) for k in live_keys):
            # the declared seat is held by a live copy in ANOTHER spelling (#883): the survivor
            # takes that seat under the canonical spelling. write_key would instead return a stale
            # flat copy that happens to carry the exact spelling (find_page prefers the exact
            # spelling over depth). A seat held in the exact spelling goes to write_key, which
            # returns it as-is.
            canonical = desired
        else:
            canonical = okf_migrate.write_key(root, ns, slug, merged_fm)   # writer/reshard contract
        # redundant tombstones ELSEWHERE point at the survivor too: retired, links rewritten below
        dest = wiki / (canonical + ".md")
        for p, sup in blocking:
            print(f"   blocked: {ns}/{slug} — tombstone {key_of(p)} points elsewhere "
                  f"({sup or '?'}); left in place", file=sys.stdout)
        if len(live) < 2 and not redundant:
            continue                                  # one live page + load-bearing redirect(s): nothing to collapse
        bodies = [b.strip() for _p, _fm, b in live if b.strip()]
        winner_body = max(bodies, key=len) if bodies else ""
        # materially different bodies among live copies -> do not silently drop; flag for review
        if len({b for b in bodies}) > 1:
            merged_fm["needs_review"] = True
            review.append(slug)
        if conflicts:
            merged_fm["needs_review"] = True
            review.append(f"{slug}[{','.join(sorted(conflicts))}]")
            print(f"   conflict: {ns}/{slug} live copies disagree on "
                  + "; ".join(f"{k}={vals}" for k, vals in sorted(conflicts.items())), file=sys.stdout)
        losers = [p for p, _fm, _b in live if p.resolve() != dest.resolve()] + redundant
        for p in losers:
            if key_of(p) != canonical:
                move_map[key_of(p)] = canonical
        merged_fm = {k: v for k, v in merged_fm.items() if v not in (None, "", [], {})}
        merged_fm = _strip_retirement(merged_fm, live_keys | {canonical, survivor_id})
        head = yaml.safe_dump(merged_fm, sort_keys=False, allow_unicode=True).rstrip()
        plan.writes[dest] = f"---\n{head}\n---\n\n{winner_body}\n"
        plan.deletes.extend(losers)
        plan.snapshot.update({p: _digest(t) for p, t in texts.items()})
        plan.snapshot.setdefault(dest, _digest(_current(dest)))
    return plan


def _publish_pages(plan: _Plan) -> int:
    """Write the planned survivors, then remove the losing copies. Returns the files removed."""
    removed = 0
    for dest, content in plan.writes.items():
        dest.parent.mkdir(parents=True, exist_ok=True)
        corpus_transaction.touch(dest)
        dest.write_text(content, encoding="utf-8")
    for p in plan.deletes:
        if not any(_same_file(p, dest) for dest in plan.writes):    # also covers p == dest
            corpus_transaction.touch(p)
            try:
                p.unlink()
                removed += 1
            except OSError as e:
                print(f"  ! remove failed {p}: {e}", file=sys.stderr)
    return removed


def dedup_namespace(root: Path, ns: str, apply: bool) -> tuple[dict[str, str], list[str], int]:
    """Collapse same-slug collisions in <ns>. Returns (move_map old_key->canonical_key for link
    rewrite, list of review-flagged slugs, count of files removed). Writes only when apply=True,
    and without the corpus fence or a recheck: main() is the fenced, rechecked entry point."""
    plan = plan_namespace(root, ns)
    return plan.move_map, plan.review, (_publish_pages(plan) if apply else 0)


def _link_rewriter(ns: str, move_map: dict[str, str]):
    """text -> (rewritten text, number of references actually rewritten)."""
    pat, repl = okf_migrate.make_rewriter(move_map, ns)
    # Bare path refs too (a frontmatter `subject: entities/c/v/CVE-x`, as reshard does since
    # okengine#336): on a case-sensitive filesystem a ref to the removed spelling would dangle.
    bare_pat, bare_repl = okf_migrate.make_path_rewriter(move_map)

    def rewrite(c: str) -> tuple[str, int]:
        if f"{ns}/" not in c:
            return c, 0
        # Count ACTUAL rewrites, not `re.subn`'s match count: make_rewriter's repl returns the link
        # UNCHANGED for any target not in move_map (every `[[ns/…]]` link is a match), so subn's
        # tally counted untouched links too — it reported ~19675 "rewrites" when 6 links changed.
        # Tally only matches whose replacement text actually differs.
        n = [0]

        def _repl(m, _r=repl, _n=n):
            out = _r(m)
            if out != m.group(0):
                _n[0] += 1
            return out

        new_c = pat.sub(_repl, c)
        new_c = bare_pat.sub(lambda m, _r=bare_repl: _repl(m, _r), new_c)
        return new_c, n[0]

    return rewrite


def _collect_link_rewrites(root: Path, ns: str, move_map: dict[str, str],
                           skip=frozenset()) -> tuple[dict[Path, tuple[str | None, str]], int]:
    """Scan the vault for references to dropped keys. Reads only. Returns
    ({page: (digest it was read at, rewritten text)}, references rewritten). `skip` holds pages
    the plan itself writes or removes."""
    if not move_map:
        return {}, 0
    rewrite = _link_rewriter(ns, move_map)
    changes: dict[Path, tuple[str | None, str]] = {}
    changed = 0
    for p in (root / "wiki").rglob("*.md"):
        if "/.git/" in p.as_posix() or p in skip:
            continue
        c = _current(p)
        if c is None:
            continue
        new_c, n = rewrite(c)
        if n and new_c != c:
            changed += n
            changes[p] = (_digest(c), new_c)
    return changes, changed


def _write_links(changes: dict[Path, tuple[str | None, str]]) -> None:
    for p, (_digest_before, new_c) in changes.items():
        corpus_transaction.touch(p)
        try:
            p.write_text(new_c, encoding="utf-8")
        except OSError as e:
            print(f"  ! link rewrite failed {p}: {e}", file=sys.stderr)


def _rewrite_links(root: Path, ns: str, move_map: dict[str, str], apply: bool) -> int:
    """Rewrite (apply=True) or count references to dropped keys, without the corpus fence."""
    changes, changed = _collect_link_rewrites(root, ns, move_map)
    if apply:
        _write_links(changes)
    return changed


# How often --apply re-plans a namespace whose pages changed between the scan and the fence.
APPLY_ATTEMPTS = 3


def _run_namespace(root: Path, ns: str, apply: bool):
    """Plan and link-scan outside the exclusive corpus fence; with apply, recheck every page the
    plan read or would write under the fence and publish only if none changed. The fence then
    holds no vault walk, so concurrent writers do not time out on it during a repair of a large
    vault. A page that changed is never overwritten: the namespace is re-planned, and refused
    after APPLY_ATTEMPTS. Returns (move_map, review, removed, links), or None when refused."""
    for attempt in range(1, APPLY_ATTEMPTS + 1):
        plan = plan_namespace(root, ns)
        changes, links = _collect_link_rewrites(root, ns, plan.move_map,
                                                skip={*plan.writes, *plan.deletes})
        # The survivor's own references to its removed copies are rewritten in the same write.
        rewrite = _link_rewriter(ns, plan.move_map)
        for dest, content in plan.writes.items():
            plan.writes[dest], n = rewrite(content)
            links += n
        if not apply or not (plan.writes or changes):
            return plan.move_map, plan.review, 0, links
        expected = {**plan.snapshot, **{p: before for p, (before, _new) in changes.items()}}
        with corpus_transaction.mutation(root, writer="dedup_partition_collisions",
                                         operation=ns, tracking="touched"):
            moved = [p for p, digest in expected.items() if _digest(_current(p)) != digest]
            if not moved:
                removed = _publish_pages(plan)
                _write_links(changes)
                return plan.move_map, plan.review, removed, links
        print(f"  ! {ns}: {len(moved)} page(s) changed after the scan (first: {moved[0]}); "
              f"nothing written, attempt {attempt}/{APPLY_ATTEMPTS}", file=sys.stderr)
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--namespace", default="")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--root", default=os.environ.get("WIKI_PATH", "/opt/vault"))
    args = ap.parse_args(argv)
    root = Path(args.root)
    mode = "APPLY" if args.apply else "DRY-RUN"

    total_dups = total_removed = total_links = 0
    all_review: list[str] = []
    refused: list[str] = []
    for ns in _namespaces(root, args.namespace.strip() or None):
        result = _run_namespace(root, ns, args.apply)
        if result is None:
            refused.append(ns)
            continue
        move_map, review, removed, links = result
        if move_map:
            print(f"{mode} {ns}: {len(move_map)} duplicate copy(ies) -> canonical"
                  f"{f', {removed} removed' if args.apply else ''}, {links} link(s) rewritten"
                  f"{f', {len(review)} flagged needs_review' if review else ''}")
            for k in list(move_map)[:6]:
                print(f"   {k}  ->  {move_map[k]}")
        total_dups += len(move_map)
        total_removed += removed
        total_links += links
        all_review += [f"{ns}/{s}" for s in review]
    print(f"dedup-partition-collisions: {mode} — {total_dups} duplicate copy(ies)"
          f"{f', {total_removed} removed' if args.apply else ' (would remove)'}, "
          f"{total_links} link(s) rewritten, {len(all_review)} needs_review")
    if all_review:
        print("  review (bodies differed, merged page stamped needs_review): "
              + ", ".join(all_review[:20]) + (" …" if len(all_review) > 20 else ""))
    if refused:
        print(f"dedup-partition-collisions: refused {', '.join(refused)} — pages kept changing "
              f"under the repair; nothing was written there. Re-run when writers are quiet.",
              file=sys.stderr)
    unreadable = [r for r in all_review if r.endswith("[unreadable]")]
    if unreadable:
        print(f"dedup-partition-collisions: {len(unreadable)} group(s) left unmerged because a "
              f"copy could not be read: {', '.join(unreadable)}. Fix the page ownership or "
              f"permissions and re-run.", file=sys.stderr)
    print(json.dumps({"wakeAgent": False}))
    return 1 if refused or unreadable else 0


if __name__ == "__main__":
    sys.exit(main())
