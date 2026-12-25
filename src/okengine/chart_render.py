"""Charts for documents: server-side ECharts SVG for PDF exports and decks (okengine#1151).

A page's chart lives in its frontmatter `panel:`. The browser draws it with okengine-charts.js; a
document cannot run script, so here the same module runs under Node (okengine-charts/render.js) and
the SVG is written to a file the document references as an image. Images, not inline markup: an
<img>-loaded SVG cannot run script or reach the page, in WeasyPrint or in Chromium.

The hand-off is a fenced block in the document's markdown:

    ```okengine-chart
    {"kind": "two-axis", ...}
    ```

`chart_fence(panel)` writes one, `materialize(md, workdir, flavor)` turns each into an image for a PDF,
and `drop_charts(md)` removes them for formats that carry no chart (markdown, DOCX). A deck freezes
the panel it shows into its own fence, so an old deck keeps the positions it was written with.

Every failure -- no Node, no renderer, a timeout, a panel that cannot be drawn -- drops that chart and
logs why. A document always renders; it never carries a stale chart or a raw JSON block instead.
"""
from __future__ import annotations

import hashlib
import html as html_lib
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from subprocess import TimeoutExpired
from typing import NamedTuple

log = logging.getLogger(__name__)

FENCE_LANG = "okengine-chart"
CHART_KINDS = frozenset({"two-axis", "series", "bar"})
MAX_PANEL_BYTES = 200_000
RENDER_TIMEOUT_S = 30
#: A document is drawn with at most this many charts: each is a Node process, and chat exports carry
#: browser-posted markdown.
MAX_CHARTS = 12
#: Where the reader and cockpit images COPY okengine-charts/ (their Dockerfiles).
IMAGE_CHARTS_DIR = "/app/okengine-charts"

# The hand-built SVG the retired viz lane embedded in page bodies (okengine#1151 retires it).
PANEL_SVG_BLOCK = re.compile(r"<!--\s*panel-svg\b[^>]*-->.*?<!--\s*/panel-svg\s*-->[ \t]*\n?", re.S)
_FENCE = re.compile(r"^```" + re.escape(FENCE_LANG) + r"[ \t]*\n(.*?)\n```[ \t]*$\n?", re.M | re.S)

#: Document flavor -> (render width, render height, image markdown for the chart file). Pandoc runs
#: in the work dir, so a bare name resolves; a Marp deck is rendered from a copy, so it gets an
#: absolute path (Chromium loads it under --allow-local-files).
FLAVORS = {
    "pandoc": (900, 540, lambda path: f"![]({path.name}){{width=100%}}"),
    "marp": (1000, 500, lambda path: f"![h:480]({path})"),
}
# a relative image target in a deck: not a URL, not absolute, not a data: URI
_RELATIVE_IMAGE = re.compile(r"(!\[[^\]\n]*\]\()(?![a-zA-Z][a-zA-Z0-9+.-]*:|/|#)([^)\s]+)")


def is_chart_kind(panel: object) -> bool:
    """A panel of a kind the chart module draws, whether or not its data can be drawn: a chart fence
    carrying one is ours to take out of a body (the browser hides one it cannot draw)."""
    return isinstance(panel, dict) and isinstance(panel.get("kind"), str) and panel["kind"] in CHART_KINDS


# --- the drawability rule: a mirror of okengine-charts.js `chartable` (okengine#1153) ---------------
# The browser draws a panel only when its data places something; the server decides from the same
# rule whether a chart replaces the page's retired block. Both are pinned against one fixture list,
# okengine-charts/test/drawable-fixtures.json (charts.test.js and tests/test_chart_render.py).
_MAX_NODES, _MAX_POINTS, _MAX_SERIES = 200, 500, 12
# JavaScript's String.prototype.trim / \s whitespace
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" \
            "\u2028\u2029\u202f\u205f\u3000\ufeff"
# what JavaScript's Number() accepts once trimmed (Infinity parses but is not finite, so it is left out)
_JS_DECIMAL = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_JS_RADIX = re.compile(r"0(?:[xX][0-9a-fA-F]+|[oO][0-7]+|[bB][01]+)")


def _js_number(v: object, strip: str = "") -> float | None:
    """JavaScript's `Number(v)` for a finite result, else None; `strip` characters are removed from a
    string first. A bool is not a number there (Python's bool is an int)."""
    if isinstance(v, str):
        s = v.strip(_JS_SPACE)
        if not s:
            return None
        s = re.sub(f"[{re.escape(strip)}]", "", s).strip(_JS_SPACE) if strip else s
        if _JS_RADIX.fullmatch(s):
            v = int(s, 0)
        elif not s or _JS_DECIMAL.fullmatch(s):
            v = float(s or "0")  # "%" alone is "" here, which Number() reads as 0
        else:
            return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        n = float(v)
    except OverflowError:
        return None
    return n if math.isfinite(n) else None


def _js_text(v: object) -> str:
    """okengine-charts.js `text()` as far as drawability goes (only whether it is empty matters):
    "" for a null or a container, else the value as trimmed text."""
    return "" if v is None or isinstance(v, (dict, list, tuple)) else str(v).strip(_JS_SPACE)


def _js_list(v: object, limit: int) -> list:
    return v[:limit] if isinstance(v, list) else []


def _places_a_node(panel: dict) -> bool:
    for node in _js_list(panel.get("nodes"), _MAX_NODES):
        if not isinstance(node, dict):
            continue
        if _js_number(node.get("x")) is None or _js_number(node.get("y")) is None:
            continue
        if _js_text(node.get("label")) or _js_text(node.get("slug")):
            return True
    return False


def _has_a_value(panel: dict) -> bool:
    points = len(_js_list(panel.get("x"), _MAX_POINTS))
    for series in _js_list(panel.get("series"), _MAX_SERIES):
        if isinstance(series, dict) and any(_js_number(v, "%,") is not None
                                            for v in _js_list(series.get("values"), points)):
            return True
    return False


def is_chartable(panel: object) -> bool:
    """A panel the chart module will draw: a two-axis panel with at least one node it can place, or
    a series/bar panel with at least one value. Only then does a chart replace the retired block."""
    if not is_chart_kind(panel):
        return False
    return _DRAWABLE[panel["kind"]](panel)


# each chart kind's drawability test (a lookup: the kinds are names, not an ordering)
_DRAWABLE = {"two-axis": _places_a_node, "series": _has_a_value, "bar": _has_a_value}


def chart_fence(panel: object) -> str:
    """The fenced block that carries `panel` into a document, or "" for a panel that is not a chart.
    Backticks inside strings are escaped as JSON unicode, so agent text cannot close the fence."""
    if not is_chartable(panel):
        return ""
    body = json.dumps(panel, ensure_ascii=False, sort_keys=True, default=str).replace("`", "\\u0060")
    return f"```{FENCE_LANG}\n{body}\n```\n"


def strip_panel_svg(body: str) -> str:
    """Remove the retired embedded panel-svg blocks: a document draws the panel from frontmatter."""
    return PANEL_SVG_BLOCK.sub("", body)


def body_for_display(frontmatter: object, body: str) -> str:
    """The body a UI renders: when the page's `panel:` is a chart the UI draws, the retired embedded
    SVG copy is removed (no double chart). A page with no drawable panel keeps its block -- it may be
    the only chart that page has."""
    panel = frontmatter.get("panel") if isinstance(frontmatter, dict) else None
    return strip_panel_svg(body) if is_chartable(panel) else body


def display_panel(frontmatter: object) -> dict | None:
    """The page's chart panel for a UI to draw, or None."""
    panel = frontmatter.get("panel") if isinstance(frontmatter, dict) else None
    return panel if is_chartable(panel) else None


def body_with_chart(frontmatter: object, body: str) -> str:
    """For views that show a page's body without its panel (dashboard document boxes, stream
    documents): the retired block swapped for a chart fence, which render_md draws."""
    fence = chart_fence(display_panel(frontmatter))
    return f"{fence}\n{strip_panel_svg(body)}" if fence else body


class FenceStash(NamedTuple):
    """The drawable panels taken out of a body, and this render's marker for them."""
    token: str
    panels: list


def stash_fences(body: str) -> tuple[str, FenceStash]:
    """For render_md: each drawable chart fence swapped for a marker BEFORE wikilink and markdown
    passes, which would mangle its JSON. A fence that is not a drawable panel stays a code block.

    The marker is random for every render, so page text cannot contain it: a predictable marker
    could be planted inside an attribute value, where the post-sanitize swap would break out of it
    (v0.15.32 re-verification B1). Each marker stands in its own paragraph."""
    stash = FenceStash(f"OKCHART{secrets.token_hex(16)}", [])

    def keep(match: re.Match) -> str:
        try:
            panel = json.loads(match.group(1))
        except ValueError:
            return match.group(0)
        if not is_chart_kind(panel):
            return match.group(0)
        stash.panels.append(panel)
        return f"\n\n{stash.token}N{len(stash.panels) - 1}E\n\n"

    return _FENCE.sub(keep, body), stash


def restore_fences(html: str, stash: FenceStash) -> str:
    """AFTER sanitizing: each marker that stands alone as a paragraph becomes a chart placeholder
    the UI draws; a marker anywhere else is removed, never expanded. The markup is fixed and the
    panel travels only as an escaped attribute value, so nothing here bypasses the sanitizer."""
    if not stash.panels:
        return html

    def place(match: re.Match) -> str:
        panel = stash.panels[int(match.group(1))]
        data = html_lib.escape(json.dumps(panel, ensure_ascii=False, default=str), quote=True)
        return f'<div class="ext-panel"><div class="okc-chart" data-panel="{data}"></div></div>'

    html = re.sub(rf"<p>{stash.token}N(\d+)E</p>", place, html)
    return re.sub(rf"{stash.token}N\d+E", "", html)


def insert_chart(md: str, frontmatter: object) -> str:
    """The page's chart placed under its leading `# title` (or first, without one). Call it LAST,
    after link flattening: panel JSON such as `[["a", "b"]]` looks like a wikilink to those passes."""
    fence = chart_fence(frontmatter.get("panel") if isinstance(frontmatter, dict) else None)
    if not fence:
        return md
    title = re.match(r"[ \t\n]*# [^\n]*\n", md)
    if title:
        return md[:title.end()] + "\n" + fence + md[title.end():]
    return fence + "\n" + md


def drop_charts(md: str) -> str:
    """For formats that carry no chart: remove every chart fence."""
    return _FENCE.sub("", md)


def charts_dir() -> Path | None:
    """The okengine-charts directory holding render.js: $OKENGINE_CHARTS_DIR, the image's /app copy,
    or the source checkout's."""
    candidates = [os.environ.get("OKENGINE_CHARTS_DIR", ""), IMAGE_CHARTS_DIR,
                  str(Path(__file__).resolve().parents[2] / "okengine-charts")]
    for candidate in candidates:
        if candidate and (Path(candidate) / "render.js").is_file():
            return Path(candidate)
    return None


#: The browser's chart files, served at /static/charts/<name> from the okengine-charts directory.
#: Served by route rather than copied into each app's static/ tree, which the image drift check
#: hashes against the source (config/image-provenance.yaml).
BROWSER_ASSETS = {"echarts.min.js": "vendor/echarts.min.js",
                  "okengine-charts.js": "okengine-charts.js"}
ASSET_URLS = tuple(f"charts/{name}" for name in BROWSER_ASSETS)


def browser_asset(name: str) -> Path | None:
    """The file behind /static/charts/<name>, or None for a name not on the list."""
    where, rel = charts_dir(), BROWSER_ASSETS.get(name)
    if where is None or rel is None or not (where / rel).is_file():
        return None
    return where / rel


def assets_digest() -> str:
    """Changes whenever a browser chart file does: folded into each app's index cache-bust."""
    h = hashlib.sha256()
    for name in BROWSER_ASSETS:
        path = browser_asset(name)
        h.update(path.read_bytes() if path else name.encode())
    return h.hexdigest()[:16]


def renderer_digest() -> str:
    """Changes whenever any file that draws a document chart does (the browser files and render.js):
    a cached document drawn by another renderer is stale (okengine#1153)."""
    where = charts_dir()
    script = where / "render.js" if where else None
    h = hashlib.sha256(assets_digest().encode())
    h.update(script.read_bytes() if script else b"render.js")
    return h.hexdigest()[:16]


def mount_assets(app) -> None:
    """Serve the browser chart files. Register before the app's own /static mount, which would
    otherwise answer /static/charts/... with a 404."""
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    @app.get("/static/charts/{name}", include_in_schema=False)
    def chart_asset(name: str):
        path = browser_asset(name)
        if path is None:
            raise HTTPException(404, "no such chart asset")
        return FileResponse(path, media_type="text/javascript",
                            headers={"Cache-Control": "public, max-age=86400"})


def render_svg(panel: object, *, theme: str = "print", width: int = 900, height: int = 540) -> str | None:
    """The panel drawn as SVG by the shared chart module under Node, or None (reason logged)."""
    if not is_chartable(panel):
        log.warning("chart not drawn: the panel has nothing the chart module can draw")
        return None
    node, where = shutil.which("node"), charts_dir()
    if not node or where is None:
        log.warning("chart not drawn: %s", "node is not installed" if not node else "okengine-charts not found")
        return None
    request = json.dumps({"panel": panel, "theme": theme, "width": width, "height": height}, default=str)
    if len(request.encode("utf-8")) > MAX_PANEL_BYTES:
        log.warning("chart not drawn: panel is over %d bytes", MAX_PANEL_BYTES)
        return None
    try:
        done = subprocess.run([node, str(where / "render.js")], input=request.encode("utf-8"),
                              capture_output=True, timeout=RENDER_TIMEOUT_S, check=False)
    except (OSError, TimeoutExpired) as exc:
        log.warning("chart not drawn: %s", exc)
        return None
    svg = done.stdout.decode("utf-8", "replace")
    if done.returncode != 0 or not svg.startswith("<svg"):
        log.warning("chart not drawn: render.js exit %s: %s", done.returncode,
                    done.stderr.decode("utf-8", "replace").strip()[:200])
        return None
    return svg


def materialize(md: str, workdir: Path, flavor: str = "pandoc") -> str:
    """Each chart fence in `md` drawn to an SVG file in `workdir` and replaced by an image reference
    in the document `flavor`'s syntax; a fence that cannot be drawn is removed."""
    width, height, image = FLAVORS[flavor]
    count = 0

    def draw(match: re.Match) -> str:
        nonlocal count
        if count >= MAX_CHARTS:
            log.warning("chart not drawn: the document already has %d charts", MAX_CHARTS)
            return ""
        try:
            panel = json.loads(match.group(1))
        except ValueError:
            log.warning("chart not drawn: the chart block is not JSON")
            return ""
        svg = render_svg(panel, width=width, height=height)
        if svg is None:
            return ""
        count += 1
        path = Path(workdir) / f"okengine-chart-{count}.svg"
        path.write_text(svg, encoding="utf-8")
        return image(path) + "\n"

    return _FENCE.sub(draw, md)


def has_charts(md: str) -> bool:
    return _FENCE.search(md) is not None


def deck_for_render(md: str, deck_dir: Path, workdir: Path) -> str:
    """A Marp deck rendered from a copy in `workdir` (the vault is read-only to the cockpit): its
    charts drawn into `workdir`, and its own relative images pointed back at the deck's directory."""
    base = Path(deck_dir).resolve()
    # charts first: their JSON is not markdown, and the paths they get are already absolute
    md = materialize(md, workdir, "marp")
    return _RELATIVE_IMAGE.sub(lambda m: f"{m.group(1)}{base / m.group(2)}", md)
