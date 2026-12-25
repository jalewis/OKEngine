"""Bounded ripgrep search service for the reader."""
from __future__ import annotations

import re
from pathlib import Path

import yaml
from fastapi import HTTPException
from yaml import YAMLError  # bare name: cosmic-ray cannot mutate a dotted exception

# libyaml parses a page head several times faster; the reader image ships it. Same semantics.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

_HEAD_BYTES = 8192
_SLUG_SPLIT = re.compile(r"[-_/.\s]+")


def _page_names(path: Path) -> tuple[str, list[str]]:
    """Frontmatter ``title`` (or ``name``) and ``aliases`` from the head of a page.

    Search ranks on what a page is called, not only on its filename: an alias such
    as ``AOF`` must outrank a slug that merely contains those letters (okengine#1159).
    A missing, unreadable or unparsable header yields no names, never an error: that includes an
    impossible date such as ``2026-02-30``, which the YAML loader raises as ``ValueError``.
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            head = handle.read(_HEAD_BYTES)
    except OSError:
        return "", []
    if not head.startswith("---"):
        return "", []
    block, closed, _rest = head[3:].partition("\n---")
    if not closed:
        return "", []
    try:
        meta = yaml.load(block, Loader=_YAML_LOADER)  # nosec B506 - SafeLoader/CSafeLoader
    except (YAMLError, ValueError):
        return "", []
    if not isinstance(meta, dict):
        return "", []
    title = meta.get("title") or meta.get("name") or ""
    aliases = meta.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    if not isinstance(aliases, list):
        aliases = []
    return str(title).strip(), [
        str(alias).strip() for alias in aliases if alias is not None and str(alias).strip()
    ]


def _word_in(needle: str, text: str) -> bool:
    """``needle`` occurs in ``text`` as whole words (case-folded)."""
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", text) is not None


def _prefix_of_a_word(needle: str, text: str) -> bool:
    """``needle`` starts a word of ``text`` (case-folded): ``kubern`` in ``Kubernetes``."""
    return re.search(rf"(?<!\w){re.escape(needle)}", text) is not None


def _rank(query: str, title: str, aliases: list[str], slug: str, snippet: str) -> int:
    """Lower is better: exact name, name word, slug word, the start of a name or slug word, text
    word, then bare substring. A partial query (``kubern``) still finds the page it names before
    pages that merely mention a word; a substring inside a word stays last (okengine#1159)."""
    names = [name.casefold() for name in (title, *aliases) if name]
    if query in names:
        return 0
    if any(_word_in(query, name) for name in names):
        return 1
    if query in _SLUG_SPLIT.split(slug.casefold()) or _word_in(query, slug.casefold()):
        return 2
    if any(_prefix_of_a_word(query, name) for name in (*names, slug.casefold())):
        return 3
    if _word_in(query, snippet.casefold()):
        return 4
    return 5


def search(request, query: str, limit: int, *, wiki, guard, semaphore, excluded_dirs,
           namespaces, subprocess_module, tombstoned):
    query = query.strip()
    if len(query) < 2:
        return {"q": query, "results": []}
    release = guard(request, semaphore)
    ignore = ["!*.bak.*", "!_?*", "!INDEX.md", "!index.md", "!INDEX-*", "!index-*"]
    glob_args = ["-g", "*.md"]
    for pattern in ignore:
        glob_args += ["-g", pattern]
    command = [
        "rg", "-i", "-F", "-m1", "--no-heading", "-n", "--no-messages",
        "--max-columns", "240", *glob_args, "--", query, str(wiki),
    ]
    # The guard covers the per-row head reads as well as ripgrep: they cost more than the grep on a
    # broad query, so releasing the slot before them left that work unthrottled (okengine#1167).
    try:
        try:
            process = subprocess_module.run(
                command, capture_output=True, timeout=12, text=True
            )
        except FileNotFoundError as exc:
            raise HTTPException(503, "ripgrep not installed") from exc
        except subprocess_module.TimeoutExpired:
            return {"q": query, "results": [], "truncated": True}
        rows = _rows(query, process.stdout, wiki=wiki, excluded_dirs=excluded_dirs,
                     namespaces=namespaces, tombstoned=tombstoned)
    finally:
        release()
    rows.sort(key=lambda row: (row["_rank"], row["dir"], row["path"]))
    for row in rows:
        del row["_rank"]
    return {
        "q": query,
        "total": len(rows),
        "results": rows[: max(1, min(limit, 100))],
    }


def _cap_order(query: str, stdout: str) -> list[str]:
    """ripgrep's lines in a stable order, so the 1500-row cap keeps the same pages on every run.

    ripgrep prints in its parallel walk's order, which varies run to run, so a query reaching the
    cap returned a different result set each time (okengine#1206). Pages whose file name contains
    the query come first (they are the likeliest best ranks, and must not fall past the cap), then
    path order. Sorting the output costs 6-19 ms on okcti's broadest queries; ``rg --sort path``
    walks single-threaded and cost 1.6-3.8 s more per query.
    """
    needle = query.casefold()

    def key(line: str) -> tuple[bool, str]:
        path = line.partition(":")[0]
        return needle not in Path(path).name.casefold(), path

    return sorted(stdout.splitlines(), key=key)


def _rows(query: str, stdout: str, wiki, excluded_dirs, namespaces, tombstoned) -> list[dict]:
    """One ranked row per matching page (at most 1500); reads each page head for tombstone and names."""
    base = wiki.resolve()
    seen, rows = set(), []
    for line in _cap_order(query, stdout):
        parts = line.split(":", 2)
        if len(parts) < 3:
            continue
        file_path, _line_number, text = parts
        try:
            relative = str(Path(file_path).resolve().relative_to(base))
        except (ValueError, OSError):
            continue
        relative = relative[:-3] if relative.endswith(".md") else relative
        if namespaces(Path(file_path)) & excluded_dirs():
            continue
        if relative in seen:
            continue
        seen.add(relative)
        if tombstoned(Path(file_path)):
            continue
        directory = relative.split("/", 1)[0]
        slug = Path(relative).name
        title, aliases = _page_names(Path(file_path))
        snippet = re.sub(r"\s+", " ", text).strip()[:200]
        rows.append(
            {
                "path": relative,
                "dir": directory,
                "title": title or slug,
                "snippet": snippet,
                "_rank": _rank(query.casefold(), title, aliases, slug, snippet),
            }
        )
        if len(rows) >= 1500:
            break
    return rows
