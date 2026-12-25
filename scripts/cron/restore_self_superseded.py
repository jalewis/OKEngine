#!/usr/bin/env python3
"""Repair pages whose lifecycle fields point at themselves (okengine#1163). Dry-run by default.

corpus_audit's lifecycle rows count two shapes; this repairs both (corpus_audit_identity has the
contract):

- **Hidden subject.** A tombstone whose `superseded_by`/`redirect_to` names the page itself, with
  no live page of the same slug elsewhere in its namespace. Readers refuse a tombstone and the
  redirect leads back to it, so the subject is unreachable. The pre-okengine#663 partition-dup
  drain made these by merging a tombstoned copy into its live twin. The page is restored to live:
  its retirement fields are removed and it is stamped `needs_review: true`, because whoever retired
  it believed a canonical copy existed. A tombstone with a live same-slug twin is only reported:
  collapsing that pair is dedup_partition_collisions' job.
- **Stray retirement fields on a live page.** `tombstone_reason`/`redirect_to` on a page that is
  not tombstoned, or a `superseded_by` on a status that names no successor. When they point at the
  page itself they record nothing and are removed. When they name a successor elsewhere or carry
  only a reason, they record a retirement nobody finished: that is reported, because completing it
  (tombstone_entity) or abandoning it is a curation decision. An empty or null value (a lane's
  placeholder, or what a write path leaves when it cannot drop a key) is already absent. A `superseded`/`retired` record that names itself as successor is reported, not
  changed: which record replaced it is the producing lane's decision.

Writes go below the MCP write path (a resurrection is exactly what the write path refuses), under
the corpus fence with a recheck: a page that changed since the scan is never overwritten.

Env: WIKI_PATH (default /opt/vault).
Usage: restore_self_superseded.py [--namespace NS] [--apply]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine_package  # noqa: E402
engine_package.ensure()
from okengine import corpus_transaction  # noqa: E402
import corpus_audit_identity as identity  # noqa: E402  — the lifecycle-field contract

_FM_RE = re.compile(r"\A---[ \t]*\n(.*?\n)---[ \t]*\n?(.*)\Z", re.S)
_LIFECYCLE = ("superseded_by", *identity.RETIREMENT_FIELDS)
_SKIP_NAMES = {"INDEX.md", "index.md", "log.md"}


def _parse(text: str) -> tuple[dict, str] | None:
    match = _FM_RE.match(text)
    if not match:
        return None
    try:
        fm = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return None
    return (fm, match.group(2)) if isinstance(fm, dict) else None


def _render(fm: dict, body: str) -> str:
    head = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).rstrip()
    return f"---\n{head}\n---\n{body}"


def _self_refs(key: str, fm: dict) -> bool:
    own = {key, str(fm.get("id") or "").strip()} - {""}
    return any(identity.lifecycle_ref(fm.get(field)) in own
               for field in ("superseded_by", "redirect_to") if fm.get(field))


def repair(key: str, fm: dict, live_twin: bool) -> tuple[dict | None, str]:
    """The repaired frontmatter (None = leave the page alone) and what happened, for the report."""
    status = str(fm.get("status") or "").strip().lower()
    own = {key, str(fm.get("id") or "").strip()} - {""}
    self_ref = _self_refs(key, fm)
    if status == "tombstoned":
        if not self_ref:
            return None, ""
        if live_twin:
            return None, "blocked: a live page with this slug exists (run dedup_partition_collisions)"
        out = {k: v for k, v in fm.items() if k not in ("status", *_LIFECYCLE)}
        if out.get("review_status") == "dropped-tombstoned":   # review_autoverify's retirement stamp
            out.pop("review_status")
            out.pop("review_checked_at", None)
        out["needs_review"] = True
        return out, "restored: tombstone superseded by itself, subject was hidden"
    if status in identity.SUCCESSOR_STATUSES and self_ref:
        return None, f"reported: `{status}` record names itself as successor (lane decision)"
    stray = [k for k in identity.RETIREMENT_FIELDS if identity.present(fm.get(k))]
    successor = identity.lifecycle_ref(fm.get("superseded_by"))
    if successor and status not in identity.SUCCESSOR_STATUSES:
        stray.append("superseded_by")
    if not stray:
        return None, ""
    if not self_ref:
        # A reason or a successor elsewhere records an intent to retire the page that nobody
        # completed: finishing it (tombstone_entity) or abandoning it is a curation decision.
        return None, ("reported: unfinished retirement (" + ", ".join(sorted(stray))
                      + (f" → {successor}" if successor and successor not in own else "") + ")")
    # Pointing at itself, the fields record no intent at all: they are merge debris.
    return {k: v for k, v in fm.items() if k not in stray}, "cleared: " + ", ".join(sorted(stray))


def plan(root: Path, namespace: str | None) -> tuple[dict[Path, tuple[str, str]], list[str]]:
    """{page: (text read, text to write)} and the report lines. Reads only."""
    wiki = root / "wiki"
    base = wiki / namespace if namespace else wiki
    pages: dict[Path, tuple[str, dict, str]] = {}
    live_slugs: set[tuple[str, str]] = set()
    for p in sorted(base.rglob("*.md")):
        if p.name in _SKIP_NAMES or any(part.startswith(("_", ".")) for part in p.relative_to(wiki).parts):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        parsed = _parse(text)
        if parsed is None:
            continue
        fm, _body = parsed
        rel = p.relative_to(wiki)
        if str(fm.get("status") or "").strip().lower() != "tombstoned":
            live_slugs.add((rel.parts[0], p.stem.lower()))
        if any(identity.present(fm.get(k)) for k in _LIFECYCLE):
            pages[p] = (text, fm, parsed[1])
    writes: dict[Path, tuple[str, str]] = {}
    report: list[str] = []
    for p, (text, fm, body) in pages.items():
        rel = p.relative_to(wiki)
        key = rel.as_posix()[:-3]
        twin = (rel.parts[0], p.stem.lower()) in live_slugs
        new_fm, note = repair(key, fm, twin)
        if note:
            report.append(f"{key}: {note}")
        if new_fm is not None:
            writes[p] = (text, _render(new_fm, body))
    return writes, report


def _digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def _current(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def apply(root: Path, writes: dict[Path, tuple[str, str]]) -> list[Path]:
    """Publish the planned pages under the corpus fence. Returns the pages that changed since the
    scan and were therefore left alone; everything else was written."""
    with corpus_transaction.mutation(root, writer="restore_self_superseded",
                                     operation="lifecycle-repair", tracking="touched"):
        moved = [p for p, (before, _new) in writes.items() if _digest(_current(p)) != _digest(before)]
        for p, (_before, new) in writes.items():
            if p in moved:
                continue
            corpus_transaction.touch(p)
            p.write_text(new, encoding="utf-8")
    return moved


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="restore_self_superseded.py", description=__doc__.split("\n")[0])
    ap.add_argument("--namespace", default="")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--root", default=os.environ.get("WIKI_PATH", "/opt/vault"))
    args = ap.parse_args(argv)
    root = Path(args.root)
    if not (root / "wiki").is_dir():
        print(f"restore-self-superseded: no wiki/ under {root}")
        print(json.dumps({"wakeAgent": False}))
        return 1
    writes, report = plan(root, args.namespace.strip() or None)
    for line in report:
        print(f"   {line}")
    moved = apply(root, writes) if args.apply and writes else []
    restored = sum(1 for line in report if ": restored:" in line)
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"restore-self-superseded: {mode} — {len(writes) - len(moved)} page(s) "
          f"{'written' if args.apply else 'to write'} ({restored} hidden subject(s) restored), "
          f"{sum(1 for line in report if ': blocked:' in line)} blocked, "
          f"{sum(1 for line in report if ': reported:' in line)} reported"
          + (f", {len(moved)} changed during the run and left alone" if moved else ""))
    print(json.dumps({"wakeAgent": False}))
    return 1 if moved else 0


if __name__ == "__main__":
    sys.exit(main())
