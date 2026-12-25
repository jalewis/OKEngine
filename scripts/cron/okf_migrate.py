#!/usr/bin/env python3
"""OKF hierarchical migration — bulk, link-preserving namespace reorganization.

Replicates the semantics of IWE's `iwe rename` (move file + rewrite every [[reference]]) but
as a SINGLE O(n) pass over the corpus, because per-file `iwe rename` rebuilt the
graph each call (~13s on 40k = infeasible at scale). The engine no longer runs IWE (#651):
the validator is the reference count, which must be unchanged before and after a move.

Target layout is CONFIG-DRIVEN: the governing schema.yaml's `partitioning` block
(inherited from base-schema — entities: by-letter `entities/{L}/{slug}`, sources:
by-date). The mover normalizes BOTH flat pages and pages nested in a
NON-CANONICAL layout (okengine#165: a vault imported through the old by-type
Phase-1 target carries `entities/{type}/[{L}/]{slug}` trees — those re-nest to
the canonical key). Only canonical-typed pages move; ambiguous/typeless ones
stay put for the classify drains. Oversized letter buckets are reshard_oversized's
job afterwards, not this mover's.

Collision guard (okengine#165): a page whose canonical destination ALREADY holds a
different file does NOT move — it is reported as a duplicate-slug collision for
the dedup pass (true-dup merge or slug disambiguation) and the migration stays
safe to run in any order relative to dedup.

Link forms handled: [[entities/slug]], [[entities/slug|alias]],
[[entities/slug#heading]], [[entities/slug#heading|alias]] — the key segment is
rewritten, alias/heading preserved.

Usage:
  okf_migrate.py --namespace entities [--apply] [--root /opt/vault]
Default is dry-run. Writes are best-effort per file; PermissionError files are
reported (handle non-owned files in a second pass as their owner).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import yaml

_FM_RE = re.compile(r"\A---[ \t]*\n(.*?\n)---[ \t]*(?:\n|\Z)", re.S)

_SCHEMA_CACHE: dict[str, dict] = {}


def _load_schema(sp: Path) -> dict:
    k = str(sp)
    if k not in _SCHEMA_CACHE:
        try:
            _SCHEMA_CACHE[k] = yaml.safe_load(sp.read_text(encoding="utf-8")) or {}
        except Exception:
            _SCHEMA_CACHE[k] = {}
    return _SCHEMA_CACHE[k]


def _governing_schema(root: Path, namespace: str) -> dict:
    """The schema governing wiki/<namespace>/ — a sub-domain's own schema.yaml if it has one
    (walking UP), else the DEPLOYMENT'S EFFECTIVE schema at the vault root.

    At the root the COMPOSED artifact wins over the pack's raw `schema.yaml`
    (okengine#515). For a composed/bundle pack the composition is what the write path
    enforces, and a namespace declared only there was invisible here: on one live
    deployment the pack's own schema declared partitioning for four namespaces and omitted
    `sources`, so `_partition_cfg` fell back to its `flat` default, `_new_key` returned
    None, and this mover reported "0 files to move" — truthfully — while 44k source pages
    accumulated across five partition shapes with nothing normalizing them. Reshelve had
    been a silent no-op for that namespace for as long as the pack had been composed. The
    composed schema declares `sources: by-date`, which the write path was already using.
    """
    cur = root / "wiki" / namespace
    while cur != root and cur.parent != cur:
        sp = cur / "schema.yaml"
        if sp.is_file():
            return _load_schema(sp)
        cur = cur.parent
    return _root_schema(root)


def _root_schema(root: Path) -> dict:
    """The deployment's EFFECTIVE schema at the vault root: the composed artifact wins over
    the pack's raw `schema.yaml`.

    Sole owner of that precedence rule. It used to be inline above while `reshelve.py` kept
    its OWN reader of `root/schema.yaml` for enumerating namespaces, so fixing the mover left
    its only caller still blind: reshelve enumerated the four namespaces the raw schema
    declared, `sources` was not among them, and the drain ran to completion reporting success
    without ever passing that namespace to the mover (okengine#519).
    """
    for sp in (root / ".okengine" / "composed-schema.yaml", root / "schema.yaml"):
        if sp.is_file():
            return _load_schema(sp)
    return {}


def partitioned_namespaces(root: Path) -> list[str]:
    """Every non-flat namespace in the vault — root-level per the EFFECTIVE root schema, plus
    each sub-domain's own. What a whole-vault drain should iterate; resolved through the same
    precedence the mover itself uses, so the two cannot disagree about what exists."""
    out: list[str] = []

    def add(schema: dict, prefix: str) -> None:
        for leaf, cfg in ((schema.get("partitioning") or {}).get("namespaces") or {}).items():
            if (cfg or {}).get("strategy", "flat") == "flat":
                continue
            ns = f"{prefix}{leaf}"
            out.append(ns)

    add(_root_schema(root), "")
    wiki = root / "wiki"
    if wiki.is_dir():
        for sd in sorted(p for p in wiki.iterdir() if p.is_dir()):
            if (sd / "schema.yaml").is_file():
                add(_load_schema(sd / "schema.yaml"), f"{sd.name}/")
    return out


_UNDECLARED_WARNED: set = set()


def _partition_cfg(schema: dict, namespace: str) -> dict:
    # config keys are leaf namespace names (entities/sources/...), even for sub-domains.
    leaf = namespace.split("/")[-1]
    declared = (schema.get("partitioning") or {}).get("namespaces") or {}
    if leaf in declared:
        return declared[leaf]
    # An UNDECLARED namespace is a gap, not a policy. Genuinely-flat namespaces are
    # declared explicitly (`predictions: {strategy: flat}`), so falling silently back to
    # flat here is how a missing declaration became "already correctly placed" and this
    # mover went quietly idle (okengine#515). Still defaults to flat — changing placement
    # on an undeclared namespace would be worse — but says so, once, per schema+namespace.
    if declared and leaf not in _UNDECLARED_WARNED:
        _UNDECLARED_WARNED.add(leaf)
        print(f"okf_migrate: WARNING namespace {leaf!r} has no `partitioning.namespaces` "
              f"entry in the governing schema (declares: {', '.join(sorted(declared))}) — "
              "treating it as flat, so NOTHING will be re-filed for it. Declare it "
              "explicitly if that is intended.", file=sys.stderr)
    return {"strategy": "flat"}


def is_tombstoned(fm: dict | None) -> bool:
    """The engine-wide spelling of "retired" — identical to canonical_assemble, corpus_audit
    and the dedup tools, so every consumer agrees on what is LIVE. Disagreeing about that is
    its own bug class: reid reported 16,031 outstanding duplicates the dedup had already
    resolved because it counted retired pages (okengine#516)."""
    return str((fm or {}).get("status") or "").strip().lower() == "tombstoned"


def _fm_at(root: Path, key: str) -> dict:
    """Frontmatter of the page at a wiki-relative key (no .md), or {}."""
    try:
        mt = _FM_RE.match((root / "wiki" / (key + ".md")).read_text(
            encoding="utf-8", errors="replace"))
    except OSError:
        return {}
    if not mt:
        return {}
    try:
        fm = yaml.safe_load(mt.group(1))
    except Exception:
        return {}
    return fm if isinstance(fm, dict) else {}


def classify_collisions(root: Path, collisions: list[tuple[str, str]]) -> dict[str, list]:
    """Why each held-back collision could not be placed (okengine#520).

    A bare count reads as one undifferentiated backlog. These are three different problems
    with three different owners:

    ``redundant_tombstone`` — the seat holds a tombstone whose ``superseded_by`` IS the page
      trying to move in. Provably redundant: once the survivor occupies that path, a link
      landing there reaches the survivor instead of a redirect pointing at it. Resolvable —
      but by the dedup pass, because retiring a duplicate is not a placement decision and
      this mover does not delete.
    ``blocked_by_tombstone`` — the seat holds a tombstone pointing somewhere ELSE. Its redirect
      is still load-bearing for a different page, so the seat is not free.
    ``live_conflict`` — two live pages want one seat. The genuine duplicate-slug case
      okengine#165 describes, and the dedup pass's job.

    ``superseded_by`` is matched as a PATH first and an id second, because a path is what this
    engine actually writes: `dedup_sources_by_url` stores `survivor_rel` and
    `write_server._tombstone` runs the value through `_safe()`, a path sanitiser. Measured on a
    live vault, 15,978 of 16,061 values are path-shaped. Comparing only against the mover's id —
    as this did first — matched just the 83-value minority and misfiled two genuinely redundant
    seats as unresolvable. Both forms are accepted rather than one being declared correct: the
    field has no schema definition to appeal to, so tolerating what the corpus contains beats
    asserting a convention it does not follow.
    """
    out: dict[str, list] = {"redundant_tombstone": [], "blocked_by_tombstone": [],
                            "live_conflict": []}
    for cur, new in collisions:
        occupant = _fm_at(root, new)
        if not is_tombstoned(occupant):
            out["live_conflict"].append((cur, new))
            continue
        superseded = str(occupant.get("superseded_by") or "").strip()
        mover_id = str(_fm_at(root, cur).get("id") or "").strip()
        redundant = bool(superseded) and (superseded == cur
                                          or (bool(mover_id) and superseded == mover_id))
        out["redundant_tombstone" if redundant else "blocked_by_tombstone"].append((cur, new))
    return out


def _letter(slug: str) -> str:
    c = slug[0].lower() if slug else "_"
    return c if c.isalpha() else ("0-9" if c.isdigit() else "_")


def _ym(slug: str, fm: dict, date_field: str = "published") -> tuple[str, str] | None:
    """(year, month) from the configured date field (preferred) or filename date.
    None if no real date — those pages stay flat (no fabrication)."""
    pub = str((fm or {}).get(date_field) or "")
    for cand, pat in ((pub, r"\D*(\d{4})-(\d{2})"),
                      (slug, r"^(\d{4})-(\d{2})"),
                      (slug, r"(?:^|-)(\d{4})-(\d{2})(?:-|$)")):
        m = re.search(pat, cand)
        if m:
            y, mo = m.group(1), m.group(2)
            if "2000" <= y <= "2099" and "01" <= mo <= "12":
                return y, mo
    return None


def _new_key(namespace: str, slug: str, fm: dict, pcfg: dict, canonical: set) -> str | None:
    """Config-driven target key for a page, per the namespace's partition strategy."""
    strat = pcfg.get("strategy", "flat")
    if strat == "flat":
        return None
    if strat == "by-letter":
        return f"{namespace}/{_letter(slug)}/{slug}"
    if strat == "by-date":
        ym = _ym(slug, fm, pcfg.get("date_field", "published"))
        return f"{namespace}/{ym[0]}/{ym[1]}/{slug}" if ym else None
    if strat == "by-type":
        t = str((fm or {}).get("type") or "").strip()
        if t not in canonical:
            return None  # unknown/typeless — stays flat for classification
        if t in set(pcfg.get("sharded_types") or []):
            return f"{namespace}/{t}/{_letter(slug)}/{slug}"
        return f"{namespace}/{t}/{slug}"
    # An UNRECOGNIZED strategy (a typo like `by_date`, or an invented `by-year`) silently degraded to
    # flat here while every 'is this partitioned?' matcher tests `strategy != "flat"` and treats it as
    # partitioned — so the drain reshelved by one rule and the flat fallback wrote by another, forking
    # canonicals (invariant-audit #25). Fail LOUD; framework_validate gates it before deploy.
    raise ValueError(f"unknown partition strategy {strat!r} for namespace {namespace!r} "
                     f"(valid: flat, by-letter, by-date, by-type)")


# ── public helpers for no_agent importers (okengine#54) ──────────────────────
# A no_agent importer must write each page where the reshelve drain would file it, and merge
# against the page WHEREVER it currently sits — not probe only the flat root and re-create a
# stale duplicate every cycle (the KEV/NVD double-count). Both share okf_migrate as the SINGLE
# source of the path logic, so importer and drain can never disagree and re-open the loop.

def is_partitioned(root: Path, namespace: str) -> bool:
    """Whether <namespace> declares a non-flat partition strategy in its governing schema — so a
    shared writer can route partitioned pages through canonical_key while leaving flat namespaces'
    paths (which may legitimately carry sub-segments) untouched."""
    return _partition_cfg(_governing_schema(root, namespace), namespace).get(
        "strategy", "flat") != "flat"


def canonical_key(root: Path, namespace: str, slug: str, fm: dict | None = None) -> str:
    """Wiki-relative key (no .md) where <namespace>/<slug> canonically lives, per the governing
    schema.yaml `partitioning`. Falls back to the flat `namespace/slug` exactly where reshelve
    leaves an un-bucketable page (flat strategy, or by-date with no usable date_field) — so the
    importer's destination always agrees with the drain."""
    schema = _governing_schema(root, namespace)
    pcfg = _partition_cfg(schema, namespace)
    canonical = set((schema.get("types") or {}).keys())
    return _new_key(namespace, slug, fm or {}, pcfg, canonical) or f"{namespace}/{slug}"


class NamespaceIndex:
    """One walk of a namespace, shared by every ``find_page`` lookup of a run (okengine#1124).

    ``find_page`` walks the whole namespace per call. An importer that resolves thousands of slugs
    in a 70,000-page namespace spent its whole budget walking it (the NVD import timed out daily).
    The index records each page path under its case-folded stem once; a lookup then re-checks that
    the path still exists, so a page moved or removed mid-run drops out exactly as it would from a
    fresh walk. A page created after the walk is invisible unless the caller ``add``s it, so a
    writer adds each page it creates."""

    def __init__(self, root: Path, namespace: str):
        self.base = Path(root) / "wiki" / namespace
        self._stems: dict[str, list[Path]] = {}
        if self.base.is_dir():
            for path in self.base.rglob("*.md"):
                self._stems.setdefault(path.stem.casefold(), []).append(path)

    def candidates(self, slug: str) -> list[Path]:
        return [p for p in self._stems.get(slug.casefold(), []) if p.is_file()]

    def add(self, path: Path) -> None:
        path = Path(path)
        known = self._stems.setdefault(path.stem.casefold(), [])
        if path not in known:
            known.append(path)


def find_page(root: Path, namespace: str, slug: str, *,
              index: NamespaceIndex | None = None) -> Path | None:
    """The existing page file for <namespace>/<slug>, wherever it currently sits under the
    namespace — the canonical shard OR a stale flat/non-canonical location — so an importer can
    merge in place instead of duplicating (and so NVD enrichment can actually FIND a sharded KEV
    page). None if absent. When more than one copy exists (the okengine#54 bug), the DEEPEST path
    wins deterministically: the sharded canonical outranks a flat root copy, so repeated runs
    converge on the canonical seat rather than ping-ponging."""
    base = root / "wiki" / namespace
    if index is not None and index.base != base:
        raise ValueError(f"index covers {index.base}, not {base}")
    if not base.is_dir():
        return None
    # Case-insensitive (okengine#883): the importer's canonical slug is lowercase, but a page an
    # agent wrote as `CVE-2025-62673.md` IS that page. An exact-stem match missed it, so nvd-import
    # re-created a lowercase copy daily and the separator guard quarantined it daily. An exact match
    # still wins; only case is ignored -- separators are NOT folded (slug_identity detects those
    # collisions but never authorizes treating them as one page).
    folded = slug.casefold()
    if index is not None:
        candidates = index.candidates(slug)
    else:
        try:
            candidates = base.rglob(f"{slug}.md", case_sensitive=False)
        except TypeError:  # Python < 3.12 has no case_sensitive; the stem filter below decides
            candidates = base.rglob("*.md")
    # Never an engine-GENERATED file (okengine#997): folding case made `index` resolve to the
    # deepest generated INDEX.md, and the writer overwrote it. And a RESERVED stem matches only its
    # exact case: `health` is never the root-style `HEALTH.md`, whatever directory it sits in.
    sv = _reserved_contract()
    exact_only = sv.is_reserved_basename(f"{slug}.md")
    hits = [p for p in candidates if p.stem.casefold() == folded
            and not sv.is_engine_generated(p.name) and (p.stem == slug or not exact_only)]
    if not hits:
        return None
    exact = [p for p in hits if p.stem == slug]
    hits = exact or hits
    # A LIVE copy outranks any tombstone regardless of depth (okengine#663): a retired page never
    # holds a seat (build_map), so an importer's update must land on the live page, not be routed
    # INTO a deeper tombstone. A lone tombstone is still returned so callers can see the slug is
    # retired (the write path refuses to resurrect it).
    return sorted(hits, key=lambda p: (is_tombstoned(_fm_at(root, p.relative_to(root / "wiki").as_posix()[:-3])),
                                       -len(p.parts), p.as_posix()))[0]


def _day(slug: str, fm: dict) -> str:
    """Day-of-month reshard segment (reshard_by: day) — published date, else filename date, else 00."""
    m = re.search(r"\d{4}-\d{2}-(\d{2})", str((fm or {}).get("published") or "")) \
        or re.match(r"\d{4}-\d{2}-(\d{2})", slug)
    return m.group(1) if m else "00"


def _second(slug: str, fm: dict | None = None) -> str:
    """Second-letter reshard segment (reshard_by: second-letter). `fm` unused — uniform keyfn sig."""
    s = slug.lower()
    return s[1] if len(s) > 1 and s[1].isalnum() else "_"


_RESHARD_SEG = {"day": _day, "second-letter": _second}


def reshard_seg(reshard_by: str, slug: str, fm: dict) -> "str | None":
    """The segment reshard_oversized inserts between the canonical bucket and the slug when it splits
    an oversized leaf. THE single source of the reshard-key logic — build_map and reshard_oversized
    both call it, so a valid split can't be silently reverted by the drain (okengine#54 spirit).
    None for a namespace with no/unknown reshard_by."""
    fn = _RESHARD_SEG.get(reshard_by)
    return fn(slug, fm) if fn else None


def desired_key(root: Path, namespace: str, slug: str, fm: dict | None = None) -> str:
    """The seat the declared strategy WANTS for <namespace>/<slug> (canonical key + reshard
    segment), ignoring what currently sits on disk. write_key layers the on-disk convergence
    rules on top; the dedup pass uses this directly to decide whether a seat held by a
    redundant tombstone may be taken (okengine#663)."""
    root = Path(root)
    fm = fm or {}
    base_key = canonical_key(root, namespace, slug, fm)
    pcfg = _partition_cfg(_governing_schema(root, namespace), namespace)
    seg = reshard_seg(pcfg.get("reshard_by"), slug, fm)
    return f"{base_key.rsplit('/', 1)[0]}/{seg}/{slug}" if seg else base_key


# ── reserved basenames (okengine#997) ────────────────────────────────────────────────────────
# A page minted under a name the OKF contract reserves (`health.md`, `index.md`, …) or under a
# dot-leading name is a page nothing can maintain or list: the write path refuses the name, and the
# validator, id-index and INDEX builders skip it. Two live pages were minted that way. The reserved
# set is NOT restated here — it is read from tools/schema_validator, the source the write path's
# refusal is already bound to (test_write_refusal_covers_validator_conformance_exemption), so the
# minting guard cannot drift from the refusal it exists to avoid.

_RESERVED_CONTRACT = None


def _import_paths() -> None:
    """Make `tools.schema_validator` importable when this file is loaded BY PATH: the engine root
    (a checkout or a pack's cron env) and the gateway's baked `/opt/hermes`, appended so an
    installed copy always wins; plus the `okengine` package the validator imports."""
    here = Path(__file__).resolve().parent
    for p in (str(here), str(here.parent.parent), "/opt/hermes"):
        if p not in sys.path:
            sys.path.append(p)
    try:
        import engine_package
    except ModuleNotFoundError:     # a wheel install ships no bootstrap: okengine is installed there
        return
    engine_package.ensure()


def _reserved_contract():
    """The `tools.schema_validator` module — imported lazily, so a consumer that never mints keeps
    importing this module with no new dependency, and FAILING LOUD (never open) if it is absent
    or predates the shared predicate.

    In a checkout or image layout (`<root>/scripts/cron/okf_migrate.py` beside `<root>/tools/`)
    the sibling validator IS this version, so it is put first when nothing has imported `tools`
    yet: a host venv carries a stale installed `tools` that would otherwise shadow it."""
    global _RESERVED_CONTRACT
    if _RESERVED_CONTRACT is None:
        root = Path(__file__).resolve().parent.parent.parent
        if (root / "tools" / "schema_validator.py").is_file() and "tools" not in sys.modules:
            sys.path.insert(0, str(root))
        try:
            from tools import schema_validator
        except ModuleNotFoundError:
            _import_paths()
            from tools import schema_validator
        if not hasattr(schema_validator, "is_reserved_basename"):
            raise ImportError(f"{schema_validator.__file__} predates okengine#997 (no "
                              "is_reserved_basename): a stale baked or installed validator; "
                              "rebuild the image so it matches this okf_migrate")
        _RESERVED_CONTRACT = schema_validator
    return _RESERVED_CONTRACT


def reserved_basename(path, names: frozenset | None = None) -> bool:
    """True when `path`'s basename can never name a content page — `schema_validator.
    is_reserved_basename` (the ONE predicate the write path's refusal and the validator also use)
    with the governing pack's `reserved_files`. `names` is the directory's `_reserved_names`, when
    a whole-vault scan has already resolved it."""
    path = Path(path)
    if names is None:
        names = _reserved_names(path.parent)
    return _reserved_contract().is_reserved_basename(path.name, names)


def _reserved_names(directory: Path) -> frozenset:
    """The pack-reserved basenames governing files in `directory` (the validator's resolution).
    Deliberately uncached here: the write path is long-running and a pack may change its schema
    under it."""
    return _reserved_contract().reserved_files_for(str(directory / "_.md"))


_KIND_SEG = re.compile(r"[^a-z0-9]+")


def _kind(page_type) -> str:
    """A page type as a slug segment; `page` when untyped."""
    return _KIND_SEG.sub("-", str(page_type or "").lower()).strip("-") or "page"


def _dotted(slug: str) -> str:
    """Leading dots spelled out: `.net-x` -> `dotnet-x`."""
    return re.sub(r"^\.+", lambda mt: "dot" * len(mt.group(0)), slug)


def mintable_slug(root: Path, namespace: str, slug: str, fm: dict | None = None) -> str:
    """`slug` itself when a page may be minted under it; otherwise a deterministic stand-in.

    Leading dots become the word `dot` (`.net-x` -> `dotnet-x`). A still-reserved name gets the
    page type as a suffix (`health` -> `health-publisher`; `page` when untyped), and a prefix
    shape a suffix cannot rescue (`index-p01`, `_x`) gets it as a prefix instead. Raises
    ValueError when no candidate is mintable (a pack reserving all of them)."""
    base = Path(root) / "wiki" / namespace
    if not reserved_basename(base / f"{slug}.md"):
        return slug
    dotted, kind = _dotted(slug), _kind((fm or {}).get("type"))
    for cand in (dotted, f"{dotted}-{kind}", f"{kind}-{dotted}"):
        if not reserved_basename(base / f"{cand}.md"):
            return cand
    raise ValueError(f"no mintable basename for {namespace}/{slug}: every candidate is reserved "
                     f"by the governing schema")


def _standin_page(root: Path, namespace: str, slug: str, fm: dict) -> Path | None:
    """A LIVE page already holding a stand-in of reserved `slug` in ANY form — `<slug>-<type>`
    for any declared type, `-page`, `<type>-<slug>`, the spelled-out dot form — so a writer of
    another type, or an untyped one, converges on it instead of forking a second page (the #54
    loop, after a repair renamed `health` to `health-publisher`). A page carrying the writer's
    own `id` wins; otherwise the first by path."""
    base = root / "wiki" / namespace
    if not base.is_dir():
        return None
    sv = _reserved_contract()
    dotted = _dotted(slug)
    kinds = {_kind(t) for t in (_governing_schema(root, namespace).get("types") or {})}
    kinds |= {"page", _kind(fm.get("type"))}
    names = ({dotted} | {f"{dotted}-{k}" for k in kinds} | {f"{k}-{dotted}" for k in kinds})
    names = {n.casefold() for n in names} - {slug.casefold()}
    hits = []
    for p in sorted(base.rglob("*.md")):  # rglob-ok: reached only for a reserved slug — rare
        if p.stem.casefold() not in names or sv.is_engine_generated(p.name):
            continue
        pfm = _fm_at(root, p.relative_to(root / "wiki").as_posix()[:-3])
        if not is_tombstoned(pfm):
            hits.append((p, pfm))
    want = str(fm.get("id") or "").strip()
    owned = [p for p, pfm in hits if want and str(pfm.get("id") or "").strip() == want]
    return (owned or [p for p, _ in hits] or [None])[0]


def _derived_or_hidden(rel: Path, derived) -> bool:
    """A file under an engine-derived namespace or a hidden directory — never content. (`_` is
    NOT a hidden prefix for a directory: it is the by-letter bucket for non-alphabetic slugs.)"""
    return any(part in derived or part.startswith(".") for part in rel.parts[:-1])


def reserved_name_pages(root: Path) -> list[tuple[str, bool]]:
    """(wiki-relative path, tombstoned) for every CONTENT page sitting under a reserved or
    dot-leading basename — the detector the deployment check and the repair lane share.

    "Reserved" is the shared `schema_validator.is_reserved_basename`, so this flags everything the
    minting guard blocks and the write path refuses. A content page is a typed page inside a
    namespace. Not flagged: a domain root's own files (root dashboards, AGENTS/log/index — the
    wiki root or a sub-domain root holding a schema.yaml), the engine's generated INDEX tree and
    `_` scaffolding when it is a `dashboard`, anything under an engine-derived namespace or a
    hidden directory, and a structural file carrying no `type`."""
    root = Path(root)
    wiki = root / "wiki"
    if not wiki.is_dir():
        return []
    generated = _reserved_contract().is_engine_generated   # also bootstraps `okengine` by path
    from okengine.schema_exclusions import RESERVED_DERIVED_NAMESPACES
    out: list[tuple[str, bool]] = []
    reserved_in: dict[Path, frozenset] = {}               # one schema resolution per directory
    for p in sorted(wiki.rglob("*.md")):  # rglob-ok: whole-vault detector; names filtered before any read
        d = p.parent
        if d not in reserved_in:
            reserved_in[d] = _reserved_names(d)
        if not reserved_basename(p, reserved_in[d]):
            continue                                       # the cheap name test first: ~all files
        rel = p.relative_to(wiki)
        if (_derived_or_hidden(rel, RESERVED_DERIVED_NAMESPACES) or d == wiki
                or (d / "schema.yaml").is_file()):
            continue
        fm = _fm_at(root, rel.as_posix()[:-3])
        ptype = str(fm.get("type") or "").strip()
        if not ptype or (ptype == "dashboard" and generated(p.name)):
            continue                     # structural, or the engine's own INDEX tree/scaffolding
        out.append((rel.as_posix(), is_tombstoned(fm)))
    return out


def write_key(root: Path, namespace: str, slug: str, fm: dict | None = None, *,
              index: NamespaceIndex | None = None) -> str:
    """Wiki-relative key (no .md) a direct writer should use.

    Existing pages are updated in place so an importer never forks a page merely because a
    reshard/migration has not run yet. New pages include the configured ``reshard_by`` segment
    immediately. That distinction matters once an oversized namespace has been split: continuing
    to mint pages in the base bucket makes the daily reshard job and importer recreate opposite
    sides of a partition collision forever (okengine#243).

    A NEW page is never minted under a reserved or dot-leading basename (okengine#997): the slug
    passes through ``mintable_slug`` first. A live page already holding the slug's stand-in under
    ANY form wins (``_standin_page``), then a live page still sitting under the reserved name
    itself, updated where it is until the repair lane renames it — forking a copy beside either is
    #54. A tombstone at the reserved name holds nothing.

    ``canonical_key`` remains the base partition key used by the migration/oversize detector;
    direct writers and collision cleanup should use this helper. A bulk writer passes one
    ``NamespaceIndex`` for the whole run instead of a namespace walk per key (okengine#1124).
    """
    root = Path(root)
    fm = fm or {}
    safe = mintable_slug(root, namespace, slug, fm)
    if safe != slug:
        held = _standin_page(root, namespace, slug, fm)
        if held is None:
            legacy = find_page(root, namespace, slug, index=index)
            # a tombstone never holds a seat (#663): a retired legacy name mints the stand-in
            if legacy is not None and not is_tombstoned(
                    _fm_at(root, legacy.relative_to(root / "wiki").as_posix()[:-3])):
                held = legacy
        if held is not None:
            return held.relative_to(root / "wiki").as_posix()[:-3]
    slug = safe
    desired = desired_key(root, namespace, slug, fm)
    desired_path = root / "wiki" / f"{desired}.md"
    # An occupied seat is only "taken" by a LIVE page; a tombstone there must not swallow the
    # write when a live copy exists elsewhere (okengine#663). find_page prefers the live copy.
    if desired_path.is_file() and not is_tombstoned(_fm_at(root, desired)):
        return desired

    existing = find_page(root, namespace, slug, index=index)
    if existing is not None:
        return existing.relative_to(root / "wiki").as_posix()[:-3]
    return desired


def _is_reshard_bucket(cur: str, new: str, pcfg: dict, slug: str, fm: dict) -> bool:
    """True when `cur` is the canonical key `new` split ONE level deeper into a VALID reshard
    sub-bucket (`<canonical-prefix>/<reshard-seg>/<slug>`), so build_map leaves it in place instead
    of reverting a legitimate reshard (which caused reshard@00:45 ↔ reshelve@02:35 churn forever)."""
    seg = reshard_seg(pcfg.get("reshard_by"), slug, fm)
    if seg is None:
        return False
    cp, np = cur.split("/"), new.split("/")
    return (len(cp) == len(np) + 1 and cp[-1] == np[-1]
            and cp[:-2] == np[:-1] and cp[-2] == seg)


def placeable_pages(root: Path, namespace: str):
    """Yield (current key, slug, frontmatter) for every LIVE page the drain may place.

    The single enumeration build_map moves from, so anything that must reason about "which pages
    would move" sees exactly the population the mover acts on: generated/reserved files, pages
    without parseable mapping frontmatter, and tombstones (okengine#520 — retired pages never move,
    never claim a seat) are excluded here and nowhere else."""
    base = root / "wiki" / namespace
    for p in sorted(base.rglob("*.md")):  # rglob-ok: whole-namespace drain enumeration (the mover's population)
        slug = p.stem
        if slug.startswith("_") or slug in ("index", "INDEX", "log", "README") \
                or slug.startswith("INDEX-p"):
            continue
        try:
            fmm = _FM_RE.match(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if not fmm:
            continue
        try:
            fm = yaml.safe_load(fmm.group(1))
        except Exception:
            continue
        if not isinstance(fm, dict) or is_tombstoned(fm):
            continue
        yield p.relative_to(root / "wiki").as_posix()[:-3], slug, fm


def drain_target(namespace: str, cur: str, slug: str, fm: dict, pcfg: dict,
                 canonical: set) -> "str | None":
    """Where the drain would MOVE the page at `cur` under partition config `pcfg`, or None when
    it stays put — already canonical, un-bucketable (flat / no usable date / unknown type), or
    sitting in a valid `reshard_by` sub-bucket of its canonical seat. Taking `pcfg` explicitly lets
    a caller ask the same question of a PROPOSED partitioning before it is written (install-domain
    --refresh proves a partitioning change moves no page). Raises ValueError on an unknown strategy,
    exactly as the mover does."""
    new = _new_key(namespace, slug, fm, pcfg, canonical)
    if not new or new == cur or _is_reshard_bucket(cur, new, pcfg, slug, fm):
        return None
    return new


def build_map(root: Path, namespace: str, only_types: set[str] | None = None,
              only_year: str | None = None) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """(old-key -> new-key, collisions) for EVERY page under the namespace whose current
    key differs from its canonical key per the governing schema.yaml `partitioning`
    config (domain-agnostic). Covers flat pages AND pages nested in a non-canonical
    layout (okengine#165). Collisions — a destination already occupied by a different
    file, or two sources mapping to one destination — are excluded from the map and
    returned for the dedup pass. only_types / only_year: staged-pilot filters.

    A TOMBSTONED page never moves (okengine#520). It is a retired duplicate whose path
    exists so links to the superseded location still resolve; relocating it would move the
    redirect away from the very path that needs it, and — because it still competes for a
    canonical seat — a retired page was holding a LIVE page out of its own shard. On one
    live vault 44 of 80 held-back collisions were exactly that: a tombstone versus a live
    page, or two tombstones arguing over a seat neither should occupy."""
    schema = _governing_schema(root, namespace)
    pcfg = _partition_cfg(schema, namespace)
    canonical = set((schema.get("types") or {}).keys())
    m: dict[str, str] = {}
    collisions: list[tuple[str, str]] = []
    for cur, slug, fm in placeable_pages(root, namespace):
        if only_types is not None and str(fm.get("type") or "").strip() not in only_types:
            continue
        new = drain_target(namespace, cur, slug, fm, pcfg, canonical)
        if new and only_year and new.startswith(f"{namespace}/") \
                and not new.startswith(f"{namespace}/{only_year}/"):
            new = None
        if not new:
            continue                       # already canonical, OR a valid reshard sub-bucket (don't revert)
        # collision guard: the canonical seat is already taken by a DIFFERENT file
        if (root / "wiki" / (new + ".md")).is_file():
            collisions.append((cur, new))
            continue
        if new in set(m.values()):                # two sources -> one destination
            other = next(k for k, v in m.items() if v == new)
            del m[other]
            collisions.append((other, new))
            collisions.append((cur, new))
            continue
        m[cur] = new
    return m, collisions


def make_rewriter(move_map: dict[str, str], namespace: str):
    # Match [[<namespace>/<slug>(#heading)?(|alias)?]] — capture key + remainder.
    pat = re.compile(r"\[\[(" + re.escape(namespace) + r"/[^\]|#\n]+)([\]#|])")

    def repl(mt):
        key, delim = mt.group(1), mt.group(2)
        new = move_map.get(key)
        return f"[[{new}{delim}" if new else mt.group(0)

    return pat, repl


def make_path_rewriter(move_map: dict[str, str]):
    """Rewrite BARE path references to a moved page — not [[wikilinks]] (make_rewriter's job).

    A page can point at another by its plain wiki-relative path in a frontmatter scalar
    (e.g. an assessment's `subject: entities/a/foo`) or in prose, with no `[[ ]]` around it.
    make_rewriter never sees those, so a reshard that only fixes wikilinks leaves every bare
    reference dangling — the exact break that stranded assessment subjects when big `entities/`
    buckets split a level deeper. This matches each old key as a WHOLE path token: the
    boundaries keep `entities/a/foo` from matching inside a longer slug (`entities/a/foobar`)
    or an already-deeper path, and the `[[`/`/` lookbehind leaves `[[…]]` links (and paths that
    are themselves segments of a longer path) to the wikilink rewriter. A SINGLE `[` is a YAML
    flow list (`related: [entities/a/foo]`), whose first item is a bare reference like any other
    (okengine#994: excluding every `[` left it dangling). Longest-key-first so a key that is a
    prefix of another can't shadow it."""
    if not move_map:
        return re.compile(r"(?!x)x"), (lambda mt: mt.group(0))   # matches nothing
    alt = "|".join(re.escape(k) for k in sorted(move_map, key=len, reverse=True))
    pat = re.compile(r"(?<![\w/\-])(?<!\[\[)(" + alt + r")(?![\w/\-])")

    def repl(mt):
        return move_map.get(mt.group(1), mt.group(0))

    return pat, repl


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--namespace", default="entities")
    ap.add_argument("--types", default="", help="comma-list: restrict to these types (entity staged pilot)")
    ap.add_argument("--year", default="", help="restrict to this publication year (sources staged pilot)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--root", default=os.environ.get("WIKI_PATH", "/opt/vault"))
    args = ap.parse_args(argv)
    root = Path(args.root)
    ns = args.namespace
    only = set(t.strip() for t in args.types.split(",") if t.strip()) or None
    only_year = args.year.strip() or None

    move_map, collisions = build_map(root, ns, only, only_year)
    print(f"{'APPLY' if args.apply else 'DRY-RUN'} namespace={ns}: {len(move_map)} files to move"
          f", {len(collisions)} duplicate-slug collision(s) held back")
    # sample
    for k in list(move_map)[:6]:
        print(f"   {k}  ->  {move_map[k]}")
    if collisions:
        print(f"  ! collisions (dedup first — true-dup merge or slug disambiguation, okengine#165):")
        kinds = classify_collisions(root, collisions)
        print(f"      redundant-tombstone seat : {len(kinds['redundant_tombstone'])}"
              f"  (superseded_by IS the mover — dedup can retire it)")
        print(f"      tombstone points elsewhere: {len(kinds['blocked_by_tombstone'])}"
              f"  (or malformed pointer — inspect, do not auto-resolve)")
        print(f"      live-vs-live slug conflict: {len(kinds['live_conflict'])}")
        for cur, new in collisions[:40]:
            print(f"      {cur}  ~X~>  {new}")
        if len(collisions) > 40:
            print(f"      ... and {len(collisions) - 40} more")

    # --- link rewrite across the whole wiki ---
    pat, repl = make_rewriter(move_map, ns)
    wiki = root / "wiki"
    rewritten = links_changed = perm_errors = 0
    perm_files: list[str] = []
    for p in wiki.rglob("*.md"):
        sp = p.as_posix()
        if "/.git/" in sp:
            continue
        try:
            c = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if f"[[{ns}/" not in c:
            continue
        new_c, n = pat.subn(repl, c)
        if n == 0 or new_c == c:
            continue
        links_changed += n
        rewritten += 1
        if args.apply:
            try:
                p.write_text(new_c, encoding="utf-8")
            except PermissionError:
                perm_errors += 1
                perm_files.append(p.relative_to(root).as_posix())
    print(f"link rewrite: {links_changed} links in {rewritten} files"
          f"{' (PENDING)' if not args.apply else ''}")
    if perm_errors:
        print(f"  ! {perm_errors} files not writable (handle as owner):")
        for f in perm_files[:50]:
            print(f"      {f}")

    # --- move files ---
    moved = move_errors = 0
    if args.apply:
        for old, new in move_map.items():
            src = root / "wiki" / (old + ".md")   # keys are wiki-relative (e.g. entities/acme-corp)
            dst = root / "wiki" / (new + ".md")
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, dst)
                moved += 1
            except OSError as e:
                move_errors += 1
                print(f"  ! move failed {old} -> {new}: {e}", file=sys.stderr)
        print(f"moved: {moved} files; move errors: {move_errors}")
    else:
        print(f"would move: {len(move_map)} files")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
