#!/usr/bin/env python3
"""Rebuild the canonical Markdown vault into OKEngine's PostgreSQL read projection."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import posixpath
import re
import stat
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable

import yaml
from yaml import YAMLError

from okengine.corpus_transaction import read_epoch as corpus_epoch
from okengine.list_scalars import split_list_scalar

VAULT = Path(os.environ.get("WIKI_PATH", "/opt/vault"))
DSN = os.environ.get("OKENGINE_PROJECTION_WRITER_DSN", "")
MAX_DELETE_PCT = float(os.environ.get("OKENGINE_PROJECTION_MAX_DELETE_PCT", "2"))
MAX_DELETE_ABS = int(os.environ.get("OKENGINE_PROJECTION_MAX_DELETE_ABS", "50"))
BATCH = int(os.environ.get("OKENGINE_PROJECTION_BATCH", "2000"))

_FM = re.compile(r"\A---[ \t]*\n(.*?\n)---[ \t]*(?:\n|\Z)", re.S)
_WIKILINK = re.compile(r"\[\[([^\]|#\n]+?)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$")
_RESERVED = {"index.md", "log.md", "agents.md", "hot.md", "bundle.md", "health.md"}
# Paginated directory indexes (build_index_tree writes INDEX-pNN.md beside INDEX.md). The reserved
# set above only named INDEX.md, so every page-2+ index was projected as CONTENT. Its writer does
# not journal, so the journal-fed incremental projector never re-read it: the row kept its
# morning content while every pass re-stamped indexed_at, and the conformance sample reported
# "digest drift" on a generated file (84 rows on one live vault).
_PAGED_INDEX = re.compile(r"^index-p\d+\.md\Z")


def _structural(name: str) -> bool:
    """A generated per-directory or vault-root artifact, never projected as a page. ONE definition
    for the full scan, the incremental scan and the carried-forward rows, so the three cannot
    disagree about what is content."""
    lowered = name.lower()
    return lowered in _RESERVED or bool(_PAGED_INDEX.match(lowered))


def _projectable(rel: str, namespaces) -> bool:
    """Whether a wiki-relative page is projected as content. The full scan and the incremental scan
    both ask HERE; two copies of this condition is how the paged-index gap landed in both."""
    name = posixpath.basename(rel)
    return (rel.partition("/")[0] in namespaces and not _structural(name)
            and not name.startswith((".", "_")) and ".bak." not in name)


def _monotonic():
    return time.monotonic()


@asynccontextmanager
async def mutation_lock(conn):
    """Serialize projection writers, including bootstrap, before reading their checkpoint.

    Transaction-scoped advisory locks are released on rollback/cancellation. Readers do
    not acquire this lock. Nested callers on the same connection share the transaction
    lock, so bootstrap and an epoch can be one atomic operation.
    """
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout = '5min'")
        await conn.execute("SELECT pg_advisory_xact_lock(1869307493, 951)")
        yield


def require_readable_scan(scan: Scan) -> None:
    """An unreadable page is unknown canonical state, never evidence of deletion."""
    if scan.unreadable:
        raise RuntimeError(
            f"projection scan has {len(scan.unreadable)} unreadable path(s); "
            f"population is incomplete: {', '.join(scan.unreadable[:3])}")


@dataclass(frozen=True)
class Link:
    target_ref: str
    section: str


@dataclass
class Scan:
    pages: list[dict]
    links: dict[str, list[Link]]
    skipped_dirs: list[str]
    unreadable: list[str]
    excluded: int = 0
    # When the walk STARTED reading files. `indexed_at` is stamped from this rather than from the
    # moment each row is written, because those are minutes apart on a large vault and consumers
    # ask "was this file changed after we looked at it?" — see run_epoch.
    scanned_at: "datetime | None" = None
    bytes_parsed: int = 0


def _norm(value):
    text = str(value).strip() if value is not None else ""
    return text or None


def _aliases(fm: dict) -> list[str]:
    values = fm.get("aliases") or []
    if isinstance(values, str):
        values = split_list_scalar(values)   # the write path's coercion (okengine#1042 [19])
    if not isinstance(values, list):
        return []
    return [str(value).strip() for value in values if str(value).strip()]


def _to_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def _encodable(value):
    """`value` as text PostgreSQL can store, and whether it held an unpaired surrogate (okengine#894).

    A feed writer once put an emoji into YAML as a JSON surrogate-pair escape; YAML decodes each
    half alone. One such title made asyncpg refuse the row and aborted the whole rebuild, leaving
    4,483 of 8,382 pages unprojected. A pair is rejoined into its character; an unpaired half
    becomes U+FFFD and the page is reported through fm_error, never dropped from the projection."""
    if isinstance(value, str):
        raw = value.encode("utf-16-le", "surrogatepass")
        try:
            return raw.decode("utf-16-le"), False
        except UnicodeDecodeError:
            return raw.decode("utf-16-le", "replace"), True
    if isinstance(value, list):
        items = [_encodable(v) for v in value]
        return [v for v, _ in items], any(bad for _, bad in items)
    if isinstance(value, dict):
        out, bad = {}, False
        for key, item in value.items():
            (key, bad_key), (item, bad_item) = _encodable(key), _encodable(item)
            out[key] = item
            bad = bad or bad_key or bad_item
        return out, bad
    return value, False


def parse_page(rel: str, raw: bytes) -> tuple[dict, list[Link]]:
    """Parse one page without dropping malformed frontmatter or frontmatter links."""
    text = raw.decode("utf-8", errors="replace")
    match = _FM.match(text)
    fm: dict = {}
    fm_error = None
    body = text
    header = ""
    if match:
        header = match.group(1)
        body = text[match.end():]
        try:
            loaded = yaml.safe_load(header)
            if isinstance(loaded, dict):
                fm = loaded
            elif loaded is not None:
                fm_error = f"frontmatter is {type(loaded).__name__}, not a mapping"
        except yaml.YAMLError as exc:
            fm_error = str(exc)[:500]
    else:
        fm_error = "no frontmatter block"
    fm, unencodable = _encodable(fm)
    if unencodable:  # fm is {} whenever fm_error is already set, so nothing is overwritten
        fm_error = ("frontmatter holds an unpaired UTF-16 surrogate, which has no UTF-8 encoding; "
                    "projected with U+FFFD in its place (okengine#894)")

    status = _norm(fm.get("status"))
    row = {
        "path": rel,
        "namespace": rel.split("/", 1)[0] if "/" in rel else "",
        "canonical_id": _norm(fm.get("id")),
        "slug": Path(rel).stem,
        "type": _norm(fm.get("type")),
        "title": _norm(fm.get("title") or fm.get("name")),
        "status": status,
        "is_tombstoned": (status or "").lower() == "tombstoned",
        "superseded_by": _norm(fm.get("superseded_by")),
        "published": _to_date(fm.get("published")),
        "ingested": _to_date(fm.get("ingested")),
        "updated": _to_date(fm.get("updated") or fm.get("last_updated")),
        "fm": json.dumps(fm, default=str, sort_keys=True),
        "body_chars": len(body),
        "fm_error": fm_error,
        "aliases": _aliases(fm),
    }
    links = [Link(m.group(1).strip(), "(frontmatter)")
             for m in _WIKILINK.finditer(header) if m.group(1).strip()]
    section = ""
    for line in body.splitlines():
        heading = _HEADING.match(line)
        if heading:
            section = heading.group(1)[:200]
            continue
        links.extend(Link(m.group(1).strip(), section)
                     for m in _WIKILINK.finditer(line) if m.group(1).strip())
    return row, list(dict.fromkeys(links))


def selected_namespaces(vault: Path) -> set[str]:
    schema = {}
    for schema_path in (vault / "wiki" / "schema.yaml", vault / "schema.yaml"):
        try:
            schema = yaml.safe_load(schema_path.read_text(encoding="utf-8")) or {}
            break
        except (OSError, YAMLError):
            continue
    excluded = {"operational", "dashboards"}
    for value in schema.get("exclude") or []:
        parts = str(value).strip("/").split("/")
        namespace = parts[1] if parts and parts[0] == "wiki" and len(parts) > 1 else parts[-1]
        if namespace:
            excluded.add(namespace)
    declared = (schema.get("partitioning") or {}).get("namespaces")
    names = (set(declared) if isinstance(declared, dict) else set()) - excluded
    if names:
        return names
    wiki = vault / "wiki"
    return {path.name for path in wiki.iterdir()
            if path.is_dir() and not path.name.startswith((".", "_"))
            and path.name not in excluded}


def _file_mtime(path: Path):
    """The page's mtime as stored in `file_mtime`; None when it cannot be read after the read."""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError:
        return None


def scan_vault(vault: Path = VAULT, *, known=None, prior_links=None) -> Scan:
    wiki = vault / "wiki"
    if not wiki.is_dir():
        raise ValueError(f"vault not found at {wiki}; refusing to project an empty corpus")
    namespaces = selected_namespaces(vault)
    scan = Scan([], {}, [], [], scanned_at=datetime.now(timezone.utc))
    paths = []
    def walk_error(exc):
        relative = Path(exc.filename).relative_to(wiki).as_posix()
        if relative == "." or relative.partition("/")[0] in namespaces:
            scan.unreadable.append(f"{relative}: {type(exc).__name__}")
    for root, dirs, files in os.walk(wiki, onerror=walk_error):
        paths.extend(Path(root) / name for name in files if name.endswith(".md"))
        paths.extend(Path(root) / name for name in dirs if name.endswith(".md"))
    for path in sorted(paths):
        rel = path.relative_to(wiki).as_posix()
        try:
            regular = stat.S_ISREG(path.stat().st_mode)
        except OSError as exc:
            scan.unreadable.append(f"{rel}: {type(exc).__name__}")
            continue
        if not regular:
            scan.skipped_dirs.append(rel)
            continue
        if not _projectable(rel, namespaces):
            scan.excluded += 1
            continue
        try:
            raw = path.read_bytes()
        except OSError as exc:
            scan.unreadable.append(f"{rel}: {type(exc).__name__}")
            continue
        scan.bytes_parsed += len(raw)
        digest = hashlib.sha256(raw).hexdigest()
        previous = (known or {}).get(rel)
        if previous and previous.get("content_digest") == digest:
            fm = previous.get("fm") or {}
            if isinstance(fm, str):
                fm = json.loads(fm)
            row = {key: previous.get(key) for key in (
                "path", "namespace", "canonical_id", "slug", "type", "title", "status",
                "is_tombstoned", "superseded_by", "published", "ingested", "updated",
                "body_chars", "fm_error")}
            # The file's CURRENT mtime, never the stored one: an epoch skips an unchanged row
            # only while its stored mtime and as-of time still describe the file (okengine#1119).
            row.update(fm=json.dumps(fm, default=str, sort_keys=True), aliases=_aliases(fm),
                       content_digest=digest, _unchanged=True, file_mtime=_file_mtime(path),
                       _mtime_observed=True)
            links = list((prior_links or {}).get(rel, []))
            scan.pages.append(row)
            scan.links[rel] = links
            continue
        row, links = parse_page(rel, raw)
        row["content_digest"] = digest
        row["_unchanged"] = False
        row["file_mtime"] = _file_mtime(path)
        scan.pages.append(row)
        scan.links[rel] = links
    return scan


async def load_projection_state(conn):
    fields = ("path,namespace,canonical_id,slug,type,title,status,is_tombstoned,"
              "superseded_by,published,ingested,updated,fm,body_chars,content_digest,"
              "fm_error,file_mtime")
    # The field list is a code-owned constant, never deployment or caller input.
    known = {row["path"]: dict(row)
             for row in await conn.fetch(f"SELECT {fields} FROM pages")}  # nosec B608
    links: dict[str, list[Link]] = {}
    for row in await conn.fetch("SELECT src_path,target_ref,section FROM links"):
        links.setdefault(row["src_path"], []).append(Link(row["target_ref"], row["section"]))
    return known, links


def identity_indexes(pages: Iterable[dict]):
    paths, by_id, by_alias, by_slug = set(), {}, {}, {}
    for row in pages:
        path = row["path"]
        paths.add(path)
        if row.get("canonical_id"):
            by_id.setdefault(row["canonical_id"], []).append(path)
        for alias in row.get("aliases") or []:
            by_alias.setdefault(alias, []).append(path)
        by_slug.setdefault(row["slug"], []).append(path)
    return paths, by_id, by_alias, by_slug


def resolve_link(ref: str, indexes):
    paths, by_id, by_alias, by_slug = indexes
    candidate = ref if ref.endswith(".md") else f"{ref}.md"
    if candidate in paths:
        return candidate, "exact"
    for method, index in (("id", by_id), ("alias", by_alias)):
        hits = index.get(ref, [])
        if len(hits) == 1:
            return hits[0], method
        if len(hits) > 1:
            return None, "ambiguous"
    hits = by_slug.get(Path(ref).stem, [])
    if len(hits) > 1 and "/" in ref:
        namespace = ref.split("/", 1)[0]
        hits = [path for path in hits if path.split("/", 1)[0] == namespace]
    if len(hits) == 1:
        return hits[0], "slug"
    return (None, "ambiguous") if hits else (None, "unresolved")


def page_identity(row) -> str:
    """What makes a page the SAME page across a move: its canonical id, else its bytes.

    A page with no `id:` cannot be tracked by identity, so it falls back to its content digest —
    a reshelve renames the file without touching a byte, so the digest follows it. Only a page
    whose id AND bytes both leave the vault is genuinely gone.
    """
    return row["canonical_id"] or f"digest:{row['content_digest']}"


def classify_removals(known_rows, stale_paths: set, scanned: list) -> tuple[list, list]:
    """Split stale PATHS into pages that VANISHED and pages that merely MOVED.

    The deletion guard below exists for one failure: a vault that did not mount looks like a vault
    whose every page was deleted, and projecting that would drop the whole table. It bounded that
    by counting stale PATHS — and a reshelve renames a file, which to a path-keyed diff is
    indistinguishable from a deletion.

    Measured on a live deployment (okengine#605): a partition deepening from one-letter to
    two-letter shards moved 160 of 2,749 pages, the guard read 5.8% deletion and refused, and the
    projection stopped rebuilding for hours while every post-deploy check FAILed on the resulting
    count drift. All 160 were present at their new paths; nothing had been deleted. The failure
    text sent the operator to "verify the vault mount", which was healthy the whole time.

    This is the same lesson `classify_sampled_page` learned in the projection service one layer
    up — *a page deleted after the epoch is churn, not corruption* — applied to its sibling:
    **a page moved is not a page removed.** An unmounted vault still loses every IDENTITY, so the
    guard keeps the teeth it was given.
    """
    live = {page_identity(row) for row in scanned}
    vanished, moved = [], []
    for row in known_rows:
        if row["path"] in stale_paths:
            (moved if page_identity(row) in live else vanished).append(row["path"])
    return vanished, moved


async def run_epoch(conn, scan: Scan, *, dry_run: bool = False,
                    source_epoch: int | None = None, mode: str = "reconcile") -> dict:
    require_readable_scan(scan)
    if dry_run:
        return await _run_epoch(conn, scan, dry_run=True, source_epoch=source_epoch, mode=mode)
    async with mutation_lock(conn):
        return await _run_epoch(conn, scan, source_epoch=source_epoch, mode=mode)


_PAGE_COLUMNS = ("path", "namespace", "canonical_id", "slug", "type", "title", "status",
                 "is_tombstoned", "superseded_by", "published", "ingested", "updated", "fm",
                 "body_chars", "content_digest", "fm_error", "file_mtime")
_UPSERT_PAGE = (
    "INSERT INTO pages (path,namespace,canonical_id,slug,type,title,status,"
    "is_tombstoned,superseded_by,published,ingested,updated,fm,body_chars,"
    "content_digest,fm_error,file_mtime,epoch,indexed_at) "
    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb,$14,$15,$16,$17,$18,$19) "
    "ON CONFLICT (path) DO UPDATE SET namespace=EXCLUDED.namespace,"
    "canonical_id=EXCLUDED.canonical_id,slug=EXCLUDED.slug,type=EXCLUDED.type,"
    "title=EXCLUDED.title,status=EXCLUDED.status,is_tombstoned=EXCLUDED.is_tombstoned,"
    "superseded_by=EXCLUDED.superseded_by,published=EXCLUDED.published,"
    "ingested=EXCLUDED.ingested,updated=EXCLUDED.updated,fm=EXCLUDED.fm,"
    "body_chars=EXCLUDED.body_chars,"
    "content_digest=EXCLUDED.content_digest,fm_error=EXCLUDED.fm_error,"
    "file_mtime=EXCLUDED.file_mtime,epoch=EXCLUDED.epoch,indexed_at=$19")


def row_is_current(row: dict, stored) -> bool:
    """Whether the stored row already holds everything this epoch would write for `row`.

    The scheduled reconcile rewrote every row of a 100k-page vault every hour (okengine#1119):
    WAL and bloat for rows nothing had touched. Only a row the scan CARRIED FORWARD from the
    database (`_unchanged`: same path, same bytes, so every parsed field is the stored value) may
    be skipped; a freshly parsed row is always written, so a parser change still lands.

    Two derived fields can move without the bytes moving, and both are checked:
    `file_mtime` (a restore or a touch), and `indexed_at`, the as-of time the health check's
    digest sample compares against the file's mtime. A row whose file is newer than its
    `indexed_at` is never comparable there; skipping it forever would let a restored vault
    report `comparable=0` every hour. Such a row is rewritten once, with this epoch's as-of time
    -- but only when this scan actually read the file and stat'ed it (`_mtime_observed`). A row
    an incremental pass seeded from the database was not looked at, so restamping it would
    certify an observation that never happened.
    """
    if not row.get("_unchanged") or stored is None:
        return False
    if stored["content_digest"] != row["content_digest"]:
        return False
    mtime = row.get("file_mtime")
    if stored.get("file_mtime") != mtime:
        return False
    if mtime is None or not row.get("_mtime_observed"):
        return True
    indexed_at = stored.get("indexed_at")
    return indexed_at is not None and indexed_at >= mtime


def diff_links(desired: dict, existing: dict) -> tuple[list, list, list]:
    """(inserts, updates, deletes) turning `existing` link rows into `desired`.

    Both map (src_path, target_ref, section) -> (target_path, resolution). A page whose bytes did
    not change can still need its links rewritten: resolution depends on the WHOLE corpus (a
    target created, deleted, or made ambiguous elsewhere), so the comparison is on the resolved
    row, never on the source page's digest."""
    inserts, updates = [], []
    for key, value in desired.items():
        if key not in existing:
            inserts.append((*key, *value))
        elif existing[key] != value:
            updates.append((*key, *value))
    deletes = [key for key in existing if key not in desired]
    return inserts, updates, deletes


async def _executemany(conn, sql: str, rows: list) -> None:
    for offset in range(0, len(rows), BATCH):
        await conn.executemany(sql, rows[offset:offset + BATCH])


async def _run_epoch(conn, scan: Scan, *, dry_run: bool = False,
                     source_epoch: int | None = None, mode: str = "reconcile") -> dict:
    require_readable_scan(scan)
    started = _monotonic()
    known_rows = await conn.fetch(
        "SELECT path, content_digest, canonical_id, file_mtime, indexed_at FROM pages")
    stored = {row["path"]: row for row in known_rows}
    known = {row["path"]: row["content_digest"] for row in known_rows}
    seen = {row["path"] for row in scan.pages}
    stale_paths = set(known) - seen
    vanished, moved = classify_removals(known_rows, stale_paths, scan.pages)
    pct = 100 * len(vanished) / len(known) if known else 0.0
    if known and len(vanished) > MAX_DELETE_ABS and pct > MAX_DELETE_PCT:
        raise RuntimeError(
            f"projection would remove {len(vanished)} of {len(known)} pages ({pct:.1f}%) whose id "
            f"and content are both absent from the vault; {len(moved)} other row(s) only moved "
            f"and are not counted here. Verify the vault mount and deletion intent")
    stats = {
        "files_seen": len(scan.pages), "unchanged": 0, "reparsed": 0,
        "removed": len(stale_paths), "moved": len(moved), "vanished": len(vanished),
        "links": 0, "fm_errors": 0,
        "skipped_dirs": scan.skipped_dirs, "unreadable": scan.unreadable,
        "excluded": scan.excluded,
        "pages_scanned": len(scan.pages), "projection_hits": 0,
        "bytes_parsed": scan.bytes_parsed, "mode": mode,
    }
    if dry_run:
        stats["elapsed_seconds"] = round(_monotonic() - started, 3)
        return stats

    # The snapshot's as-of time: when the walk began READING, not when these rows land. On a
    # 50,000-page vault those differ by minutes, and stamping the write time made every page
    # modified mid-scan look like corruption to the digest check — the file was read before it
    # changed, so the stored digest is one epoch behind, which is churn rather than drift. Falls
    # back to now() for a Scan built without one (a hand-assembled scan in a test or a caller).
    snapshot_at = scan.scanned_at or datetime.now(timezone.utc)
    source_epoch = corpus_epoch(VAULT) if source_epoch is None else source_epoch
    epoch = await conn.fetchval(
        "INSERT INTO projection_runs (corpus_epoch,mode) VALUES ($1,$2) RETURNING epoch",
        source_epoch, mode)
    indexes = identity_indexes(scan.pages)
    async with conn.transaction():
        # Everything below is ONE transaction, so a SELECT-only reader sees the previous epoch or
        # this one, never a half-applied mix. Only rows that differ are written (okengine#1119):
        # `pages.epoch` and `indexed_at` are therefore "the epoch/as-of time that last WROTE this
        # row", and stale rows are removed by path rather than by `epoch < current`, which would
        # now delete every row this epoch correctly left alone.
        page_rows = []
        for row in scan.pages:
            unchanged = bool(row.get("_unchanged",
                                     known.get(row["path"]) == row["content_digest"]))
            stats["unchanged" if unchanged else "reparsed"] += 1
            stats["fm_errors"] += bool(row["fm_error"])
            if not row_is_current(row, stored.get(row["path"])):
                page_rows.append((*(row[name] for name in _PAGE_COLUMNS), epoch, snapshot_at))
        await _executemany(conn, _UPSERT_PAGE, page_rows)
        if stale_paths:
            # links rows of a removed page go with it (ON DELETE CASCADE)
            await conn.execute("DELETE FROM pages WHERE path = ANY($1::text[])",
                               sorted(stale_paths))
        desired = {}
        for src, links in scan.links.items():
            for link in links:
                stats["links"] += 1
                desired.setdefault((src, link.target_ref, link.section),
                                   resolve_link(link.target_ref, indexes))
        existing = {(row["src_path"], row["target_ref"], row["section"]):
                    (row["target_path"], row["resolution"])
                    for row in await conn.fetch(
                        "SELECT src_path,target_ref,section,target_path,resolution FROM links")}
        inserts, updates, deletes = diff_links(desired, existing)
        await _executemany(conn, "DELETE FROM links WHERE src_path=$1 AND target_ref=$2 "
                                 "AND section=$3", deletes)
        await _executemany(conn, "UPDATE links SET target_path=$4,resolution=$5 WHERE "
                                 "src_path=$1 AND target_ref=$2 AND section=$3", updates)
        await _executemany(conn, "INSERT INTO links (src_path,target_ref,section,target_path,"
                                 "resolution) VALUES ($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING",
                           inserts)
        stats.update(pages_written=len(page_rows),
                     pages_skipped=len(scan.pages) - len(page_rows),
                     links_inserted=len(inserts), links_updated=len(updates),
                     links_deleted=len(deletes))
        stats["projection_hits"] = stats["unchanged"]
        stats["pages_scanned"] = stats["reparsed"]
        stats["elapsed_seconds"] = round(_monotonic() - started, 3)
        await conn.execute("UPDATE projection_runs SET finished_at=now(),ok=true,stats=$2::jsonb "
                           "WHERE epoch=$1", epoch, json.dumps(stats, sort_keys=True))
    stats["epoch"] = epoch
    stats["corpus_epoch"] = source_epoch
    return stats


def journal_delta(vault: Path, after_epoch: int) -> tuple[int, set[str]] | None:
    """Return a contiguous hash-journal delta, or None when reconciliation is required."""
    current = corpus_epoch(vault)
    if current == after_epoch:
        return current, set()
    if current < after_epoch:
        # The corpus epoch went BACKWARDS: the vault was restored from an older backup (the
        # projection volume lives outside it). No journal record can describe that change, and
        # the contiguity test below is vacuously true for a negative range — it used to return an
        # empty delta and keep every pre-restore row (okengine#1032).
        return None
    journal = vault / ".okengine/corpus/journal.jsonl"
    try:
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()
                   if line.strip()]
    except (OSError, ValueError, TypeError):
        return None
    relevant = [row for row in records if int(row.get("epoch", -1)) > after_epoch]
    epochs = sorted({int(row.get("epoch", -1)) for row in relevant})
    if epochs != list(range(after_epoch + 1, current + 1)):
        return None
    paths = {str(item.get("path")) for row in relevant
             for item in row.get("affected_paths", [])
             if str(item.get("path", "")).startswith("wiki/")
             and str(item.get("path", "")).endswith(".md")}
    return current, paths


def scan_changed(vault: Path, paths: set[str]) -> Scan:
    """Parse only journal-identified live pages; absent paths are deletion tombstones."""
    scan = Scan([], {}, [], [], scanned_at=datetime.now(timezone.utc))
    namespaces = selected_namespaces(vault)
    for relative in sorted(paths):
        path = vault / relative
        # is_file() suppresses OSError on newer interpreters. Only a known
        # missing path is deletion evidence; inaccessible state must survive.
        try:
            file_stat = path.stat()
            if not stat.S_ISREG(file_stat.st_mode):
                continue
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            scan.unreadable.append(f"{relative}: {type(exc).__name__}")
            continue
        scan.bytes_parsed += len(raw)
        rel = path.relative_to(vault / "wiki").as_posix()
        if not _projectable(rel, namespaces):
            scan.excluded += 1
            continue
        row, links = parse_page(rel, raw)
        row.update(content_digest=hashlib.sha256(raw).hexdigest(), _unchanged=False,
                   file_mtime=datetime.fromtimestamp(file_stat.st_mtime, timezone.utc))
        scan.pages.append(row)
        scan.links[rel] = links
    return scan


async def project(conn, vault: Path = VAULT, *, force_reconcile: bool = False) -> dict:
    """Acquire the writer lock before checkpoint reads or canonical scans."""
    async with mutation_lock(conn):
        return await _project(conn, vault, force_reconcile=force_reconcile)


async def _project(conn, vault: Path, *, force_reconcile: bool) -> dict:
    """Apply a journal-fed epoch when possible, retaining full reconciliation as the backstop."""
    async def reconcile() -> dict:
        known, links = await load_projection_state(conn)
        state = vault / ".okengine/corpus"
        for _attempt in range(3):
            before = corpus_epoch(vault)
            if (state / "active.json").exists():
                continue
            scan = scan_vault(vault, known=known, prior_links=links)
            after = corpus_epoch(vault)
            if before == after and not (state / "active.json").exists():
                return await run_epoch(conn, scan, source_epoch=after)
        raise RuntimeError("canonical corpus changed during projection reconciliation; retry")

    if force_reconcile:
        return await reconcile()

    checkpoint = await conn.fetchval(
        "SELECT corpus_epoch FROM projection_runs WHERE ok AND finished_at IS NOT NULL "
        "ORDER BY epoch DESC LIMIT 1")
    current = corpus_epoch(vault)
    if checkpoint is None or (int(checkpoint) == 0 and current > 0):
        return await reconcile()
    delta = journal_delta(vault, int(checkpoint))
    if delta is None:
        return await reconcile()
    source_epoch, affected = delta
    known, prior_links = await load_projection_state(conn)
    # Seed from database rows, then replace only journal-touched paths with filesystem parses.
    relative = {path.removeprefix("wiki/") for path in affected}
    pages = []
    links = {}
    for path, previous in known.items():
        if path in relative:
            continue
        if _structural(posixpath.basename(path)):
            continue  # projected before it was recognized as structural: let this epoch drop it
        fm = previous.get("fm") or {}
        if isinstance(fm, str):
            fm = json.loads(fm)
        row = dict(previous)
        row.update(fm=json.dumps(fm, default=str, sort_keys=True), aliases=_aliases(fm),
                   _unchanged=True)
        pages.append(row)
        links[path] = list(prior_links.get(path, []))
    changed = scan_changed(vault, affected)
    pages.extend(changed.pages)
    links.update(changed.links)
    combined = Scan(pages, links, changed.skipped_dirs, changed.unreadable,
                    excluded=changed.excluded, scanned_at=changed.scanned_at,
                    bytes_parsed=changed.bytes_parsed)
    return await run_epoch(conn, combined, source_epoch=source_epoch, mode="incremental")


async def _run(args) -> int:
    if not DSN:
        print("OKENGINE_PROJECTION_WRITER_DSN is not set", file=sys.stderr)
        return 2
    import asyncpg
    conn = await asyncpg.connect(DSN)
    try:
        if args.dry_run:
            known, links = await load_projection_state(conn)
            stats = await run_epoch(conn, scan_vault(known=known, prior_links=links), dry_run=True)
        else:
            stats = await project(conn)
    finally:
        await conn.close()
    print(json.dumps(stats, indent=2, sort_keys=True))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except Exception as exc:
        print(f"projection failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
