#!/usr/bin/env python3
"""Wake-gate + digest for the sector-battle-cards op (okengine#146).

For the segments due this run, marshal their competitors so the agent can write head-to-head
battle cards (positioning / strengths / weaknesses / differentiators). Watchlist is PACK config.

A run takes at most `battle_card_segments_per_run` segments (default 3): missing or retired cards
first, then the stalest. One run's iteration budget is fixed, and a six-segment watchlist spent
all twelve iterations gathering evidence and wrote nothing. The rest wait for the next run.

When the watchlist names a `home` company, the digest carries it, and each card's differentiator is
written against it. No card is written for the home company itself.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from comp_lib import (  # noqa: E402
    entity_summary, home_digest, home_entity, read_watchlist, segments_due, segments_per_run,
    watchlist_path,
)


def main() -> int:
    wl = read_watchlist()
    segments = wl.get("segments") or {}
    print("=== sector-battle-cards wake-gate (okengine#146) ===")
    print(f"  watchlist: {watchlist_path()}  segments: {len(segments)}")
    if not segments:
        print("  -> SKIP: no watchlist segments (set WATCHLIST_PATH; the extension ships none)")
        print(json.dumps({"wakeAgent": False}))
        return 0

    due, deferred = segments_due(segments, "battle-cards", segments_per_run())
    print(f"  this run: {len(due)} segment(s) — {', '.join(due)}")
    if deferred:
        print(f"  deferred to a later run (fresher cards): {', '.join(deferred)}")
    print()
    print(
        "For each segment below, write/update a battle-card dashboard at "
        "dashboards/competitive/battle-cards-<segment>.md (frontmatter: type: dashboard, title, "
        "updated: <TODAY>). One card per competitor: positioning, key strengths, weaknesses/gaps, "
        "and the differentiator vs the segment — grounded in the entity data + recent activity, with "
        "[[wikilinks]]. Skip a competitor with no evidence rather than inventing one. Write via the "
        "MCP write path.\n"
    )
    home = home_entity(wl)
    if home:
        print(
            "The home company below is the reference point: write each competitor's differentiator "
            "against it, and how the home company wins or loses against that competitor. Write no "
            "card for the home company itself.\n"
        )
        for line in home_digest(home, max_activity=4):
            print(line)
    for seg in due:
        d = segments[seg] or {}
        comps = [c for c in (d.get("competitors") or []) if c != home]   # home is shown once, as home
        print(f"## segment `{seg}` — {d.get('label', seg)} ({len(comps)} competitors)")
        for c in comps:
            s = entity_summary(c, max_activity=4)
            if not s["found"]:
                print(f"  - `{c}` — no entity page yet")
                continue
            print(f"  - `[[entities/{s['slug']}]]` ({s.get('type')})")
            for a in s["activity"]:
                print(f"      · {a}")
        print()
    print(json.dumps({"wakeAgent": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
