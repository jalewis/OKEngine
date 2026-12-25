#!/usr/bin/env python3
"""okengine.dedupe:same-story — merge duplicate SOURCE pages describing the same story
(no_agent, ZERO LLM tokens).

On a composed multi-pack deployment the same article arrives through several packs' feed
lanes (raw/indicators/... AND raw/detections/... carrying one Hacker News item), and the
ingest lane mints a source page per raw copy — different slugs, same story. Every
per-story count downstream (actor news activity, CVE mentions, theme velocity) then
double-counts, and the boards show two rows for one event.

Detection is DELIBERATELY exact — a wrong merge is worse than a visible duplicate
(no-fabricated-facts). Three signals are computed per page:
  raw : a raw-file BASENAME  (one feed item fetched into two raw/ subtrees);
  url : a normalized URL     (redirector-unwrapped, scheme/www/fragment/
        trailing-slash stripped, stub paths rejected);
  hpd : host + URL path-slug + published DATE (survives an agent-mangled URL path
        segment — observed: /2026/05/ vs /2026/07/ for the same article slug).
Two pages merge only when they agree on >= 2 DISTINCT signal types. One signal is not
enough on real data: agents mis-stamp `raw:` (two different articles carrying one raw
basename) and a single fuzzy key can collide — either alone would tombstone a distinct
story. Two independent agreements is what makes an automatic merge safe. Title-similarity
matching is never attempted — distinct outlets covering one event are distinct sources.

Merge: the fullest body wins; list fields (sources/tags/aliases/related/raw) union into
the winner; missing scalars fill from the loser; references anywhere in wiki/**, the
winner's own included ([[wikilinks]], markdown links that resolve exactly to the loser, and
plain-path frontmatter refs; never prose or URL substrings), rewrite to the winner; the loser is
TOMBSTONED per the engine convention (status: tombstoned + superseded_by + reason —
frontmatter and body preserved, so its `raw:` refs keep those raw files marked processed
and the write path refuses resurrection).

Each group is planned outside the corpus fence and rechecked under it. A page an earlier group
of the same run rewrote is re-snapshotted, so a later group still completes; any other change
aborts the run before it overwrites anything.

Env: WIKI_PATH (/opt/vault) · DEDUPE_STORY_BATCH (max merges/run, default 50)
Usage: same_story_dedupe.py [--vault DIR] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import sys
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from urllib.parse import urlparse

import yaml

# The deployed runtime installs the engine. A checkout may also run this script by path.
sys.path.append(str(Path(__file__).resolve().parents[2] / "src"))
from okengine import corpus_transaction  # noqa: E402

_FM = re.compile(r"\A---[ \t]*\n(.*?\n)---[ \t]*\n?(.*)\Z", re.S)
_SKIP_NAMES = ("INDEX", "_", ".")


def _split(text: str) -> tuple[dict, str]:
    m = _FM.match(text)
    if not m:
        return {}, text
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}, text
    return (fm if isinstance(fm, dict) else {}), m.group(2)


def _raw_basenames(raw_val) -> list[str]:
    """Basenames of the page's raw-file ref(s). The field is a path, a comma-joined
    string of paths (importer quirk), or a list."""
    if not raw_val:
        return []
    items = raw_val if isinstance(raw_val, list) else re.split(r"[,\s]+", str(raw_val))
    out = []
    for it in items:
        it = str(it).strip().strip(",")
        if not it:
            continue
        base = it.rpartition("/")[2].lower()
        out.append(base[:-3] if base.endswith(".md") else base)
    return out


# Redirector hosts whose real target rides in a `?url=`/`?u=`/`?q=` param. Upstream news aggregators deliver
# many links as Google redirects (https://www.google.com/url?...&url=<real>), so without
# unwrapping every one of them normalizes to the SAME low-entropy key and union-find chains
# dozens of unrelated stories into one blob (okcti 2026-07-14 — a 29-page false group).
# Hosts are listed without `www.`; the lookup strips it first.
_REDIRECT_HOSTS = {"google.com", "google.co", "l.facebook.com", "out.reddit.com", "href.li", "t.co"}
_REDIRECT_PARAMS = ("url", "u", "q", "target")
# Normalized-URL path components too generic to identify a story on their own.
_STUB_PATHS = {"", "url", "search", "redirect", "r", "link", "out", "go", "click"}
# Web page extensions to strip from a URL slug. ONLY these — a bare `.` split would wreck
# dotted identifiers that are part of the id, not an extension (arXiv abs/2606.21349 -> 2606).
_WEB_EXTS = (".html", ".htm", ".php", ".aspx", ".asp", ".jsp", ".jspx", ".shtml", ".cfm")


def _slug_of(path: str) -> str:
    """Last path segment with a web extension stripped (but dotted ids preserved)."""
    slug = path.rpartition("/")[2].lower()
    for ext in _WEB_EXTS:
        if slug.endswith(ext):
            return slug[: -len(ext)]
    return slug


def _unwrap_redirect(u: str) -> str:
    """If `u` is a known redirector, return the real target from its query param; else `u`."""
    from urllib.parse import parse_qs
    try:
        p = urlparse(u)
    except ValueError:
        return u
    host = p.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    if host not in _REDIRECT_HOSTS:
        return u
    q = parse_qs(p.query)
    for key in _REDIRECT_PARAMS:
        if q.get(key) and "://" in q[key][0]:
            return q[key][0]
    return u


def _norm_url(u: str) -> str | None:
    """Canonical host+path key, or None when it can't identify a story (stub/empty path).
    Redirector wrappers are unwrapped to the real target first."""
    if not u or "://" not in str(u):
        return None
    try:
        p = urlparse(_unwrap_redirect(str(u).strip()))
    except ValueError:
        return None
    host = p.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    path = p.path.rstrip("/")
    if not host:
        return None
    if _slug_of(path) in _STUB_PATHS:             # no real story slug -> useless (unsafe) key
        return None
    # A query can select the article itself. Keep it byte-for-byte in BOTH
    # keys so host/slug/date cannot erase a distinction the URL key retained.
    return f"{host}{path}" + (f"?{p.query}" if p.query else "")


def _url_slug_key(u: str, published) -> str | None:
    """host + path-basename + published DATE — survives a mangled mid-path segment."""
    n = _norm_url(u)
    if not n or "/" not in n:
        return None
    host = n.partition("/")[0]
    path, separator, query = n.partition("?")
    slug = _slug_of(path)                             # web-ext stripped, dotted ids preserved
    date = str(published or "")[:10]
    if not slug or not date:
        return None
    return f"{host}|{slug}{separator}{query}|{date}"


def group_keys(fm: dict) -> list[str]:
    """The exact-match grouping keys for one source page's frontmatter."""
    keys = [f"raw:{b}" for b in _raw_basenames(fm.get("raw"))]
    n = _norm_url(str(fm.get("url") or ""))
    if n:
        keys.append(f"url:{n}")
    hpd = _url_slug_key(str(fm.get("url") or ""), fm.get("published"))
    if hpd:
        keys.append(f"hpd:{hpd}")
    return keys


_TITLE_STOP = {"with", "from", "after", "that", "this", "into", "your", "being", "could",
               "three", "more", "than", "over", "what", "when", "have", "will", "using",
               "used", "uses", "about", "their", "them", "they", "were", "been", "also",
               "news", "report", "hacker", "the", "and", "for", "are", "new"}


def _page_title(fm: dict, body: str = "") -> str:
    """The page's title: `title:` frontmatter, else the body's first `# ` H1. Many okcti
    source pages keep the title ONLY as the body H1 (no frontmatter title) — the veto must
    see it, or a corrupt-provenance page with no fm title slips through (the npm/ModHeader
    case: raw+url matched, fm title absent, body H1 was the real 'npm botnet' story)."""
    t = fm.get("title")
    if t:
        return str(t)
    for line in (body or "").splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
        if s and not s.startswith(("#", "-", ">", "|", "!", "[")):
            return ""                                # first real content line isn't an H1 -> no title
    return ""


def _title_tokens(fm: dict, body: str = "") -> set:
    """Distinctive lowercase tokens of a page's title (len>=4, minus stopwords) — used only
    as a NEGATIVE signal: two pages whose provenance matches but whose titles share nothing
    are NOT safely the same story (a mis-stamped `raw:`/`url:` points a distinct article at
    another's provenance). We never MATCH on titles (distinct outlets write alike); we veto."""
    t = _page_title(fm, body).lower()
    return {w for w in re.findall(r"[a-z0-9]{4,}", t) if w not in _TITLE_STOP}


def titles_agree(a_fm: dict, b_fm: dict, a_body: str = "", b_body: str = "") -> bool:
    """True unless the two titles are DISJOINT enough to distrust a provenance match. Lenient
    by design (only the egregiously-different case is vetoed): a garbled agent-retype of one
    headline still shares tokens; a wholly different story shares ~none. No title -> no veto."""
    a, b = _title_tokens(a_fm, a_body), _title_tokens(b_fm, b_body)
    if not a or not b:
        return True                                  # nothing to judge -> don't veto
    shared = a & b
    if len(shared) >= 2:
        return True
    jac = len(shared) / len(a | b)
    return jac >= 0.12


_UNION = ("sources", "tags", "aliases", "related", "raw")


def merge_fm(winner: dict, loser: dict) -> dict:
    """Union list fields into the winner; fill missing scalars; never overwrite."""
    out = dict(winner)
    for k in _UNION:
        w = out.get(k)
        l = loser.get(k)
        if not l:
            continue
        wl = w if isinstance(w, list) else ([w] if w else [])
        ll = l if isinstance(l, list) else [l]
        seen, merged = set(), []
        for item in wl + ll:
            key = str(item).strip().strip(",").lower()
            if key and key not in seen:
                seen.add(key)
                merged.append(str(item).strip().strip(","))
        out[k] = merged if len(merged) > 1 else next(iter(merged), None)
    for k, v in loser.items():
        if k not in out or out[k] in (None, "", [], {}):
            if v not in (None, "", [], {}) and k not in ("status", "superseded_by",
                                                         "tombstone_reason"):
                out[k] = v
    return out


# A markdown link `[text](target)`; images are embeds, not citations.
_MD_LINK = re.compile(r"(?<!!)(\[[^\]\n]*\]\()([^)\s]+)(\))")


def _retarget(target: str, loser: str, winner: str, doc_dir: str) -> str | None:
    """The new target when a markdown link target resolves EXACTLY to the loser page, else None.

    Both vault conventions resolve: a wiki-root path (`sources/x`, `/sources/x.md`, how agents
    cite and the reader opens links) and a path relative to the citing page (`../x.md`, how the
    backlink scan resolves). The anchor survives; a URL, a query or any other path is not the
    loser page and stays untouched."""
    path, hash_, anchor = target.partition("#")
    if not path or path.endswith("/") or ":" in path or "?" in path:
        return None
    suffix = ".md" if path.endswith(".md") else ""
    stem = path[: len(path) - len(suffix)]
    if not stem.startswith(".") and stem.lstrip("/") == loser:
        new = ("/" if stem.startswith("/") else "") + winner
    elif not stem.startswith("/") and posixpath.normpath(posixpath.join(doc_dir, stem)) == loser:
        new = posixpath.relpath(winner, doc_dir or ".")
    else:
        return None
    return new + suffix + hash_ + anchor


def retarget_merged_fm(fm: dict, winner: str, losers: list[str]) -> dict:
    """The winner's merged frontmatter with its references to the group retargeted.

    A list entry naming a loser (or the winner itself, unioned in from a loser) now names
    this very page, so it is dropped rather than turned into a self-reference. A scalar
    naming a loser is retargeted to the winner, keeping its `.md` form, so no field is lost."""
    names = {loser + suffix for loser in losers for suffix in ("", ".md")}
    own = {*names, winner, winner + ".md"}
    out = {}
    for key, value in fm.items():
        if isinstance(value, list):
            value = [item for item in value if not (isinstance(item, str) and item in own)]
        elif isinstance(value, str) and value in names:
            value = winner + (".md" if value.endswith(".md") else "")
        out[key] = value
    return out


def _rewrite_refs(text: str, loser: str, winner: str, doc_dir: str = "") -> str:
    """Replace whole wiki targets, markdown-link targets and YAML path values without
    reformatting the page. `doc_dir` is the citing page's directory under wiki/.

    Plain prose paths and URLs are deliberately NOT rewritten (#1096, #1097, #1119): a bare
    `sources/x` in prose or inside `https://host/sources/x` is text, not a reference, and a
    substring rewrite also hits `sources/x-followup`. The tombstone's `superseded_by` still
    resolves a reader who follows one."""
    link = re.compile(r"(\[\[[ \t]*)" + re.escape(loser) + r"(?=(?:\.md)?[ \t]*(?:#|\||\]\]))")

    def markdown(match: re.Match) -> str:
        new = _retarget(match[2], loser, winner, doc_dir)
        return match[0] if new is None else match[1] + new + match[3]

    header = _FM.match(text)
    body_start = header.start(2) if header else 0
    text = text[:body_start] + _MD_LINK.sub(markdown, text[body_start:])
    if header:
        # Scalar spans keep comments, quoting, flow lists and surrounding prose intact.
        spans = []
        try:
            previous = None
            for token in yaml.scan(header[1], Loader=yaml.SafeLoader):
                if (isinstance(token, yaml.tokens.ScalarToken)
                        and not isinstance(previous, yaml.tokens.KeyToken)
                        and token.value in (loser, loser + ".md")):
                    start = header.start(1) + token.start_mark.index
                    end = header.start(1) + token.end_mark.index
                    spans.append((start, end))
                previous = token
        except yaml.YAMLError:
            return text
        for start, end in reversed(spans):
            text = text[:start] + text[start:end].replace(loser, winner, 1) + text[end:]
    return link.sub(lambda match: match[1] + winner, text)


def _rel(path: Path, wiki: Path) -> str:
    """A page's wiki-relative name without the `.md` suffix."""
    return path.relative_to(wiki).with_suffix("").as_posix()


def _merge_groups(groups: dict[str, list[str]]) -> list[list[str]]:
    """Sorted duplicate groups of two or more pages.

    Only merged pairs of two distinct pages enter union-find, so a one-page group is an invariant
    break (okengine#1171), never a duplicate: it is reported on stderr and dropped instead of
    taking a batch slot."""
    out = []
    for members in groups.values():
        if len(members) < 2:
            print(f"same-story: dropped a one-page group, union-find invariant broken: {members}",
                  file=sys.stderr)
            continue
        out.append(sorted(members))
    return sorted(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vault", default=os.environ.get("WIKI_PATH", "/opt/vault"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    batch = int(os.environ.get("DEDUPE_STORY_BATCH", "50"))
    # A genuine same-story group is one article fetched by a handful of pack lanes — a few
    # pages. A large group means a low-entropy key over-matched and union-find chained
    # unrelated stories; merging it would destroy real content. Report, never merge.
    max_group = int(os.environ.get("DEDUPE_STORY_MAX_GROUP", "6"))
    wiki = Path(args.vault) / "wiki"
    src = wiki / "sources"
    if not src.is_dir():
        print("same-story: no sources/ — nothing to do")
        print(json.dumps({"wakeAgent": False}))
        return 0

    # 1) scan (tolerant — pages move mid-scan). Sorted, so every key bucket lists its pages
    #    in one order and a run is reproducible.
    pages: dict[str, dict] = {}                     # rel -> {fm, body, keys}
    key2rels: dict[str, list[str]] = {}
    for p in sorted(src.rglob("*.md")):
        if p.name.startswith(_SKIP_NAMES):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue  # page moved/deleted by a concurrent lane mid-scan
        fm, body = _split(text)
        if not fm or str(fm.get("status") or "").lower() == "tombstoned":
            continue
        rel = _rel(p, wiki)
        keys = group_keys(fm)
        pages[rel] = {"fm": fm, "body": body, "keys": set(keys)}
        # Once per key: `raw:` can list one basename twice (every cross-pack merge winner does),
        # and a page twice in its own bucket would pair with itself.
        for k in dict.fromkeys(keys):
            key2rels.setdefault(k, []).append(rel)

    # 2) union-find, but a pair merges ONLY when it agrees on >=2 distinct key TYPES
    #    (raw / url / hpd). One signal is not enough: agents mis-stamp `raw:` (two different
    #    articles pointing at one raw file) and a single fuzzy key (hpd) can collide — either
    #    alone would tombstone a distinct story. Requiring two independent signals to agree
    #    is what makes an automatic merge safe (okcti 2026-07-14: raw-only and hpd-only false
    #    pairs both correctly left un-merged; the real balochistan dup shares raw+hpd).
    def _kt(k: str) -> str:
        return k.partition(":")[0]

    parent: dict[str, str] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    seen_pairs: set = set()
    for rels in key2rels.values():
        if len(rels) > 200:                        # skip huge low-entropy buckets outright
            continue
        # The sorted scan lists every bucket in one order, so a pair has one spelling.
        for pair in combinations(rels, 2):
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            a, b = pair
            shared_types = {_kt(k) for k in pages[a]["keys"] & pages[b]["keys"]}
            if len(shared_types) >= 2:
                parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for rel in pages:
        if rel in parent:
            groups.setdefault(find(rel), []).append(rel)
    all_dups = _merge_groups(groups)
    oversized = [g for g in all_dups if len(g) > max_group]
    dup_groups = [g for g in all_dups if len(g) <= max_group][:batch]

    for g in oversized:
        print(f"  SKIP oversized group ({len(g)} pages > {max_group}) — likely a low-entropy "
              f"key over-match, NOT merged: {g[0]} + {len(g) - 1} more")

    if not dup_groups:
        print(f"same-story: {len(pages)} source pages scanned, no mergeable duplicate stories"
              f"{f' ({len(oversized)} oversized group(s) skipped)' if oversized else ''}")
        print(json.dumps({"wakeAgent": False}))
        return 0

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    merged = rewritten = vetoed = 0
    published: dict[str, str] = {}                  # rel -> the content this run wrote
    for g in dup_groups:
        for rel in g:
            if rel in published:
                # An earlier group rewrote this page's citations. Re-snapshot it so this
                # group still completes, but only while the page holds exactly what this run
                # wrote: anything else is a concurrent edit, never to be overwritten.
                current = (wiki / f"{rel}.md").read_text(encoding="utf-8")
                if current != published[rel]:
                    raise RuntimeError(f"source changed during dedupe: {rel}")
                pages[rel]["fm"], pages[rel]["body"] = _split(current)
        winner = max(g, key=lambda r: (len(pages[r]["body"]), -len(r)))
        # TITLE VETO: a member whose title is disjoint from the winner's is provenance-matched
        # but topically different (corrupt raw:/url:) — leave it un-merged and report it.
        losers, skipped = [], []
        for r in g:
            if r == winner:
                continue
            agree = titles_agree(pages[winner]["fm"], pages[r]["fm"],
                                 pages[winner]["body"], pages[r]["body"])
            (losers if agree else skipped).append(r)
        for s in skipped:
            print(f"  VETO title-disjoint (provenance matched, NOT merged): {s}  !=  {winner}")
            vetoed += 1
        if not losers:
            continue
        wfm = pages[winner]["fm"]
        for loser in losers:
            wfm = merge_fm(wfm, pages[loser]["fm"])
        print(f"  {winner}  <=  {', '.join(losers)}")
        if args.dry_run:
            merged += len(losers)
            continue
        # winner: merged frontmatter and body, its own references to the losers retargeted
        winner_body = pages[winner]["body"]
        for loser in losers:
            winner_body = _rewrite_refs(winner_body, loser, winner, posixpath.dirname(winner))
        head = yaml.safe_dump(retarget_merged_fm(wfm, winner, losers), sort_keys=False,
                              allow_unicode=True).rstrip()
        winner_text = f"---\n{head}\n---\n{winner_body}"
        tombstones = {}
        # losers: tombstone (engine convention — fm+body preserved, raw: refs keep the
        # raw files marked processed; the write path refuses resurrection)
        for loser in losers:
            lfm = dict(pages[loser]["fm"])
            lfm["status"] = "tombstoned"
            lfm["tombstone_reason"] = f"same-story duplicate of {winner}"
            lfm["superseded_by"] = winner
            try:
                lfm["version"] = int(lfm.get("version", 1)) + 1
            except (TypeError, ValueError):
                lfm["version"] = 2
            lfm["last_updated"] = now
            lhead = yaml.safe_dump(lfm, sort_keys=False, allow_unicode=True).rstrip()
            tombstones[loser] = f"---\n{lhead}\n---\n{pages[loser]['body']}"
        # Discover inbound references outside the fence. Recheck the entire write
        # set under the fence before publishing anything from this snapshot.
        references = {}
        loser_set = set(losers)
        for p in sorted(wiki.rglob("*.md")):
            if p.name.startswith(_SKIP_NAMES):
                continue
            rel = _rel(p, wiki)
            if rel == winner or rel in loser_set:
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            new = text
            for loser in losers:
                # The basename gate admits page-relative links (`../07/x.md`) too.
                if posixpath.basename(loser) in new:
                    new = _rewrite_refs(new, loser, winner, posixpath.dirname(rel))
            if new != text:
                references[p] = (text, new)
        with corpus_transaction.mutation(Path(args.vault), writer="okengine.dedupe:same-story",
                                         operation=winner, tracking="touched"):
            for rel in [winner, *losers]:
                current = (wiki / f"{rel}.md").read_text(encoding="utf-8")
                if _split(current) != (pages[rel]["fm"], pages[rel]["body"]):
                    raise RuntimeError(f"source changed during dedupe: {rel}")
            for path, (before, _) in references.items():
                if path.read_text(encoding="utf-8") != before:
                    raise RuntimeError(f"citation changed during dedupe: {path}")
            # Publish citations before tombstones so a failed write can be retried.
            for path, (_, after) in references.items():
                corpus_transaction.touch(path)
                path.write_text(after, encoding="utf-8")
                published[_rel(path, wiki)] = after
                rewritten += 1
            for rel, content in {winner: winner_text, **tombstones}.items():
                path = wiki / f"{rel}.md"
                corpus_transaction.touch(path)
                path.write_text(content, encoding="utf-8")
                published[rel] = content
            merged += len(losers)

    print(f"same-story: {len(dup_groups)} duplicate group(s), {merged} page(s) "
          f"{'would be ' if args.dry_run else ''}tombstoned, "
          f"{rewritten} citing page(s) rewritten"
          f"{f', {vetoed} title-vetoed' if vetoed else ''}"
          f"{f', {len(oversized)} oversized group(s) skipped' if oversized else ''}")
    print(json.dumps({"wakeAgent": False}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
