"""Where the reader and cockpit put charts (okengine#1151).

The browser draws a page's `panel:` with ECharts, so the page HTML must not also carry the retired
embedded SVG; documents (PDF exports, decks) draw the same panel server-side. The SVG renderer itself
is `okengine.chart_render.render_svg`, replaced here by a recorder: what is under test is where each
surface asks for a chart and what it does with the answer."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("markdown")
pytest.importorskip("nh3")
pytest.importorskip("yaml")

from okengine import chart_render  # noqa: E402

# loads the cockpit/reader apps, writes vault files and runs node: integration, not unit
pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parent.parent
QUAD = {"kind": "two-axis", "x_label": "Spend", "y_label": "Depth",
        "nodes": [{"label": "Rival", "slug": "rival", "x": 0.2, "y": 0.8}]}
BLOCK = "<!-- panel-svg v=abc123 -->\n<svg><circle cx=\"1\" cy=\"1\" r=\"1\"/></svg>\n<!-- /panel-svg -->\n"
SVG = '<svg xmlns="http://www.w3.org/2000/svg"><text>Rival</text></svg>'
# a chart kind with no node the chart module can place: nobody draws it (okengine#1153)
UNPLACED = {"kind": "two-axis", "x_label": "Spend", "y_label": "Depth",
            "nodes": [{"label": "Rival", "slug": "rival", "x": "high", "y": "low"}]}


def _page(panel) -> str:
    head = f"panel: {json.dumps(panel)}\n" if panel is not None else ""
    return f"---\ntitle: Quadrant\ntype: dashboard\n{head}---\n# Quadrant\n\n{BLOCK}\nBody text.\n"


def _load(app_path: Path, name: str, vault: Path, monkeypatch):
    monkeypatch.setenv("VAULT_DIR", str(vault))
    sys.path.insert(0, str(app_path.parent))
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, app_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def charts_checkout(monkeypatch):
    """CI may import okengine from the installed wheel, whose checkout fallback is not this repo."""
    monkeypatch.setenv("OKENGINE_CHARTS_DIR", str(REPO / "okengine-charts"))


@pytest.fixture
def vault(tmp_path):
    pages = tmp_path / "wiki" / "dashboards"
    pages.mkdir(parents=True)
    (pages / "quadrant.md").write_text(_page(QUAD), encoding="utf-8")
    (pages / "legacy.md").write_text(_page(None), encoding="utf-8")
    (pages / "unplaced.md").write_text(_page(UNPLACED), encoding="utf-8")
    return tmp_path


@pytest.fixture
def drawn(monkeypatch):
    """chart_render.render_svg as a recorder that draws every chartable panel."""
    calls = []

    def render(panel, *, theme="print", width=900, height=540):
        calls.append({"panel": panel, "width": width, "height": height})
        return SVG

    monkeypatch.setattr(chart_render, "render_svg", render)
    return calls


@pytest.fixture
def cockpit(vault, monkeypatch):
    return _load(REPO / "okengine-cockpit" / "app.py", "cockpit_chart_app", vault, monkeypatch)


@pytest.fixture
def reader(vault, monkeypatch):
    return _load(REPO / "okengine-reader" / "app.py", "reader_chart_app", vault, monkeypatch)


# --- the UI: the panel is drawn by ECharts, the embedded block is gone -----------------------------

def test_cockpit_page_serves_the_panel_and_drops_the_embedded_block(cockpit):
    page = cockpit.api_page(path="dashboards/quadrant")
    assert page["panel"] == QUAD
    assert "panel-svg" not in page["html"] and "<circle" not in page["html"]
    assert "Body text." in page["html"]


def test_reader_page_serves_the_panel_and_drops_the_embedded_block(reader):
    page = reader.api_page(path="dashboards/quadrant")
    assert page["panel"] == QUAD
    assert "<circle" not in page["html"] and "Body text." in page["html"]


@pytest.mark.parametrize("app", ["cockpit", "reader"])
def test_a_page_whose_only_chart_is_the_old_block_keeps_it(app, request):
    module = request.getfixturevalue(app)
    page = module.api_page(path="dashboards/legacy")
    assert page["panel"] is None
    assert "<circle" in page["html"], "deleting the block before a panel exists would lose the chart"


@pytest.mark.parametrize("app", ["cockpit", "reader"])
def test_a_page_whose_panel_cannot_be_drawn_keeps_its_old_block(app, request):
    """okengine#1153: the browser draws nothing for a two-axis panel with no placed node, so the
    server must not strip the block either -- before, a kind-only check lost the page's chart."""
    module = request.getfixturevalue(app)
    page = module.api_page(path="dashboards/unplaced")
    assert "<circle" in page["html"] and "Body text." in page["html"]


def test_competitor_views_carry_their_panel_for_the_browser(cockpit, monkeypatch):
    monkeypatch.setattr(cockpit, "cockpit_config", lambda: {"competitors": [
        {"key": "q", "path": "dashboards/quadrant"}, {"key": "l", "path": "dashboards/legacy.md"}]})
    views = {v["key"]: v for v in cockpit.api_competitors()["views"]}
    assert views["q"]["panel"] == QUAD and "<circle" not in views["q"]["html"]
    assert views["l"]["panel"] is None and "<circle" in views["l"]["html"]


@pytest.mark.parametrize("app, index", [("cockpit", "index"), ("reader", "index")])
def test_index_loads_and_cache_busts_the_chart_scripts(app, index, request, tmp_path, monkeypatch):
    module = request.getfixturevalue(app)
    static = tmp_path / "static"
    static.mkdir()
    for asset in ("app.js", "style.css"):
        (static / asset).write_text(asset)
    html_src = (REPO / f"okengine-{app}" / "static" / "index.html").read_text(encoding="utf-8")
    (static / "index.html").write_text(html_src)
    monkeypatch.setattr(module, "STATIC", static)
    html = getattr(module, index)()
    assert html.index("/static/charts/echarts.min.js?v=") < html.index("/static/charts/okengine-charts.js?v=")
    assert html.index("/static/charts/okengine-charts.js?v=") < html.index("/static/app.js?v=")


# --- documents: PDFs draw the chart, other formats drop it -------------------------------------------

@pytest.mark.parametrize("app", ["cockpit", "reader"])
def test_clean_markdown_puts_the_chart_under_the_title_and_drops_the_old_block(app, request):
    module = request.getfixturevalue(app)
    clean = module._clean_markdown(_page(QUAD))
    assert clean.startswith("# Quadrant\n\n```okengine-chart\n")
    assert "panel-svg" not in clean and "<circle" not in clean
    fence = clean.split("```okengine-chart\n", 1)[1].split("\n```", 1)[0]
    assert json.loads(fence) == QUAD, "link flattening must not touch the panel JSON"
    assert "okengine-chart" not in module._clean_markdown(_page(None))


@pytest.mark.parametrize("app", ["cockpit", "reader"])
def test_an_export_drops_the_old_block_only_where_a_chart_replaces_it(app, request, vault):
    """okengine#1153 (docs/technical-reference.md 9.3): an export without a drawable page panel keeps
    the block, and a transcluded page's block -- whose chart the export does not draw -- stays too."""
    module = request.getfixturevalue(app)
    for panel in (None, UNPLACED):
        clean = module._clean_markdown(_page(panel))
        assert "<circle" in clean and "okengine-chart" not in clean, panel
    host = f"---\ntitle: Host\npanel: {json.dumps(QUAD)}\n---\n# Host\n\n{BLOCK}\n![[dashboards/legacy]]\n"
    clean = module._clean_markdown(host)
    assert clean.count("```okengine-chart\n") == 1, "the host's own chart replaces the host's block"
    assert clean.count("<circle") == 1 and "Body text." in clean, "the transcluded page keeps its chart"


@pytest.mark.parametrize("app", ["cockpit", "reader"])
def test_pdf_export_draws_the_chart_as_an_image_and_docx_drops_it(app, request, drawn, monkeypatch):
    module = request.getfixturevalue(app)
    seen = {}

    def pandoc(cmd, **kwargs):
        source = Path(cmd[1])
        seen[cmd[cmd.index("-o") + 1].rsplit(".", 1)[1]] = {
            "md": source.read_text(encoding="utf-8"),
            "files": sorted(p.name for p in source.parent.iterdir())}
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"out")

    monkeypatch.setattr(module.subprocess, "run", pandoc)
    clean = module._clean_markdown(_page(QUAD))
    # formats built at runtime, as a query parameter is: an identity check would miss them
    assert module._pandoc(clean, "".join(["p", "df"]), "T") == b"out"
    assert module._pandoc(clean, "".join(["do", "cx"]), "T") == b"out"
    assert (drawn[0]["width"], drawn[0]["height"]) == (900, 540), "a page PDF chart is page-width"
    assert "![](okengine-chart-1.svg){width=100%}" in seen["pdf"]["md"]
    assert "okengine-chart-1.svg" in seen["pdf"]["files"]
    assert "okengine-chart" not in seen["docx"]["md"]
    assert [c["panel"] for c in drawn] == [QUAD], "only the PDF draws"


@pytest.mark.parametrize("fmt, pandoc", [("md", False), ("docx", True), ("pdf", True)])
def test_only_a_markdown_download_skips_pandoc(cockpit, monkeypatch, fmt, pandoc):
    import asyncio

    calls = []
    monkeypatch.setattr(cockpit, "_pandoc", lambda md, f, title=None: calls.append(f) or b"converted")
    fmt = "".join(fmt)  # a runtime string, as the query parameter is

    class Req:
        async def json(self):
            return {"content": "# Report\n\ntext", "title": "R"}

    page = cockpit.api_download(fmt, path="dashboards/quadrant").body
    chat = asyncio.run(cockpit.api_chat_export(Req(), fmt=fmt)).body
    assert calls == ([fmt, fmt] if pandoc else [])
    assert (page == b"converted") is pandoc and (chat == b"converted") is pandoc


@pytest.mark.parametrize("fmt", ["pdf", "docx"])
def test_chat_export_converts_off_the_event_loop(cockpit, monkeypatch, fmt):
    """okengine#1153: a chat PDF runs up to MAX_CHARTS Node renders; on the loop thread it would stall
    every other request the cockpit is serving."""
    import asyncio
    import threading

    threads = []
    monkeypatch.setattr(cockpit, "_pandoc",
                        lambda md, f, title=None: threads.append(threading.get_ident()) or b"converted")

    class Req:
        async def json(self):
            return {"content": "# Report\n\ntext", "title": "R"}

    async def export():
        response = await cockpit.api_chat_export(Req(), fmt="".join(fmt))
        return threading.get_ident(), response.body

    loop_thread, body = asyncio.run(export())
    assert body == b"converted" and len(threads) == 1
    assert threads[0] != loop_thread, "the conversion ran on the event loop thread"


def test_cockpit_markdown_download_drops_the_chart_block(cockpit):
    response = cockpit.api_download("md", path="dashboards/quadrant")
    body = response.body.decode()
    assert body.startswith("# Quadrant") and "okengine-chart" not in body and "<circle" not in body


def test_reader_markdown_download_drops_the_chart_block(reader):
    response = reader.api_download(None, "md", path="dashboards/quadrant")
    assert "okengine-chart" not in response.body.decode()


def test_chat_export_markdown_drops_a_chart_block(cockpit):
    import asyncio

    class Req:
        async def json(self):
            return {"content": "# Report\n\n" + chart_render.chart_fence(QUAD) + "\ntext", "title": "R"}

    response = asyncio.run(cockpit.api_chat_export(Req(), fmt="md"))
    assert "okengine-chart" not in response.body.decode() and "text" in response.body.decode()


# --- decks ----------------------------------------------------------------------------------------

def _marp(seen):
    def run(cmd, **kwargs):
        source = Path(cmd[1])
        seen.append({"source": source, "md": source.read_text(encoding="utf-8"), "kwargs": kwargs,
                     "files": sorted(p.name for p in source.parent.iterdir())})
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"%PDF")
    return run


def test_a_deck_with_a_chart_renders_from_a_copy_with_the_chart_drawn(cockpit, vault, drawn, monkeypatch):
    deck = vault / "wiki" / "briefings" / "weekly-deck-2026-12-21.md"
    deck.parent.mkdir()
    deck.write_text("---\nmarp: true\n---\n\n## Map\n\n" + chart_render.chart_fence(QUAD)
                    + "\n![logo](assets/logo.png)\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(cockpit, "_MARP", "/usr/bin/marp")
    monkeypatch.setattr(cockpit, "_DECK_CACHE", vault / "cache")
    monkeypatch.setattr(cockpit.subprocess, "run", _marp(seen))
    out = cockpit._render_deck_pdf(deck)
    assert out and out.read_bytes() == b"%PDF"
    [call] = seen
    assert call["source"] != deck and call["source"].parent.parent == vault / "cache"
    assert "okengine-chart-1.svg" in call["files"]
    assert f"![h:480]({call['source'].parent / 'okengine-chart-1.svg'})" in call["md"]
    assert f"![logo]({deck.parent.resolve() / 'assets/logo.png'})" in call["md"]
    assert (drawn[0]["width"], drawn[0]["height"]) == (1000, 500), "a deck chart fills a 16:9 slide"
    # a failed or hung marp must fail the render, not hand back a stale or empty PDF
    assert {k: call["kwargs"][k] for k in ("check", "capture_output", "timeout")} == {
        "check": True, "capture_output": True, "timeout": 120}
    assert not call["source"].parent.exists(), "the render copy is removed afterwards"
    # the cache name carries the renderer version, so a renderer change redraws the deck
    rev = out.name.rsplit("-", 1)[1]
    assert len(rev) == len("12345678.pdf")
    assert cockpit._render_deck_pdf(deck) == out and len(seen) == 1


def test_a_change_to_any_renderer_file_redraws_a_cached_deck(cockpit, vault, drawn, monkeypatch, tmp_path):
    """okengine#1153: the deck cache was keyed on a hand-bumped revision, so a renderer change that
    forgot the bump kept serving the old drawing. It is keyed on the renderer's files now."""
    import shutil

    charts = tmp_path / "charts"
    for rel in ("render.js", "okengine-charts.js", "vendor/echarts.min.js"):
        (charts / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / "okengine-charts" / rel, charts / rel)
    monkeypatch.setenv("OKENGINE_CHARTS_DIR", str(charts))
    deck = vault / "wiki" / "briefings" / "weekly-deck-2026-12-21.md"
    deck.parent.mkdir()
    deck.write_text("---\nmarp: true\n---\n\n## Map\n\n" + chart_render.chart_fence(QUAD), encoding="utf-8")
    seen = []
    monkeypatch.setattr(cockpit, "_MARP", "/usr/bin/marp")
    monkeypatch.setattr(cockpit, "_DECK_CACHE", vault / "cache")
    monkeypatch.setattr(cockpit.subprocess, "run", _marp(seen))
    first = cockpit._render_deck_pdf(deck)
    assert cockpit._render_deck_pdf(deck) == first and len(seen) == 1, "an unchanged renderer is cached"
    with (charts / "render.js").open("a", encoding="utf-8") as script:
        script.write("\n// a renderer change\n")
    second = cockpit._render_deck_pdf(deck)
    assert second != first and len(seen) == 2, "the deck is drawn again"
    assert not first.exists(), "the stale drawing is removed"


def test_a_deck_without_charts_renders_in_place_as_before(cockpit, vault, monkeypatch):
    deck = vault / "wiki" / "briefings" / "plain.md"
    deck.parent.mkdir()
    deck.write_text("---\nmarp: true\n---\n# Deck\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(cockpit, "_MARP", "/usr/bin/marp")
    monkeypatch.setattr(cockpit, "_DECK_CACHE", vault / "cache")
    monkeypatch.setattr(cockpit.subprocess, "run", _marp(seen))
    out = cockpit._render_deck_pdf(deck)
    assert seen[0]["source"] == deck
    assert "-" not in out.name.split(".", 1)[1], "an unchanged deck keeps its cache name"


# --- the browser chart files -----------------------------------------------------------------------

@pytest.mark.parametrize("app", ["cockpit", "reader"])
def test_the_app_serves_only_the_listed_chart_files(app, request):
    from fastapi.testclient import TestClient

    module = request.getfixturevalue(app)
    vendored = (REPO / "okengine-charts" / "vendor" / "echarts.min.js").read_bytes()
    with TestClient(module.app) as client:
        got = client.get("/static/charts/echarts.min.js")
        assert got.status_code == 200 and got.content == vendored, "the /static mount shadowed the chart route"
        assert got.headers["content-type"].startswith("text/javascript")
        assert client.get("/static/charts/okengine-charts.js").status_code == 200
        for name in ("render.js", "VENDOR.json", "..%2Frender.js", "nope.js"):
            assert client.get(f"/static/charts/{name}").status_code == 404, name
    assert not any("/static/charts" in p for p in module.app.openapi().get("paths", {})), \
        "a static file route is not part of the API schema"


def test_the_cache_bust_digest_follows_the_chart_files(tmp_path, monkeypatch):
    charts = tmp_path / "okengine-charts"
    (charts / "vendor").mkdir(parents=True)
    (charts / "render.js").write_text("")
    (charts / "okengine-charts.js").write_text("v1")
    (charts / "vendor" / "echarts.min.js").write_text("lib")
    monkeypatch.setenv("OKENGINE_CHARTS_DIR", str(charts))
    first = chart_render.assets_digest()
    (charts / "okengine-charts.js").write_text("v2")
    assert chart_render.assets_digest() != first
    (charts / "okengine-charts.js").unlink()
    assert chart_render.browser_asset("okengine-charts.js") is None
    assert len(chart_render.assets_digest()) == 16, "a missing file still yields a digest"
    assert chart_render.browser_asset("render.js") is None


# --- chart fences inside rendered bodies (decks, dashboard documents) ------------------------------

def _placeholder_panels(html: str) -> list:
    import html as html_lib
    import re
    return [json.loads(html_lib.unescape(d))
            for d in re.findall(r'<div class="okc-chart" data-panel="([^"]*)"></div>', html)]


WARDLEY = {"kind": "two-axis", "x_label": "Evolution", "y_label": "Value chain",
           "nodes": [{"label": "A", "slug": "a", "x": 0.1, "y": 0.9}, {"label": "B", "slug": "b", "x": 0.8, "y": 0.2}],
           "edges": [["a", "b"]], "x_bands": [{"label": "Genesis", "from": 0, "to": 0.5}]}


@pytest.mark.parametrize("app", ["cockpit", "reader"])
def test_render_md_turns_a_chart_fence_into_a_placeholder_with_its_json_intact(app, request):
    """`[["a", "b"]]` (edges) looks like a wikilink to the link passes; the fence is stashed first."""
    module = request.getfixturevalue(app)
    body = "## Map\n\n" + chart_render.chart_fence(WARDLEY) + "\nafter [[b]]\n"
    html = module.render_md(body)
    assert _placeholder_panels(html) == [WARDLEY]
    assert "OKENGINECHART" not in html and "language-okengine-chart" not in html


@pytest.mark.parametrize("fence", ["```okengine-chart\n{not json\n```\n",
                                   "```okengine-chart\n{\"kind\": \"fields\"}\n```\n"])
def test_a_fence_that_is_not_a_drawable_panel_stays_a_code_block(cockpit, fence):
    html = cockpit.render_md(fence)
    assert "okc-chart" not in html and "<code" in html


def _live_handlers(html: str) -> list:
    from html.parser import HTMLParser

    found = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            found.extend((tag, name) for name, _ in attrs if name.lower().startswith("on"))

    Parser().feed(html)
    return found


@pytest.mark.parametrize("app", ["cockpit", "reader"])
@pytest.mark.parametrize("planted", [
    "![OKENGINECHART0MARKER<img src=x onerror=alert(2)>](y.png)",
    '<a title="OKENGINECHART0MARKER<img src=x onerror=alert(2)>">x</a>',
    "[x](OKENGINECHART0MARKER\"onmouseover=alert(1))",
])
def test_page_text_cannot_turn_a_chart_marker_into_live_html(app, planted, request):
    """v0.15.32 re-verification B1: the post-sanitize chart swap ran on any marker occurrence, so a
    marker planted in an attribute value broke out of it. No rendered page may carry a handler."""
    module = request.getfixturevalue(app)
    html = module.render_md(planted + "\n\n" + chart_render.chart_fence(QUAD))
    assert _live_handlers(html) == [], html
    assert len(_placeholder_panels(html)) == 1


# the hex a render would draw, fixed: built at runtime, it is a test value, not a credential
FIXED_HEX = "".join(f"{i:x}" for i in range(16)) * 2


@pytest.mark.parametrize("app", ["cockpit", "reader"])
@pytest.mark.parametrize("planted", [
    "![{m}<img src=x onerror=alert(2)>](y.png)",
    '<a title="{m}<img src=x onerror=alert(2)>">x</a>',
    "[x]({m}\"onmouseover=alert(1))",
    "inline {m} text",
])
def test_page_text_cannot_turn_this_renders_marker_into_live_html(app, planted, request, monkeypatch):
    """okengine#1153 N1: the same attack with the marker THIS render uses -- a known token stands in
    for one page text guessed. Outside its own paragraph it is removed, never expanded."""
    monkeypatch.setattr(chart_render.secrets, "token_hex", lambda nbytes=None: FIXED_HEX)
    marker = f"OKCHART{FIXED_HEX}N0E"
    assert chart_render.stash_fences(chart_render.chart_fence(QUAD))[0].strip() == marker, \
        "the planted text is the current marker format"
    module = request.getfixturevalue(app)
    html = module.render_md(planted.format(m=marker) + "\n\n" + chart_render.chart_fence(QUAD))
    assert _live_handlers(html) == [], html
    assert len(_placeholder_panels(html)) == 1, html


def test_a_hostile_panel_cannot_break_out_of_the_placeholder(cockpit):
    evil = {"kind": "two-axis", "nodes": [{"label": "\"><img src=x onerror=alert(1)>", "x": 0.1, "y": 0.1}]}
    html = cockpit.render_md(chart_render.chart_fence(evil))
    assert "<img" not in html, html
    assert _placeholder_panels(html) == [evil], "the label survives only as escaped attribute text"


def test_a_dashboard_document_box_draws_the_page_chart(cockpit, vault):
    html, stem = cockpit._v_doc({"dir": "dashboards", "glob": "quadrant.md"})
    assert stem == "quadrant"
    assert 'class="okc-chart"' in html and "<circle" not in html


def test_a_document_box_keeps_a_large_panel_whole(cockpit, vault):
    """okengine#1153: the 64 KB inline cap clipped the body AFTER the chart fence went on, so a panel
    over the cap was cut inside its one JSON line and left an unterminated fence. The cap applies to
    the page body; the chart goes on whole."""
    big = dict(QUAD, nodes=[{"label": f"N{i}", "slug": f"n{i}", "x": 0.5, "y": 0.5, "note": "n" * 480}
                            for i in range(150)])
    assert len(chart_render.chart_fence(big)) > cockpit._DOC_INLINE_CAP
    (vault / "wiki" / "dashboards" / "big.md").write_text(_page(big), encoding="utf-8")
    html, _ = cockpit._v_doc({"dir": "dashboards", "glob": "big.md"})
    assert _placeholder_panels(html) == [big] and "truncated" not in html
    long_body = "".join(f"line {i} of a long page\n" for i in range(4000))
    (vault / "wiki" / "dashboards" / "long.md").write_text(
        f"---\ntitle: Long\npanel: {json.dumps(QUAD)}\n---\n{BLOCK}{long_body}", encoding="utf-8")
    html, _ = cockpit._v_doc({"dir": "dashboards", "glob": "long.md"})
    assert _placeholder_panels(html) == [QUAD] and "truncated" in html and "<circle" not in html
    assert "line 0 of" in html and "line 3999 of" not in html


def test_a_stream_document_draws_its_chart(cockpit, vault, monkeypatch):
    briefings = vault / "wiki" / "briefings"
    briefings.mkdir()
    (briefings / "weekly-deck-2026-12-21.md").write_text(
        "---\ntitle: Deck\n---\n## Map\n\n" + chart_render.chart_fence(WARDLEY), encoding="utf-8")
    monkeypatch.setattr(cockpit, "_streams", lambda: {"weekly-deck": {
        "dir": "briefings", "label": "Weekly deck", "pattern": "weekly-deck-{date}.md"}})
    monkeypatch.setattr(cockpit, "_doc_path", lambda stream, date: f"weekly-deck-{date}.md")
    doc = cockpit.api_doc(stream="weekly-deck", date="2026-12-21")
    assert 'class="okc-chart"' in doc["html"]
