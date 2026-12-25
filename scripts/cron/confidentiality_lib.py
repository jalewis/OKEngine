"""confidentiality_lib — pages an operator marked as not for generated listings.

A page whose frontmatter sets `confidentiality:` to anything other than `public` (for example
`internal-not-public`, on an operator note about a deal that is not yet announced) stays readable
in the vault but is never listed by a generated page: the event ledger and event-scoring
dashboards, the root index, and the per-directory INDEX tree. On one live vault those four listed
such a deal page, with a title that stated the undisclosed deal, three days after it was filed.

The value set matches the rule packs already use to keep these pages out of exported briefs.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

import yaml
from yaml import YAMLError

_BLOCK = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
_FIELD = re.compile(r"^confidentiality:[ \t]*(.*?)[ \t]*$", re.M)
# A top-level key line, quoted or not: YAML keeps the LAST of duplicate keys, so every one is read.
_TOP_FIELD = re.compile(r"""^["']?confidentiality["']?[ \t]*:[ \t]*(.*?)[ \t]*$""", re.M)
_PUBLIC = ("", "public")


def is_restricted(fm: Mapping[str, Any] | None) -> bool:
    """True when a page's frontmatter marks it as anything other than public."""
    value = str((fm or {}).get("confidentiality") or "").strip().strip("'\"").strip().lower()
    return value not in _PUBLIC


def _value_is_restricted(raw: str) -> bool:
    """One duplicate key's value, read as YAML would read it alone (a comment, `null`, quotes)."""
    try:
        value = yaml.safe_load(raw)
    except (YAMLError, ValueError, TypeError, RecursionError):
        value = raw
    return is_restricted({"confidentiality": value})


def page_is_restricted(path: Path, fm: Mapping[str, Any] | None = None) -> bool:
    """`is_restricted` for a page on disk — the one check every listing and count uses.

    The frontmatter is parsed as YAML, the same reading packs use for exported briefs. When the
    YAML does not parse (an unquoted colon in a hand-filed title is enough), the page is public only
    when the block names `confidentiality` exactly once, on a clean `confidentiality: <value>` line
    whose value is public; any other mention (a quoted key, a space before the colon, a value on
    the next line, a flow map) fails closed. A leading byte-order mark is ignored, and a duplicate
    top-level key with a non-public value is restricted even though YAML keeps only the last one.
    An unreadable page is not restricted by this check: listing builders decide separately
    whether to show a page they cannot read.

    A caller that already parsed the frontmatter passes it as `fm`. A non-public value, or no
    `confidentiality` key at all, is decided from `fm` without re-reading the page; a public value
    re-reads the page, because YAML kept only the last of duplicate keys and an earlier non-public
    one must still count. Otherwise YAML runs only when the block mentions `confidentiality` at
    all, so a listing pays a file read, not a parse, per page.
    """
    if fm:
        if is_restricted(fm) or "confidentiality" not in fm:
            return is_restricted(fm)
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    block = _BLOCK.match(text.lstrip("\ufeff"))
    if not block or "confidentiality" not in block.group(1):
        return False
    body = block.group(1)
    try:
        fm = yaml.safe_load(body)
    except (YAMLError, ValueError, TypeError, RecursionError):  # ValueError: an impossible date
        fm = None
    if isinstance(fm, dict):
        # A duplicate top-level key: YAML kept the last value, so a non-public earlier one still counts.
        values = _TOP_FIELD.findall(body)
        return is_restricted(fm) or (len(values) > 1 and any(map(_value_is_restricted, values)))
    # The YAML does not parse: public only when the block names the key once, as a clean
    # `confidentiality: public` (or empty) line. Any other mention fails closed.
    field = _FIELD.search(body)
    if body.count("confidentiality") == 1 and field and field.group(1):
        return is_restricted({"confidentiality": field.group(1)})
    return True
