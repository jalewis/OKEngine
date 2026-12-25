"""okengine.chart_render: charts for documents (okengine#1151).

Node is the external boundary: `subprocess.run` is replaced by an autospec'd stand-in that answers
the way render.js does (SVG on stdout and exit 0, exit 2 for an undrawable panel). The real Node
render is proven by the charts-js CI lane (okengine-charts/test/) and the smoke stack."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from okengine import chart_render as CR

# writes chart files and spawns (a stand-in for) node: integration, not unit
pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parent.parent
QUAD = {"kind": "two-axis", "x_label": "Spend", "y_label": "Depth",
        "nodes": [{"label": "Rival", "slug": "rival", "x": 0.2, "y": 0.8},
                  {"label": "Home", "slug": "home", "x": 0.9, "y": 0.5, "home": True}],
        "edges": [["rival", "home"]]}
SVG = '<svg width="900" height="540" xmlns="http://www.w3.org/2000/svg"><text>Rival</text></svg>'


def _done(code=0, out=SVG, err=""):
    return subprocess.CompletedProcess(["node"], code, out.encode(), err.encode())


@pytest.fixture
def node(tmp_path, monkeypatch):
    """A Node install and a renderer directory, with `subprocess.run` as the recorded boundary."""
    charts = tmp_path / "okengine-charts"
    charts.mkdir()
    (charts / "render.js").write_text("// stand-in")
    monkeypatch.setenv("OKENGINE_CHARTS_DIR", str(charts))
    monkeypatch.setattr(CR.shutil, "which", lambda name: "/usr/bin/node" if name == "node" else None)
    run = mock.create_autospec(subprocess.run, return_value=_done())
    monkeypatch.setattr(CR.subprocess, "run", run)
    return run


# --- fences ----------------------------------------------------------------------------------------

def test_a_chart_fence_carries_the_panel_and_agent_text_cannot_close_it():
    panel = dict(QUAD, x_label="```\n# injected")
    fence = CR.chart_fence(panel)
    assert fence.startswith("```okengine-chart\n") and fence.endswith("\n```\n")
    inner = fence[len("```okengine-chart\n"):-len("\n```\n")]
    assert "`" not in inner, "a backtick in a label would end the fence early"
    assert json.loads(inner) == panel


def test_a_marker_is_random_per_render_and_expands_only_as_its_own_paragraph():
    """v0.15.32 re-verification B1: a marker inside an attribute value must never be expanded,
    or the inserted quote closes the attribute and the rest of it becomes live HTML."""
    fence = CR.chart_fence(QUAD)
    (body_a, a), (_, b) = CR.stash_fences(fence), CR.stash_fences(fence)
    import re
    assert a.token != b.token, "page text must not be able to guess it"
    assert re.fullmatch(r"OKCHART[0-9a-f]{32}", a.token), "128 random bits, letters and digits only"
    assert body_a == f"\n\n{a.token}N0E\n\n"
    planted = f'<p><img alt="{a.token}N0E" src="y.png"></p><p>{a.token}N0E</p><p>x {a.token}N0E</p>'
    html = CR.restore_fences(planted, a)
    assert html.count('class="okc-chart"') == 1 and html.startswith('<p><img alt="" src="y.png"></p>')
    assert a.token not in html and html.endswith("<p>x </p>")
    assert CR.restore_fences("<p>same</p>", CR.stash_fences("no fence")[1]) == "<p>same</p>"


def test_a_fence_is_deterministic_and_keeps_text_readable():
    """Sorted keys: the same panel always gives the same deck text (and cache key). Non-ASCII labels
    stay literal so the deck source stays readable."""
    fence = CR.chart_fence({"x": ["Zürich"], "kind": "bar", "series": [{"values": [1]}]})
    assert fence == '```okengine-chart\n{"kind": "bar", "series": [{"values": [1]}], "x": ["Zürich"]}\n```\n'


def test_a_pretty_printed_fence_is_still_a_chart():
    """A hand-written or reformatted deck may spread the JSON over several lines."""
    md = 'a\n\n```okengine-chart\n{\n  "kind": "bar",\n  "x": [1]\n}\n```\n\nb\n'
    assert CR.drop_charts(md) == "a\n\n\nb\n"
    body, stash = CR.stash_fences(md)
    assert stash.panels == [{"kind": "bar", "x": [1]}]


def test_every_fence_in_a_body_gets_its_own_placeholder():
    second = {"kind": "series", "x": ["a"], "series": [{"name": "s", "values": [1]}]}
    third = {"kind": "bar", "x": ["b"], "series": [{"name": "t", "values": [2]}]}
    body, stash = CR.stash_fences(CR.chart_fence(QUAD) + "\ntext\n\n" + CR.chart_fence(second)
                                  + "\nmore\n\n" + CR.chart_fence(third))
    # markdown makes each standalone marker its own paragraph
    html = CR.restore_fences("".join(f"<p>{part}</p>" for part in body.split("\n\n") if part.strip()),
                             stash)
    import html as html_lib
    import re
    found = [json.loads(html_lib.unescape(d)) for d in re.findall(r'data-panel="([^"]*)"', html)]
    assert found == [QUAD, second, third], "each marker names its own chart, at any count"


@pytest.mark.parametrize("panel", [None, "two-axis", {"kind": "fields"}, {"nodes": []}, ["two-axis"]])
def test_only_chart_kinds_get_a_fence(panel):
    assert CR.chart_fence(panel) == ""
    assert CR.is_chartable(panel) is False


def test_series_and_bar_are_chart_kinds():
    assert CR.is_chart_kind({"kind": "series"}) and CR.is_chart_kind({"kind": "bar"})
    assert not CR.is_chart_kind({"kind": ["bar"]}), "an unhashable kind is not a chart, not a crash"


_FIXTURES = json.loads((REPO / "okengine-charts" / "test" / "drawable-fixtures.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _FIXTURES, ids=[case["name"] for case in _FIXTURES])
def test_drawability_matches_the_browser_on_every_shared_fixture(case):
    """okengine#1153: the server strips a page's retired chart block only when the browser will draw
    its panel. okengine-charts/test/charts.test.js asserts `chartable` against this same list."""
    assert CR.is_chartable(case["panel"]) is case["drawable"]
    assert (CR.chart_fence(case["panel"]) != "") is case["drawable"], "a fence only for a drawable panel"


def test_a_number_too_large_for_a_float_is_not_a_position():
    """YAML can carry an integer JSON cannot: JavaScript would see Infinity, which is not finite."""
    assert CR.is_chartable({"kind": "two-axis", "nodes": [{"label": "a", "x": 10 ** 400, "y": 0.5}]}) is False
    assert CR.is_chartable({"kind": "bar", "x": ["a"], "series": [{"values": [10 ** 400]}]}) is False


def test_insert_chart_goes_under_the_title_or_first():
    fm = {"panel": QUAD}
    with_title = CR.insert_chart("# Title\nbody\n", fm)
    assert with_title.startswith("# Title\n\n```okengine-chart\n") and with_title.endswith("```\nbody\n")
    without = CR.insert_chart("body\n", fm)
    assert without.startswith("```okengine-chart\n") and without.endswith("```\n\nbody\n")
    assert CR.insert_chart("body\n", {"panel": {"kind": "fields"}}) == "body\n"
    assert CR.insert_chart("body\n", None) == "body\n"


def test_drop_charts_removes_every_fence_and_nothing_else():
    md = "# T\n\n" + CR.chart_fence(QUAD) + "\ntext\n\n```python\ncode\n```\n" + CR.chart_fence(QUAD)
    out = CR.drop_charts(md)
    assert "okengine-chart" not in out
    assert "```python\ncode\n```" in out and "text" in out
    assert CR.has_charts(md) and not CR.has_charts(out)


def test_retired_panel_svg_blocks_are_stripped():
    body = ("intro\n<!-- panel-svg v=abc123 -->\n<svg><circle/></svg>\n<!-- /panel-svg -->\nafter\n"
            "<!--panel-svg v=0a1b2c3d--><svg/><!-- /panel-svg -->tail")
    assert CR.strip_panel_svg(body) == "intro\nafter\ntail"


def test_the_ui_body_keeps_a_block_unless_the_panel_is_drawable():
    """A page whose only chart is the old block must keep it (advisor review, okengine#1151)."""
    body = "x\n<!-- panel-svg v=1 -->\n<svg/>\n<!-- /panel-svg -->\ny"
    assert CR.body_for_display({"panel": QUAD}, body) == "x\ny"
    assert CR.body_for_display({"panel": {"kind": "fields"}}, body) == body
    assert CR.body_for_display({}, body) == body
    assert CR.body_for_display(None, body) == body
    assert CR.display_panel({"panel": QUAD}) is QUAD
    assert CR.display_panel({"panel": {"kind": "fields"}}) is None
    assert CR.display_panel("not a mapping") is None
    # okengine#1153: a chart kind with nothing to place is drawn by nobody, so its block stays
    unplaced = {"kind": "two-axis", "nodes": [{"label": "Rival", "x": "high", "y": "low"}]}
    assert CR.body_for_display({"panel": unplaced}, body) == body
    assert CR.display_panel({"panel": unplaced}) is None
    assert CR.body_with_chart({"panel": unplaced}, body) == body
    assert CR.insert_chart("# T\nbody\n", {"panel": unplaced}) == "# T\nbody\n"


# --- rendering through Node ------------------------------------------------------------------------

def test_render_svg_sends_the_panel_to_render_js_and_returns_its_svg(node):
    assert CR.render_svg(QUAD, width=1000, height=500) == SVG
    (cmd,), kwargs = node.call_args
    assert cmd[0] == "/usr/bin/node" and cmd[1].endswith("okengine-charts/render.js")
    assert json.loads(kwargs["input"]) == {"panel": QUAD, "theme": "print", "width": 1000, "height": 500}
    assert kwargs["timeout"] == CR.RENDER_TIMEOUT_S and kwargs["check"] is False
    assert kwargs["capture_output"] is True, "render.js output must come back, not leak to the log"


def test_render_svg_defaults_to_a_print_sized_chart_and_takes_options_by_name_only(node):
    CR.render_svg(QUAD)
    sent = json.loads(node.call_args.kwargs["input"])
    assert (sent["theme"], sent["width"], sent["height"]) == ("print", 900, 540)
    with pytest.raises(TypeError):
        CR.render_svg(QUAD, "dark")  # pylint: disable=too-many-function-args


def test_the_documented_limits_hold():
    """Limits a deployment relies on (docs/technical-reference.md 9.3): a change is deliberate."""
    assert (CR.MAX_PANEL_BYTES, CR.RENDER_TIMEOUT_S, CR.MAX_CHARTS) == (200_000, 30, 12)


def test_the_size_limit_is_inclusive_of_its_last_byte(node, monkeypatch):
    CR.render_svg(QUAD)
    size = len(node.call_args.kwargs["input"])
    node.reset_mock()
    monkeypatch.setattr(CR, "MAX_PANEL_BYTES", size)
    assert CR.render_svg(QUAD) == SVG, "a request of exactly the limit is drawn"
    monkeypatch.setattr(CR, "MAX_PANEL_BYTES", size - 1)
    assert CR.render_svg(QUAD) is None and node.call_count == 1


@pytest.mark.parametrize("code", [1, -9])
def test_a_failed_render_is_not_trusted_even_when_its_output_looks_like_svg(node, code):
    """A non-zero exit (an error, or a signal's negative code) means the SVG may be partial."""
    node.return_value = _done(code, SVG)
    assert CR.render_svg(QUAD) is None


def test_a_render_error_logs_a_bounded_excerpt(node, caplog):
    node.return_value = _done(2, "", "e" * 500)
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        assert CR.render_svg(QUAD) is None
    assert "e" * 200 in caplog.text and "e" * 201 not in caplog.text


@pytest.mark.parametrize("result, reason", [
    (_done(2, "", "panel cannot be drawn"), "exit 2: panel cannot be drawn"),
    (_done(0, "not svg"), "exit 0"),
    (subprocess.TimeoutExpired("node", 30), "timed out"),
    (OSError("exec format error"), "exec format error"),
])
def test_render_failures_return_none_and_say_why(node, caplog, result, reason):
    if isinstance(result, BaseException):
        node.side_effect = result
    else:
        node.return_value = result
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        assert CR.render_svg(QUAD) is None
    assert reason in caplog.text


def test_no_node_or_no_renderer_returns_none(node, monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(CR.shutil, "which", lambda name: None)
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        assert CR.render_svg(QUAD) is None
    assert "node is not installed" in caplog.text
    monkeypatch.setattr(CR.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(CR, "charts_dir", lambda: None)
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        assert CR.render_svg(QUAD) is None
    assert "okengine-charts not found" in caplog.text
    node.assert_not_called()


def test_an_undrawable_or_oversized_panel_never_reaches_node(node, caplog):
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        assert CR.render_svg({"kind": "fields"}) is None
        assert CR.render_svg({"kind": "bar", "x": ["a"], "series": [{"values": [None]}]}) is None
    assert caplog.text.count("nothing the chart module can draw") == 2
    big = dict(QUAD, nodes=[{"label": "x" * 1000, "x": 0, "y": 0}] * 300)
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        assert CR.render_svg(big) is None
    assert "over" in caplog.text
    node.assert_not_called()


def test_the_renderer_digest_follows_every_file_that_draws_a_document_chart(tmp_path, monkeypatch):
    """okengine#1153: a cached deck is keyed on the renderer's files, not a hand-bumped revision."""
    charts = tmp_path / "okengine-charts"
    (charts / "vendor").mkdir(parents=True)
    for rel, text in (("render.js", "r1"), ("okengine-charts.js", "c1"), ("vendor/echarts.min.js", "e1")):
        (charts / rel).write_text(text)
    monkeypatch.setenv("OKENGINE_CHARTS_DIR", str(charts))
    seen = {CR.renderer_digest()}
    for rel in ("render.js", "okengine-charts.js", "vendor/echarts.min.js"):
        (charts / rel).write_text("changed " + rel)
        seen.add(CR.renderer_digest())
    assert len(seen) == 4, "each renderer file changes the digest"
    assert CR.renderer_digest() in seen and len(CR.renderer_digest()) == 16, "stable for unchanged files"
    monkeypatch.setattr(CR, "charts_dir", lambda: None)
    assert len(CR.renderer_digest()) == 16 and CR.renderer_digest() not in seen, "no renderer still yields a key"


def test_charts_dir_prefers_the_env_then_the_image_then_the_checkout(tmp_path, monkeypatch):
    def tree(name):
        d = tmp_path / name / "okengine-charts"
        d.mkdir(parents=True)
        (d / "render.js").write_text("")
        return d

    env, image, checkout = tree("env"), tree("image"), tree("repo")
    monkeypatch.setattr(CR, "__file__", str(tmp_path / "repo" / "src" / "okengine" / "chart_render.py"))
    monkeypatch.setattr(CR, "IMAGE_CHARTS_DIR", str(image))
    monkeypatch.setenv("OKENGINE_CHARTS_DIR", str(env))
    assert CR.charts_dir() == env
    monkeypatch.setenv("OKENGINE_CHARTS_DIR", str(tmp_path / "missing"))
    assert CR.charts_dir() == image, "an env path without render.js is skipped"
    monkeypatch.delenv("OKENGINE_CHARTS_DIR")
    (image / "render.js").unlink()
    assert CR.charts_dir() == checkout
    (checkout / "render.js").unlink()
    assert CR.charts_dir() is None


# --- documents -------------------------------------------------------------------------------------

def test_materialize_draws_each_chart_to_a_file_and_drops_what_cannot_be_drawn(node, tmp_path, caplog):
    # a hand-written fence with nothing to draw, as an old deck may carry, never reaches node
    empty = '```okengine-chart\n{"kind": "bar", "x": [], "series": []}\n```\n'
    md = ("# T\n\n" + CR.chart_fence(QUAD) + "\nmiddle\n\n```okengine-chart\n{broken\n```\n\n"
          + empty + "\n" + CR.chart_fence(QUAD))
    node.side_effect = [_done(), _done(2, "", "panel cannot be drawn")]
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        out = CR.materialize(md, tmp_path, "pandoc")
    assert out == "# T\n\n![](okengine-chart-1.svg){width=100%}\n\nmiddle\n\n\n\n"
    assert (tmp_path / "okengine-chart-1.svg").read_text() == SVG
    assert node.call_count == 2
    assert "not JSON" in caplog.text and "nothing the chart module can draw" in caplog.text
    assert "exit 2" in caplog.text


def test_materialize_caps_the_charts_per_document(node, tmp_path, caplog):
    md = CR.chart_fence(QUAD) * (CR.MAX_CHARTS + 2)
    with caplog.at_level(logging.WARNING, logger="okengine.chart_render"):
        out = CR.materialize(md, tmp_path)
    assert out.count("![](okengine-chart-") == CR.MAX_CHARTS
    assert node.call_count == CR.MAX_CHARTS
    assert "already has" in caplog.text


def test_a_deck_copy_gets_absolute_chart_paths_and_its_own_images_resolved(node, tmp_path):
    deck_dir = tmp_path / "vault" / "briefings"
    deck_dir.mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    md = ("---\nmarp: true\n---\n\n## Map\n\n" + CR.chart_fence(QUAD)
          + "\n![bg](assets/logo.png) ![x](https://e.com/a.png) ![y](/abs/b.png) ![z](data:image/png;base64,AA)"
          + " ![w](#frag)\n")
    out = CR.deck_for_render(md, deck_dir, work)
    assert f"![h:480]({work / 'okengine-chart-1.svg'})" in out
    assert f"![bg]({deck_dir.resolve() / 'assets/logo.png'})" in out
    for kept in ("](https://e.com/a.png)", "](/abs/b.png)", "](data:image/png;base64,AA)", "](#frag)"):
        assert kept in out
    _, kwargs = node.call_args
    assert json.loads(kwargs["input"])["width"] == 1000
