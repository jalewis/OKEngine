"""Is an entity write grounded in the sources selected for it?

The entity-backfill lane wrote entities its selected source never mentioned: on one live vault 8 of
the 12 sources behind writes to a single entity never named it, and the lane's own receipts said
"does not contain entity-worthy evidence, but the entity ...". The write path
(`okengine.write_services.convergence`) refuses such a write with `grounding_reject`. Everything
here is pure: the caller supplies the manifest and sources paths and the page already on disk.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

SUFFIX_WORDS = frozenset({
    "inc", "corp", "corporation", "co", "company", "llc", "ltd", "limited", "plc", "gmbh", "ag",
})
_FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
MIN_NAME_CHARS = 3


def leading_frontmatter(text: str) -> dict:
    """The mapping in a page's leading `---` block, or {} when absent, invalid, or not a mapping."""
    head = _FRONTMATTER.match(text)
    try:
        fm = yaml.safe_load(head.group(1)) if head else {}
    except yaml.YAMLError:
        return {}
    return fm if isinstance(fm, dict) else {}



def page_frontmatter(target: Path | None) -> dict:
    """The frontmatter of the page at `target`, or {} when there is none or it is unreadable."""
    if target is None or not target.is_file():
        return {}
    try:
        return leading_frontmatter(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # unreadable, or not UTF-8: no names from the page on disk
        return {}

def selected_sources(manifest_path: Path, sources_root: Path) -> list[tuple[dict, str]]:
    """The sources a selection manifest names, as (frontmatter, text), confined to `sources_root`.

    Empty when the manifest is absent or unreadable. "Unknown" is never read as "nothing selected":
    callers treat an empty result as unable to verify and change nothing.
    """
    try:
        manifest = json.loads(Path(manifest_path).read_text())
        selected = manifest.get("selected") or [] if isinstance(manifest, dict) else []
    except (OSError, ValueError, TypeError):
        return []
    root = Path(sources_root).resolve()
    found: list[tuple[dict, str]] = []
    for item in selected if isinstance(selected, list) else []:
        rel = str(item).rpartition("|")[0] or str(item)
        try:
            candidate = (root / rel.strip().lstrip("/")).resolve()
            candidate.relative_to(root)
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        found.append((leading_frontmatter(text), text))
    return found


def searchable_text(fm: dict, text: str) -> str:
    """A source's title and body: what it says. Other frontmatter (tags, ids, publisher labels) is
    the operator's or a lane's annotation; an `acme-widgets-competitor` tag must not ground an
    entity named Acme Widgets."""
    head = _FRONTMATTER.match(text)
    body = text[head.end():] if head else text
    return f"{fm.get('title') or ''}\n{body}"


def plain_phrase(text: Any) -> str:
    """Lowercased words joined by single spaces and padded, for whole-phrase containment."""
    return " " + " ".join(re.findall(r"[a-z0-9]+", str(text).lower())) + " "


def entity_names(fm: dict, path: str, existing: dict | None = None) -> set[str]:
    """Every name the entity answers to: the payload's, the page already on disk, and its slug."""
    names: list[Any] = []
    for page in (fm, existing or {}):
        for field in ("name", "title", "aliases"):
            value = page.get(field)
            names.extend(value if isinstance(value, list) else [value])
    names.append(Path(path).stem.replace("-", " ").replace("_", " "))
    variants: set[str] = set()
    for name in names:
        words = re.findall(r"[a-z0-9]+", str(name or "").lower())
        if words:
            variants.add(" ".join(words))
        while len(words) > 1 and words[-1] in SUFFIX_WORDS:
            words = words[:-1]
            variants.add(" ".join(words))
    return {variant for variant in variants if len(variant) >= MIN_NAME_CHARS}


def grounding_reject(
    fm: dict, path: str, selected: list[tuple[dict, str]], existing: dict | None = None
) -> str | None:
    """A refusal when no selected source names the entity; None when grounded or unverifiable.

    The refusal asks for `skipped`, not `rejected`: the selector acknowledges only accepted,
    duplicate and skipped, so a rejected item would be selected again on every run.
    """
    if not selected:
        return None  # cannot verify (no readable manifest): never a reason to refuse
    names = entity_names(fm, path, existing)
    if not names:
        return None
    said = [plain_phrase(searchable_text(source_fm, text)) for source_fm, text in selected]
    if any(f" {name} " in phrase for name in names for phrase in said):
        return None
    shown = sorted(names, key=len)[-1]
    return (
        f"rejected: none of the selected sources names '{shown}', so the entity write is not "
        "grounded in the evidence it would cite. TERMINAL: do not retry, and do not call another "
        "tool. Emit the required fenced okengine-receipt now with disposition skipped and the "
        "reason 'selected source does not mention the entity'."
    )
