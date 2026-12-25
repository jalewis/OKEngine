#!/usr/bin/env python3
"""brief_coverage.py — did each brief cover its period's biggest stories? (okengine#1158)

A brief can leave out the period's dominant story, and nothing noticed. On one live vault, two
consecutive weekly briefs never mentioned a framework that a national CERT and the FBI had just
warned about, while 105 sources covered it. Producing a brief is not the same as covering the news.

For each daily or weekly brief from the last ``BRIEF_COVERAGE_LOOKBACK_DAYS``, this lane:

* takes the period's top stories from ``emerging_topics.top_stories`` as of the brief's date
  (window end, else ``published``, else the date in its filename). That is the most-carried
  surging or sustained terms, whether or not they have a hub page: top 5 for a weekly brief, top 3
  for a daily one;
* marks each story covered when the brief names it, links its hub page, or names the hub.

It writes ``wiki/dashboards/brief-coverage.md`` and ``wiki/dashboards/.brief-coverage.json``.
Fleet-health reads the JSON, so a brief that missed its period's top story shows on the fleet
dashboard without anyone opening the brief. Results are kept per brief and recomputed only when
the brief changes. Each run checks at most ``BRIEF_COVERAGE_MAX_PER_RUN`` briefs, newest first.
The period's top stories are scored once per distinct brief date, and the sidecar is saved after
every brief. Dates holding a pending weekly brief go first, then the rest newest first: a large
vault may score only one date per run, and a newer daily brief always exists by the time a weekly
is due. A host timeout kills the process, so the run keeps its own clock: it scores no further date
when the time so far plus the last date's scoring time would pass ``BRIEF_COVERAGE_TIME_BUDGET``,
and the next run resumes from the saved history. Scoring one date takes 3-5 minutes on a
20k-source window, so a run stays under a 600 s ``HERMES_CRON_SCRIPT_TIMEOUT``.

Pure ``no_agent`` script: emits ``wakeAgent=false`` always.

Env: WIKI_PATH (/opt/vault) · BRIEF_COVERAGE_LOOKBACK_DAYS (14) · BRIEF_COVERAGE_MAX_PER_RUN (6)
     BRIEF_COVERAGE_TIME_BUDGET (300)
     BRIEF_COVERAGE_TOP_WEEKLY (5) · BRIEF_COVERAGE_TOP_DAILY (3), plus the EMERGING_* tunables.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))  # staged sibling libs
import emerging_topics as topics  # noqa: E402
import generated_page  # noqa: E402 — keeps a regenerated page's id (okengine#933)

WIKI = topics.WIKI
DASHBOARD = WIKI / "dashboards" / "brief-coverage.md"
SIDECAR = WIKI / "dashboards" / ".brief-coverage.json"
LOOKBACK_DAYS = int(os.environ.get("BRIEF_COVERAGE_LOOKBACK_DAYS", "14"))
MAX_PER_RUN = int(os.environ.get("BRIEF_COVERAGE_MAX_PER_RUN", "6"))
TIME_BUDGET = float(os.environ.get("BRIEF_COVERAGE_TIME_BUDGET", "300"))
TOP = {"weekly": int(os.environ.get("BRIEF_COVERAGE_TOP_WEEKLY", "5")),
       "daily": int(os.environ.get("BRIEF_COVERAGE_TOP_DAILY", "3"))}
KEEP_HISTORY = 60
_STEM_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def brief_kind(stem: str, meta: dict) -> str | None:
    """``weekly`` or ``daily`` for a news brief, ``None`` for anything else (forecast reviews,
    batch reports). An explicit window wins over the filename."""
    start, end = topics._as_date(meta.get("window_start")), topics._as_date(meta.get("window_end"))
    if start and end:
        return "weekly" if (end - start).days >= 4 else "daily"
    name = f"{stem} {meta.get('title') or ''}".lower()
    if "weekly" in name:
        return "weekly"
    if "daily" in name:
        return "daily"
    return None


def brief_date(stem: str, meta: dict) -> date | None:
    for value in (meta.get("window_end"), meta.get("published")):
        day = topics._as_date(value) if value else None
        if day:
            return day
    match = _STEM_DATE.search(stem)
    return topics._as_date(match.group(1)) if match else None


def find_briefs(today: date) -> list[dict]:
    """News briefs dated within the lookback, newest first."""
    oldest = today - timedelta(days=LOOKBACK_DAYS)
    out = []
    for base in topics._bases("briefings"):
        if not base.is_dir():
            continue
        for path in topics._page_files(base):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta = topics.parse_frontmatter(text)
            kind = brief_kind(path.stem, meta)
            day = brief_date(path.stem, meta)
            if kind is None or day is None or not oldest <= day <= today:
                continue
            out.append({"rel": path.relative_to(WIKI).with_suffix("").as_posix(), "kind": kind,
                        "date": day, "text": text,
                        "sha": hashlib.sha256(text.encode("utf-8")).hexdigest()})
    return sorted(out, key=lambda brief: (brief["date"], brief["rel"]), reverse=True)


def covers(brief_text: str, story: dict) -> bool:
    """The brief names the story, links its hub page, or names the hub."""
    words = " " + " ".join(topics.tokens(brief_text)) + " "
    if f" {story['term']} " in words:
        return True
    hub = story.get("hub_path")
    if not hub:
        return False
    if f"[[{hub}" in brief_text:
        return True
    hub_name = " ".join(topics.tokens(hub.rsplit("/", 1)[-1].replace("-", " ")))
    return bool(hub_name) and f" {hub_name} " in words


def check(brief: dict, stories: list[dict]) -> dict:
    """The brief's verdict against its date's top stories, most-carried first."""
    stories = stories[:TOP[brief["kind"]]]
    return {
        "date": brief["date"].isoformat(),
        "kind": brief["kind"],
        "sha": brief["sha"],
        "stories": [{"term": story["term"], "hub_path": story.get("hub_path"),
                     "publishers_recent": story["publishers_recent"],
                     "covered": covers(brief["text"], story)} for story in stories],
    }


def load_history(path: Path = SIDECAR) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("api") != 1 or not isinstance(payload.get("briefs"), dict):
        return {}
    return {rel: row for rel, row in payload["briefs"].items() if isinstance(row, dict)}


def summarize(history: dict, today: date) -> dict:
    """Latest weekly brief's gaps and the daily briefs' hit rate over the lookback."""
    rows = sorted(history.items(), key=lambda item: (item[1].get("date", ""), item[0]), reverse=True)
    weekly = next(((rel, row) for rel, row in rows if row.get("kind") == "weekly"), None)
    oldest = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    daily_stories = [story for _rel, row in rows if row.get("kind") == "daily"
                     and row.get("date", "") >= oldest for story in row.get("stories") or []]
    covered = sum(bool(story.get("covered")) for story in daily_stories)
    return {
        "latest_weekly": weekly[0] if weekly else None,
        "latest_weekly_gaps": [story["term"] for story in (weekly[1].get("stories") or [])
                               if not story.get("covered")] if weekly else [],
        "daily_stories": len(daily_stories),
        "daily_covered": covered,
    }


def render(history: dict, summary: dict, today: date) -> str:
    lines = ["---", "type: dashboard", "title: Brief coverage", f"updated: {today.isoformat()}",
             "generated_by: brief_coverage.py", "---", "", "# Brief coverage", "",
             "Did each brief cover its period's biggest stories? Stories are the most-carried "
             "surging or sustained terms as of the brief's date (see [[dashboards/emerging-topics]]); "
             "a story counts as covered when the brief names it or its hub page.", ""]
    if summary["latest_weekly"]:
        gaps = summary["latest_weekly_gaps"]
        lines.append(f"- **Latest weekly** [[{summary['latest_weekly']}]]: "
                     + (f"missed {', '.join(gaps)}" if gaps else "covered every top story"))
    if summary["daily_stories"]:
        lines.append(f"- **Daily briefs, last {LOOKBACK_DAYS} days**: {summary['daily_covered']} of "
                     f"{summary['daily_stories']} top stories covered")
    if not history:
        lines += ["No daily or weekly brief in the lookback.", ""]
        return "\n".join(lines)
    lines += ["", "| brief | kind | top stories (✓ covered, ✗ missed) |", "|---|---|---|"]
    for rel, row in sorted(history.items(), key=lambda item: (item[1].get("date", ""), item[0]),
                           reverse=True):
        cells = ", ".join(f"{'✓' if story.get('covered') else '✗'} {story.get('term')}"
                          for story in row.get("stories") or []) or "no flagged stories"
        lines.append(f"| [[{rel}]] | {row.get('kind')} | {cells} |")
    lines.append("")
    return "\n".join(lines)


def write_sidecar(history: dict, summary: dict, path: Path = SIDECAR) -> None:
    payload = {"api": 1, "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "summary": summary, "briefs": history}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _kept(history: dict, today: date) -> dict:
    """Every record inside the lookback, then the newest older ones up to ``KEEP_HISTORY`` in all.

    okengine#1171: trimming to the newest ``KEEP_HISTORY`` alone dropped scored briefs that were
    still inside the lookback whenever it held more than that many, and each run rescored them."""
    oldest = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    keep = sorted(history, key=lambda rel: (history[rel].get("date", ""), rel), reverse=True)
    window = [rel for rel in keep if str(history[rel].get("date", "")) >= oldest]
    older = [rel for rel in keep if str(history[rel].get("date", "")) < oldest]
    return {rel: history[rel] for rel in window + older[:max(0, KEEP_HISTORY - len(window))]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check briefs against their period's top stories.")
    parser.add_argument("--today", help="evaluate as of this ISO date (default: today)")
    args = parser.parse_args(argv)
    today = topics._as_date(args.today) if args.today else date.today()
    today = today or date.today()

    history = load_history()
    briefs = find_briefs(today)
    pending = [brief for brief in briefs if history.get(brief["rel"], {}).get("sha") != brief["sha"]]
    weekly_dates = {brief["date"] for brief in pending if brief["kind"] == "weekly"}
    pending.sort(key=lambda brief: brief["date"] not in weekly_dates)   # stable: newest first within
    pending = pending[:MAX_PER_RUN]
    checked = 0
    if pending:
        start = time.monotonic()
        newest = max(brief["date"] for brief in pending)
        span = (newest - min(brief["date"] for brief in pending)).days
        sources = topics.collect_sources(newest, extra_days=span)
        collected = time.monotonic()
        stories_by_date: dict[date, list[dict]] = {}
        cost = 0.0                          # the last date's scoring time
        scoring: list[str] = []             # each date's scoring time, for the run summary
        for brief in pending:
            if brief["date"] not in stories_by_date:
                began = time.monotonic()
                if checked and began - start + cost > TIME_BUDGET:
                    break                   # the next run resumes from the saved history
                stories_by_date[brief["date"]] = topics.top_stories(brief["date"], max(TOP.values()),
                                                                    sources)
                cost = time.monotonic() - began
                scoring.append(f"{brief['date'].isoformat()} {cost:.0f}s")
            history[brief["rel"]] = check(brief, stories_by_date[brief["date"]])
            checked += 1
            history = _kept(history, today)
            write_sidecar(history, summarize(history, today))   # progress survives a kill
    history = _kept(history, today)
    summary = summarize(history, today)

    DASHBOARD.parent.mkdir(parents=True, exist_ok=True)
    generated_page.write(DASHBOARD, render(history, summary, today))
    write_sidecar(history, summary)
    print(f"brief-coverage: checked {checked} brief(s), {len(history)} on record; "
          f"latest weekly gaps: {summary['latest_weekly_gaps'] or 'none'}; daily "
          f"{summary['daily_covered']}/{summary['daily_stories']} top stories covered")
    if pending:
        print(f"  timing: collect {collected - start:.0f}s; scoring {', '.join(scoring) or 'none'}; "
              f"budget {TIME_BUDGET:.0f}s")
    print(json.dumps({"wakeAgent": False}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
