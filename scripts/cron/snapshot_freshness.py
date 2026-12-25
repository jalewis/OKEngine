#!/usr/bin/env python3
"""snapshot_freshness — do the engine's snapshot histories still grow, and does the operator see
the growing copy? (okengine#1152)

Four engine lanes append one dated row per run to a history page under ``wiki/operational/``.
Trend lines and the planned series charts (#1151) read those rows. A history fails in two ways,
and neither one shows on its producer's run status:

* **Stale history**: the newest row is older than twice the producer's cadence. The lane is paused,
  failing before the append, or writing somewhere else.
* **Shadow copy**: a page with the history's name exists outside ``operational/``, or the pack's
  cockpit ``dashboards:`` nav lists one. The producer never writes that copy, so the operator
  reads a table that stopped growing while the real history keeps going. On one deployment the nav
  listed ``dashboards/kb-health-snapshots`` and ``dashboards/page-quality-snapshots``, single-row
  copies from 2026-06-29, while ``operational/`` held 160 daily rows.

A missing history or a history with no parseable row is ``unknown``, never stale: nothing was
measured. Fleet-health renders the findings; they are informational and never enter its lane
buckets, overall state or wakeAgent.
"""
from __future__ import annotations

import math
import re
from datetime import date
from pathlib import Path

import yaml
from yaml import YAMLError

#: Producer script (basename) -> the wiki-relative history it appends to, without ``.md``.
PRODUCERS = {
    "lint_watcher.py": "operational/queue-snapshots",
    "page_quality_audit.py": "operational/page-quality-snapshots",
    "detect_field_loss.py": "operational/field-loss-snapshots",
    "kb_health.py": "operational/kb-health-snapshots",
}
#: A history row starts with its ISO date in the first cell.
_ROW_DATE = re.compile(r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|", re.MULTILINE)
_ICON = {"ok": "🟢", "warn": "🟡", "unknown": "⚪"}


def newest_row(text: str) -> date | None:
    """The newest valid row date in a snapshot table, or None when no row parses."""
    newest = None
    for raw in _ROW_DATE.findall(text):
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            continue
        if newest is None or day > newest:
            newest = day
    return newest


def max_age_days(interval_s: float) -> int:
    """Twice the producer's cadence in whole days, and never under one day (rows are dated)."""
    return max(1, math.ceil(2 * interval_s / 86400))


def producer_jobs(jobs: list) -> dict[str, dict]:
    """History path -> the enabled job that appends to it."""
    found: dict[str, dict] = {}
    for job in jobs:
        if not isinstance(job, dict) or not job.get("enabled", True):
            continue
        history = PRODUCERS.get(Path(str(job.get("script") or "")).name)
        if history:
            found[history] = job
    return found


def check_histories(jobs: list, wiki: Path, today: date, interval) -> list[tuple[str, str, str]]:
    """``(state, page, detail)`` for each enabled producer's history. ``interval`` maps a cron
    expression to seconds between fires, or None when it cannot."""
    findings = []
    for history, job in sorted(producer_jobs(jobs).items()):
        expr = (job.get("schedule") or {}).get("expr", "")
        interval_s = interval(expr)
        if not interval_s:
            findings.append(("unknown", history,
                             f"cadence of {job.get('name')} ({expr!r}) is unknown"))
            continue
        limit = max_age_days(interval_s)
        try:
            text = (wiki / f"{history}.md").read_text(encoding="utf-8", errors="replace")
        except OSError:
            findings.append(("unknown", history,
                             f"no history yet ({job.get('name')} has not appended a row)"))
            continue
        newest = newest_row(text)
        if newest is None:
            findings.append(("unknown", history, "history has no parseable dated row"))
            continue
        age = (today - newest).days
        if age > limit:
            findings.append(("warn", history,
                             f"newest row {newest} is {age} days old; {job.get('name')} runs "
                             f"{expr!r}, so a row older than {limit} days means it stopped "
                             f"appending"))
        else:
            findings.append(("ok", history, f"newest row {newest} ({age} days old, limit {limit})"))
    return findings


def cockpit_nav(vault: Path) -> list[str]:
    """Page paths the pack's cockpit ``dashboards:`` nav lists. Reads the governing composed schema
    when present, else ``schema.yaml``, as the cockpit does; an unreadable schema lists nothing."""
    for candidate in (vault / ".okengine" / "composed-schema.yaml", vault / "schema.yaml"):
        if candidate.is_file():
            try:
                schema = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            except (OSError, YAMLError):
                return []
            break
    else:
        return []
    cockpit = schema.get("cockpit") if isinstance(schema, dict) else None
    groups = cockpit.get("dashboards") if isinstance(cockpit, dict) else None
    paths = []
    for group in groups if isinstance(groups, list) else []:
        items = group.get("items") if isinstance(group, dict) else None
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("path"):
                paths.append(str(item["path"]).strip().strip("/"))
    return paths


def check_shadows(wiki: Path, nav: list[str]) -> list[tuple[str, str, str]]:
    """``(state, page, detail)`` for each copy of a producer history that no producer writes:
    a nav entry naming a history at another path, or a same-named page in another namespace."""
    findings = []
    by_name = {history.rsplit("/", 1)[-1]: history for history in PRODUCERS.values()}
    for path in nav:
        history = by_name.get(path.rsplit("/", 1)[-1])
        if history and path != history:
            findings.append(("warn", path,
                             f"the cockpit dashboards nav lists {path}, but the producer appends "
                             f"to {history}; point the nav at {history}"))
    flagged = {page for _state, page, _detail in findings}
    for name, history in sorted(by_name.items()):
        # rglob: a copy in a sharded or nested namespace is still shown (the cockpit lists
        # dashboards/ recursively); _archive/ and hidden segments are deliberately retired.
        for copy in sorted(wiki.rglob(f"{name}.md")):
            rel = copy.relative_to(wiki)
            page = rel.with_suffix("").as_posix()
            if page == history or page in flagged or any(
                    part.startswith(("_", ".")) for part in rel.parts[:-1]):
                continue
            findings.append(("warn", page,
                             f"{page} is a copy the producer never writes (it appends to "
                             f"{history}); its rows stopped growing"))
    return findings


def markdown(findings: list[tuple[str, str, str]]) -> list[str]:
    """The fleet-health section for these findings."""
    lines = ["## Snapshot histories", "",
             "_Each history should gain a row per producer run. `unknown` means unmeasured, "
             "not healthy (okengine#1152)._", ""]
    if not findings:
        return lines + ["⚪ **unknown** — no snapshot producer is enabled on this deployment", ""]
    lines += ["| Status | Page | Detail |", "|---|---|---|"]
    lines += [f"| {_ICON[state]} {state} | {page} | {detail} |"
              for state, page, detail in findings]
    return lines + [""]
