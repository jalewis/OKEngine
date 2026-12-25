#!/usr/bin/env python3
"""strip_entity_source_fields.py — remove source-document fields that leaked onto entity pages.

The entity-backfill lane used to copy the frontmatter of the source it was reading onto the entity
it wrote (`source_feed`, `source_kind`, `published`, `authors`, ...). The write path now refuses
that; this repairs the pages written before. What counts as a leak is defined once, in
`okengine.source_provenance`, shared with the write path.

DRY-RUN BY DEFAULT: it prints what it would change and writes nothing until `--apply`.

Only whole top-level keys are removed, at the line level, so the rest of the page is byte-identical.
Each rewrite is verified before it is written (the parsed frontmatter must equal the original
minus the removed keys, and the body must be unchanged); a page that fails verification is left
alone and counted as `mismatch`. Tombstoned pages and `type: source` pages are history/inputs and
are never touched. Run it as the vault's writer uid, never root.

Usage: strip_entity_source_fields.py [--vault DIR] [--apply]      (default vault: $WIKI_PATH or /opt/vault)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import yaml

from okengine.source_provenance import leaked_fields

_PAGE = re.compile(r"\A(---[ \t]*\n)(.*?)(\n---[ \t]*(?:\n|\Z))(.*)\Z", re.S)
_TOP_KEY = re.compile(r"^([A-Za-z_][\w.-]*):")


def _cited_sources(wiki: Path, fm: dict) -> list[dict]:
    """Frontmatter of every source page this entity cites that exists on disk."""
    found = []
    for ref in fm.get("sources") or []:
        rel = str(ref).strip().removesuffix(".md")
        if not rel.startswith("sources/"):
            continue
        try:
            text = (wiki / f"{rel}.md").read_text(encoding="utf-8")
        except (OSError, ValueError):  # missing, unreadable, or not UTF-8
            continue
        match = _PAGE.match(text)
        try:
            parsed = yaml.safe_load(match.group(2)) if match else None
        except yaml.YAMLError:
            parsed = None
        if isinstance(parsed, dict):
            found.append(parsed)
    return found


def _without_keys(head: str, drop: set[str]) -> str:
    """The frontmatter text minus whole top-level key blocks (the key line and its continuation)."""
    kept, skipping = [], False
    for line in head.split("\n"):
        match = _TOP_KEY.match(line)
        if match:
            skipping = match.group(1) in drop
        if not skipping:
            kept.append(line)
    return "\n".join(kept)


def clean_page(wiki: Path, text: str) -> tuple[str | None, list[str], str]:
    """(new text or None, keys removed, status): status is clean | would-change | mismatch | skipped."""
    match = _PAGE.match(text)
    if not match:
        return None, [], "skipped"
    try:
        fm = yaml.safe_load(match.group(2))
    except yaml.YAMLError:
        return None, [], "skipped"
    if not isinstance(fm, dict) or fm.get("type") == "source" or fm.get("status") == "tombstoned":
        return None, [], "skipped"
    drop = leaked_fields(fm, _cited_sources(wiki, fm))
    if not drop:
        return None, [], "clean"
    head = _without_keys(match.group(2), set(drop))
    try:
        reparsed = yaml.safe_load(head)
    except yaml.YAMLError:
        return None, drop, "mismatch"
    expected = {k: v for k, v in fm.items() if k not in drop}
    new = match.group(1) + head + match.group(3) + match.group(4)
    if reparsed != expected or _PAGE.match(new).group(4) != match.group(4):
        return None, drop, "mismatch"
    return new, drop, "would-change"


def _write_atomically(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".strip-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(vault: Path, apply: bool = False, max_examples: int = 5) -> dict:
    wiki = vault / "wiki"
    report: dict = {"vault": str(vault), "applied": apply, "pages": 0, "changed": 0, "mismatch": 0,
                    "unreadable": 0, "keys": {}, "examples": []}
    for path in sorted((wiki / "entities").rglob("*.md")):
        if path.name == "INDEX.md":
            continue
        report["pages"] += 1
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            report["unreadable"] += 1
            continue
        new, dropped, status = clean_page(wiki, text)
        if status == "mismatch":
            report["mismatch"] += 1
        if status != "would-change":
            continue
        report["changed"] += 1
        for key in dropped:
            report["keys"][key] = report["keys"].get(key, 0) + 1
        if len(report["examples"]) < max_examples:
            report["examples"].append({"page": str(path.relative_to(wiki)), "removed": dropped})
        if apply:
            _write_atomically(path, new)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="strip_entity_source_fields.py", description=__doc__.split("\n")[0])
    ap.add_argument("--vault", default=os.environ.get("WIKI_PATH", "/opt/vault"))
    ap.add_argument("--apply", action="store_true", help="write the changes (default: report only)")
    args = ap.parse_args(argv)
    vault = Path(args.vault)
    if not (vault / "wiki" / "entities").is_dir():
        print(f"strip-entity-source-fields: no wiki/entities under {vault}", file=sys.stderr)
        return 2
    report = run(vault, apply=args.apply)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["mismatch"] else 0


if __name__ == "__main__":
    sys.exit(main())
