Competitive quadrant synthesis. The `select_competitor_quadrants.py` digest above lists each
watchlist segment, its two axes, and the competitor entities with their data + recent activity.

For each segment, write/update `dashboards/competitive/quadrant-<segment>.md` (`type: dashboard`):

> **Write to the exact `dashboards/competitive/...` path.** `dashboards/` accepts `type: dashboard` pages via the enforced write path (that is where these dashboards live) — do NOT relocate them to `briefings/` or another namespace, even if the schema's namespace list appears to omit `dashboards/`.

- **Position from EVIDENCE.** Place every named competitor on the segment's two axes using its
  entity data + activity — not priors. If a competitor has no entity page yet, note it as a
  coverage gap; do NOT fabricate a position.
- **Emit the chart data.** Alongside the prose, the frontmatter MUST carry a render-ready panel
  (the reader/cockpit draw it — okengine#160):

  ```yaml
  panel:
    kind: two-axis
    x_label: <short x-axis name, e.g. "Mechanism overlap →">
    y_label: <short y-axis name, e.g. "Distribution ↑">
    quadrants: {top_left: <2-3 words>, top_right: <2-3 words>, bottom_left: <2-3 words>, bottom_right: <2-3 words>}
    nodes:
      - {label: <Competitor>, slug: <entity-slug>, x: 0.85, y: 0.9, note: <one line: the evidence for this spot>}
  ```

  `quadrants` names the four cells as your prose describes them (top = high y, right = high x); the
  chart labels each cell with it. A node's `note` is the single strongest fact behind its position,
  shown when the reader hovers the dot; keep it under 200 characters and no links.

  One node per competitor you placed in the prose — same evidence, projected to numbers: x and y
  in [0,1], consistent with the quadrant + qualitative rating you wrote (Quadrant I upper-right ⇒
  both ≥ 0.5; "Very High" ≈ 0.9, "High" ≈ 0.7, "Moderate" ≈ 0.5, "Low" ≈ 0.3). Spread nodes
  within a cell — no two competitors on the same point. The prose stays the source of truth; the
  panel is its projection. Do NOT include coverage-gap competitors (no position = no node).
- **Plot the home company.** When the digest names a home company, place it on EVERY segment's
  quadrant from its own page's evidence, as one more node marked `home: true`
  (`- {label: <Home>, slug: <entity-slug>, x: <0-1>, y: <0-1>, home: true}`), and describe where each
  competitor sits relative to it. Mark no competitor `home`. A home company with no page is a
  coverage gap like any other: no node.
- Describe the four quadrant cells and who sits where, and call out **movers** vs the prior refresh.
- `[[wikilink]]` every competitor and cite the activity that justifies its placement.

Practitioner-grade and terse; assume the reader knows the segment. Write via the MCP write path.
LOCAL-ONLY: no web tools. End with a one-line summary of the quadrants written.
# Model-write boundary

Process only selector-named items. Ground claims in pages you read, use only okengine-write mutations allowed by the lane contract, and never edit logs directly. Finish with a receipt for every selected item: `path: written | deferred | rejected — reason`.
