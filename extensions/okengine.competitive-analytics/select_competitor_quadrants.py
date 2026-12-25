#!/usr/bin/env python3
"""Wake-gate + digest for the competitor-quadrants op (okengine#146).

For each watchlist segment, marshal its competitor entities + their data so the agent can position
them on the segment's two axes and write a quadrant dashboard. The watchlist is PACK config
(WATCHLIST_PATH) — no seeds ship here; an empty/absent watchlist is a clean SKIP.

A run takes at most `quadrant_segments_per_run` segments (default 3): missing or retired quadrants
first, then the stalest. Given all six segments of a live watchlist, the run's twelve iterations
rewrote one quadrant a week and left another unrefreshed for three weeks, so competitors added to
it never reached a chart. The rest wait for the next run.

When the watchlist names a `home` company, the digest carries it once, and every segment's chart
places it as the reference point (a panel node marked `home: true`). A quadrant without the home
company shows where the competitors sit, but not where they sit relative to it.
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
    print("=== competitor-quadrants wake-gate (okengine#146) ===")
    print(f"  watchlist: {watchlist_path()}")
    print(f"  segments: {len(segments)}")
    if not segments:
        print("  -> SKIP: no watchlist segments (set WATCHLIST_PATH; the extension ships none)")
        print(json.dumps({"wakeAgent": False}))
        return 0

    due, deferred = segments_due(segments, "quadrant", segments_per_run(lane="quadrant"))
    print(f"  this run: {len(due)} segment(s) — {', '.join(due)}")
    if deferred:
        print(f"  deferred to a later run (fresher quadrants): {', '.join(deferred)}")
    print()
    print(
        "For each segment below, write/update a quadrant dashboard at "
        "dashboards/competitive/quadrant-<segment>.md (frontmatter: type: dashboard, title, "
        "updated: <TODAY>). Position each competitor on the segment's TWO axes from its entity data + "
        "recent activity, with [[wikilinks]] to every competitor. Be evidence-grounded (cite the "
        "activity); call out movers vs the prior quadrant. Write via the MCP write path.\n"
    )
    home = home_entity(wl)
    if home:
        print(
            "The home company below is the reference point. Place it on EVERY segment's quadrant, on "
            "that segment's two axes, from its own page's evidence, as a panel node with `home: true`, "
            "and say where each competitor sits relative to it. It is never a competitor.\n"
        )
        for line in home_digest(home):
            print(line)
    for seg in due:
        d = segments[seg] or {}
        comps = [c for c in (d.get("competitors") or []) if c != home]   # home is shown once, as home
        axes = d.get("axes") or {}
        label = d.get("label", seg)
        print(f"## segment `{seg}` — {label} · axes: x={axes.get('x', '?')}  y={axes.get('y', '?')} "
              f"({len(comps)} competitors)")
        for c in comps:
            s = entity_summary(c)
            if not s["found"]:
                print(f"  - `{c}` — NO entity page yet (note the gap; don't fabricate a position)")
                continue
            print(f"  - `[[entities/{s['slug']}]]` ({s.get('type')}) updated={s.get('updated')}")
            for a in s["activity"]:
                print(f"      · {a}")
        print()
    print(json.dumps({"wakeAgent": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
