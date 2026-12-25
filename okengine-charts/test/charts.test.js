/* Tests for okengine-charts.js and render.js (okengine#1151). Run: node --test okengine-charts/test/
 * The ECharts used here is the vendored bundle itself, so a test that renders proves the real library
 * draws the option, not a stand-in. Only the browser entry point (mount) uses a recording fake, because
 * Node has no DOM element to draw into. */
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const {spawnSync} = require("node:child_process");

const ROOT = path.join(__dirname, "..");
const C = require(path.join(ROOT, "okengine-charts.js"));
const echarts = require(path.join(ROOT, "vendor", "echarts.min.js"));
const R = require(path.join(ROOT, "render.js"));

const QUAD = {
  kind: "two-axis", x_label: "Feature breadth \u2192", y_label: "Integration depth \u2191",
  quadrants: {top_left: "Integration-led", top_right: "Full-stack", bottom_left: "Niche", bottom_right: "Breadth-led"},
  nodes: [
    {label: "Rival", slug: "rival", x: 0.2, y: 0.8, note: "ships 40 integrations"},
    {label: "Acme Widgets (home)", slug: "acme-widgets", x: 0.9, y: 0.55, home: true},
    {label: "EdgeCo", slug: "edgeco", x: 0.95, y: 0.1},
  ],
};

// --- input normalization: a panel is agent-authored --------------------------------------------------

test("a node without a usable position is dropped, not drawn at the origin", () => {
  const d = C.normalizeTwoAxis({nodes: [
    {label: "ok", x: 0.5, y: "0.25"}, {label: "words", x: "high", y: 0.2}, {label: "missing"},
    {label: "nan", x: NaN, y: 0.1}, "scalar", null, {x: 0.1, y: 0.1}, {label: "big", x: 7, y: -3},
    {slug: "slug-only", x: 0.3, y: 0.3}, {label: "blank", x: " ", y: 0.3},
  ]});
  assert.deepEqual(d.nodes.map(n => [n.label, n.x, n.y]),
    [["ok", 0.5, 0.25], ["big", 1, 0], ["slug-only", 0.3, 0.3]]);
});

test("labels are clipped plain text and the (home) suffix the model sometimes adds is dropped", () => {
  const d = C.normalizeTwoAxis({nodes: [
    {label: "A".repeat(500), x: 0.1, y: 0.1}, {label: "Home Co (home)", x: 0.2, y: 0.2, home: true},
    {label: {nested: 1}, slug: "obj", x: 0.3, y: 0.3}, {label: "  spaced\n  out ", x: 0.4, y: 0.4},
  ]});
  assert.equal(d.nodes[0].label.length, 60);
  assert.equal(d.nodes[1].label, "Home Co");
  assert.equal(d.nodes[2].label, "obj");
  assert.equal(d.nodes[3].label, "spaced out");
});

test("nodes on the same point fan out around it, deterministically, and edges follow them", () => {
  const panel = {nodes: [0, 1, 2].map(i => ({label: `n${i}`, slug: `n${i}`, x: 0.5, y: 0.5}))
    .concat([{label: "edge", slug: "edge", x: 1, y: 1}, {label: "edge2", slug: "edge2", x: 1, y: 1}]),
    edges: [["n2", "edge2"]]};
  const d = C.normalizeTwoAxis(panel);
  const pos = d.nodes.map(n => `${n.x.toFixed(3)},${n.y.toFixed(3)}`);
  assert.equal(pos[0], "0.500,0.500", "the first keeps the point");
  assert.equal(new Set(pos).size, 5, "every node gets its own spot");
  assert.ok(d.nodes.every(n => n.x >= 0 && n.x <= 1 && n.y >= 0 && n.y <= 1), "clamped to the plot");
  assert.deepEqual(C.normalizeTwoAxis(panel).nodes, d.nodes, "deterministic");
  assert.deepEqual([d.edges[0][0].x, d.edges[0][1].y], [d.nodes[2].x, d.nodes[4].y]);
});

test("only a boolean true marks the home company", () => {
  const d = C.normalizeTwoAxis({nodes: [{label: "a", x: 0, y: 0, home: "true"}, {label: "b", x: 0, y: 0, home: 1},
    {label: "c", x: 0, y: 0, home: true}]});
  assert.deepEqual(d.nodes.map(n => n.home), [false, false, true]);
});

test("bands and edges keep only well-formed entries", () => {
  const d = C.normalizeTwoAxis({
    nodes: [{label: "A", slug: "a", x: 0.1, y: 0.1}, {label: "B", slug: "b", x: 0.9, y: 0.9}],
    x_bands: [{label: "Genesis", from: 0, to: 0.25}, {label: "backwards", from: 0.5, to: 0.4}, "bad",
      {label: "no-to", from: 0.1}],
    edges: [["a", "b"], ["a", "missing"], ["a", "a"], ["a"], "ab", null],
    quadrants: "not a mapping",
  });
  assert.deepEqual(d.bands, [{label: "Genesis", from: 0, to: 0.25}]);
  assert.deepEqual(d.edges.map(([a, b]) => [a.slug, b.slug]), [["a", "b"]]);
  assert.deepEqual(d.quadrants, {top_left: "", top_right: "", bottom_left: "", bottom_right: ""});
});

test("series values keep gaps as gaps and read numbers written as text", () => {
  const d = C.normalizeSeries({x: ["d1", "d2", "d3", "d4"], unit: "%", y_label: "rate \u2191",
    series: [{name: "s", values: ["12%", "1,200", null, "n/a"]}, {name: "empty", values: [null, "x"]},
      "scalar", {values: [1, 2, 3, 4, 5, 6]}]});
  assert.deepEqual(d.series.map(s => [s.name, s.values]),
    [["s", [12, 1200, null, null]], ["series 2", [1, 2, 3, 4]]]);
  assert.equal(d.yLabel, "rate");
  assert.equal(d.unit, "%");
});

test("missing collections normalize to empty, never throw", () => {
  assert.deepEqual(C.normalizeSeries({}).series, []);
  assert.deepEqual(C.normalizeTwoAxis({}).nodes, []);
});

// --- what gets drawn ---------------------------------------------------------------------------------

test("the quadrant draws named cells, a separate home series, and flips labels near the right edge", () => {
  const o = C.optionFor(QUAD, "print");
  const [rivals, home] = o.series;
  assert.deepEqual(rivals.markArea.data.map(a => a[0].name), ["Integration-led", "Full-stack", "Niche", "Breadth-led"]);
  assert.deepEqual(rivals.data.map(p => [p.name, p.label.position]), [["Rival", "right"], ["EdgeCo", "left"]]);
  assert.equal(home.data[0].name, "Acme Widgets");
  assert.equal(home.data[0].label.position, "left", "a home node at x=0.9 must not run off the chart");
  assert.equal(home.itemStyle.color, C.THEMES.print.home);
  assert.equal(o.xAxis.name, "Feature breadth  →");
  assert.equal(o.xAxis.axisLabel.formatter(0), "Low");
  assert.equal(o.xAxis.axisLabel.formatter(1), "High");
  assert.equal(o.xAxis.axisLabel.formatter(0.5), "");
});

test("a quadrant without cell names or a home company still draws, with no empty cells", () => {
  const o = C.optionFor({kind: "two-axis", nodes: [{label: "A", x: 0.1, y: 0.2}]}, "dark");
  assert.equal(o.series.length, 1);
  assert.deepEqual(o.series[0].markArea.data, []);
  assert.equal(o.xAxis.name, "");
  assert.equal(o.series[0].markLine, undefined);
});

test("a crowded map hides overlapping labels and draws Wardley bands and edges", () => {
  const nodes = Array.from({length: 31}, (_, i) => ({label: `n${i}`, slug: `n${i}`, x: i / 31, y: 0.5}));
  const o = C.optionFor({kind: "two-axis", nodes, x_bands: [{label: "Genesis", from: 0, to: 0.5},
    {label: "Custom", from: 0.5, to: 1}], edges: [["n0", "n1"]]}, "print");
  const s = o.series[0];
  assert.deepEqual(s.labelLayout, {hideOverlap: true});
  assert.equal(s.symbolSize, 7);
  assert.deepEqual(s.markArea.data.map(a => [a[0].name, a[0].itemStyle.color]),
    [["Genesis", "transparent"], ["Custom", C.THEMES.print.band]]);
  assert.equal(s.markLine.data.length, 1);
  assert.equal(o.xAxis.axisLabel.show, false, "bands name the x regions");
  assert.equal(C.optionFor(QUAD, "print").xAxis.axisLabel.show, true);
});

test("tooltips escape every model-written string", () => {
  const evil = {kind: "two-axis", nodes: [{label: "<img src=x onerror=alert(1)>", x: 0.5, y: 0.5,
    note: "\"><script>alert(2)</script>"}]};
  const o = C.optionFor(evil, "dark");
  const p = o.series[0].data[0];
  const html = o.series[0].tooltip.formatter({name: p.name, data: p});
  assert.ok(!html.includes("<img") && !html.includes("<script"), html);
  assert.ok(html.includes("&lt;img src=x onerror=alert(1)&gt;"));
  const plain = o.series[0].tooltip.formatter({name: "n", data: {}});
  assert.equal(plain, "<b>n</b>");
  const series = C.optionFor({kind: "series", x: ["<b>"], series: [{name: "<i>", values: [1]}]}, "dark");
  const tip = series.tooltip.formatter([{axisValue: "<b>", seriesName: "<i>", value: 1}]);
  assert.ok(!tip.includes("<i>") && tip.includes("&lt;b&gt;"), tip);
});

test("series draw lines, bars draw bars, and units reach labels and tooltips", () => {
  const p = {x: ["2026-12-01", "2026-12-08"], unit: "%", series: [{name: "hit", values: [40, 55]},
    {name: "miss", values: [60, null]}]};
  const line = C.optionFor(Object.assign({kind: "series"}, p), "print");
  assert.deepEqual(line.series.map(s => s.type), ["line", "line"]);
  assert.ok(line.legend, "two series need a legend");
  assert.equal(line.yAxis.axisLabel.formatter(40), "40 %");
  assert.equal(line.tooltip.formatter([{axisValue: "d", seriesName: "miss", value: null}]), "<b>d</b><br>miss: —");
  assert.equal(line.tooltip.formatter([{axisValue: "d", seriesName: "hit", value: 40}]), "<b>d</b><br>hit: 40 %");
  const bar = C.optionFor(Object.assign({kind: "bar"}, p, {unit: ""}), "dark");
  assert.deepEqual(bar.series.map(s => s.type), ["bar", "bar"]);
  assert.equal(bar.xAxis.boundaryGap, true);
  assert.equal(bar.yAxis.axisLabel.formatter(3), "3");
  const single = C.optionFor({kind: "series", x: ["a"], series: [{name: "s", values: [1]}]}, "dark");
  assert.equal(single.legend, undefined);
});

test("long series stop drawing a marker at every point", () => {
  const x = Array.from({length: 41}, (_, i) => `d${i}`);
  const o = C.optionFor({kind: "series", x, series: [{name: "s", values: x.map((_, i) => i)}]}, "dark");
  assert.equal(o.series[0].showSymbol, false);
});

test("anything that cannot be drawn is null, never a throw", () => {
  for (const p of [null, undefined, "two-axis", 7, {}, {kind: "fields"}, {kind: "two-axis", nodes: []},
    {kind: "series", x: [], series: [{name: "s", values: [1]}]}, {kind: "bar", x: ["a"], series: []}]) {
    assert.equal(C.optionFor(p, "dark"), null, JSON.stringify(p));
    assert.equal(C.chartable(p), false);
  }
  assert.equal(C.chartable(QUAD), true);
});

test("drawability matches the server's mirror on every shared fixture (okengine#1153)", () => {
  // tests/test_chart_render.py asserts okengine.chart_render.is_chartable against this same list:
  // the server strips a page's retired chart block only when the browser will draw its panel
  const fixtures = require(path.join(__dirname, "drawable-fixtures.json"));
  assert.ok(fixtures.length >= 40);
  for (const f of fixtures) assert.equal(C.chartable(f.panel), f.drawable, f.name);
});

test("a series or bar title is drawn above the plot, and a legend moves under it", () => {
  const p = {x: ["a", "b"], series: [{name: "s", values: [1, 2]}]};
  const plain = C.optionFor(Object.assign({kind: "bar"}, p), "print");
  assert.equal(plain.title, undefined);
  const titled = C.optionFor(Object.assign({kind: "bar", title: "  Open   predictions\n" + "x".repeat(200)}, p), "print");
  assert.equal(titled.title.text, "Open predictions " + "x".repeat(103), "clipped plain text");
  assert.equal(titled.title.textStyle.color, C.THEMES.print.text);
  assert.equal(titled.grid.top, plain.grid.top + 28, "the plot starts under the title");
  const two = Object.assign({}, p, {series: p.series.concat([{name: "t", values: [3, 4]}])});
  const legend = C.optionFor(Object.assign({kind: "series", title: "Hit rate"}, two), "dark");
  assert.deepEqual([legend.legend.top, legend.grid.top], [28, 64]);
  assert.equal(C.optionFor(Object.assign({kind: "series"}, two), "dark").legend.top, 0);
  assert.equal(C.optionFor(Object.assign({kind: "bar", title: {nested: 1}}, p), "dark").title, undefined);
  const svg = C.renderSVG(echarts, Object.assign({kind: "bar", title: "Hit <rate>"}, p), {});
  assert.ok(svg.includes("Hit &lt;rate&gt;") && !svg.includes("<rate>"), "the title is escaped text in the SVG");
});

test("an unknown theme name falls back to the dark theme, and themes are copies", () => {
  const t = C.theme("nope");
  assert.equal(t.text, C.THEMES.dark.text);
  t.text = "changed";
  assert.equal(C.THEMES.dark.text, "#e6edf3");
});

test("sparklines need two real points", () => {
  assert.equal(C.sparklineOption([0.4], "dark"), null);
  assert.equal(C.sparklineOption([0.4, "x"], "dark"), null);
  assert.equal(C.sparklineOption("nope", "dark"), null);
  const o = C.sparklineOption([0.35, 0.4, "0.45"], C.theme("print"));
  assert.deepEqual(o.series[0].data, [0.35, 0.4, 0.45]);
  assert.equal(o.series[0].lineStyle.color, C.THEMES.print.dot);
  assert.equal(o.tooltip.formatter([{axisValue: 2, value: 0.4}]), "2: 0.4");
});

// --- real rendering with the vendored ECharts --------------------------------------------------------

test("the vendored ECharts renders the quadrant to SVG with every label", () => {
  const svg = C.renderSVG(echarts, QUAD, {theme: "print", width: 800, height: 500});
  assert.match(svg, /^<svg[^>]*width="800"[^>]*height="500"/);
  for (const s of ["Rival", "Acme Widgets", "EdgeCo", "Integration-led", "Breadth-led", "Low", "High"]) {
    assert.ok(svg.includes(s), `missing ${s}`);
  }
  assert.ok(svg.includes(C.THEMES.print.home.toUpperCase()) || svg.includes(C.THEMES.print.home),
    "the home marker color is drawn");
});

test("the vendored ECharts renders series and bars, and escapes text into the SVG", () => {
  for (const kind of ["series", "bar"]) {
    const svg = C.renderSVG(echarts, {kind, x: ["<a>", "b"], series: [{name: "s", values: [1, 2]}]}, {});
    assert.ok(svg.startsWith("<svg") && svg.includes('width="900"'), kind);
    assert.ok(!svg.includes("<a>") && svg.includes("&lt;a&gt;"), kind);
  }
  assert.equal(C.renderSVG(echarts, {kind: "fields"}, {theme: "print"}), null);
  assert.match(C.renderSVG(echarts, QUAD), /^<svg[^>]*width="900"[^>]*height="540"/, "defaults: print, 900x540");
});

test("render.js: drawn, cannot draw, and bad input exit with distinct codes", () => {
  const ok = R.main(JSON.stringify({panel: QUAD, width: 50, height: 99999}));
  assert.equal(ok.code, 0);
  assert.match(ok.out, /^<svg[^>]*width="200"[^>]*height="1600"/, "sizes are clamped");
  assert.deepEqual(R.main(JSON.stringify({panel: {kind: "fields"}})), {code: 2, out: "", err: "panel cannot be drawn"});
  assert.equal(R.main("{not json").code, 1);
  assert.equal(R.main("null").code, 1);
  assert.equal(R.main(JSON.stringify({panel: "x"})).code, 1);
  assert.equal(R.size("wide", "width", 900), 900);
  const dark = R.main(JSON.stringify({panel: QUAD, theme: "dark"}), {charts: C, echarts});
  assert.ok(dark.out.includes(C.THEMES.dark.home) || dark.out.includes(C.THEMES.dark.home.toUpperCase()));
});

test("render.js runs as the PDF paths run it: JSON on stdin, SVG on stdout, then exits", () => {
  const run = input => spawnSync(process.execPath, [path.join(ROOT, "render.js")], {input, timeout: 20000});
  const ok = run(JSON.stringify({panel: QUAD}));
  assert.equal(ok.status, 0, ok.stderr.toString());
  assert.match(ok.stdout.toString(), /^<svg/);
  const no = run(JSON.stringify({panel: {kind: "fields"}}));
  assert.equal(no.status, 2);
  assert.equal(no.stdout.length, 0);
  assert.match(no.stderr.toString(), /cannot be drawn/);
});

// --- browser entry points ----------------------------------------------------------------------------

function fakeECharts() {
  const calls = {init: [], options: [], handlers: {}};
  return {calls, init(el, themeArg, opts) {
    calls.init.push([el, themeArg, opts]);
    return {setOption: o => calls.options.push(o), on: (ev, fn) => { calls.handlers[ev] = fn; }};
  }};
}

test("mount draws into the element and opens a clicked node's page", () => {
  const fake = fakeECharts(), opened = [];
  const chart = C.mount(fake, "EL", QUAD, {onOpen: s => opened.push(s)});
  assert.ok(chart);
  assert.deepEqual(fake.calls.init[0], ["EL", null, {renderer: "svg"}]);
  fake.calls.handlers.click({data: {slug: "rival"}});
  fake.calls.handlers.click({data: {}});
  fake.calls.handlers.click({});
  assert.deepEqual(opened, ["rival"]);
});

test("mount draws sparklines, uses a requested renderer, and skips what cannot be drawn", () => {
  const fake = fakeECharts();
  assert.ok(C.mount(fake, "EL", [0.1, 0.2], {sparkline: true, renderer: "canvas"}));
  assert.equal(fake.calls.init[0][2].renderer, "canvas");
  assert.equal(fake.calls.handlers.click, undefined, "no click handler without onOpen");
  assert.equal(C.mount(fake, "EL", {kind: "fields"}), null);
  assert.equal(fake.calls.init.length, 1, "nothing is initialized for an undrawable panel");
});

test("the page's CSS variables override the dark theme, and blanks keep the default", () => {
  const vars = {"--text": " #fff ", "--live": "#0af", "--fail": ""};
  const t = C.themeFromCSS({getPropertyValue: k => vars[k] || ""});
  assert.equal(t.text, "#fff");
  assert.equal(t.dot, "#0af");
  assert.equal(t.home, C.THEMES.dark.home);
});

// --- browser glue: placeholders, hydration, table sparklines -----------------------------------------

function fakeEl(attrs) {
  const a = Object.assign({}, attrs);
  return {attrs: a, getAttribute: k => (k in a ? a[k] : null), setAttribute: (k, v) => { a[k] = v; }};
}

test("a placeholder carries the panel as escaped JSON, and only for something drawable", () => {
  const html = C.placeholder({kind: "two-axis", nodes: [{label: "\"><b>x", x: 0.1, y: 0.1}]});
  assert.match(html, /^<div class="okc-chart" data-panel="[^"]*"><\/div>$/);
  assert.ok(!html.includes("<b>"));
  assert.equal(C.placeholder({kind: "fields"}), "");
  assert.equal(C.placeholder([0.2], {sparkline: true}), "");
  assert.equal(C.placeholder([0.2, 0.3], {sparkline: true, size: "small"}),
    '<div class="okc-chart okc-trend okc-small" data-sparkline="1" data-panel="[0.2,0.3]"></div>');
  assert.match(C.placeholder(QUAD, {size: "bad class\"><x"}), /^<div class="okc-chart" /, "a size is a class token or nothing");
});

test("hydrate draws each placeholder once, hides what cannot be drawn, and wires click-through", () => {
  const good = fakeEl({"data-panel": JSON.stringify(QUAD)});
  const spark = fakeEl({"data-panel": "[0.1,0.4]", "data-sparkline": "1"});
  const broken = fakeEl({"data-panel": "{not json"});
  const empty = fakeEl({});
  const root = {querySelectorAll: sel => {
    assert.equal(sel, ".okc-chart:not([data-okc-done])");
    return [good, spark, broken, empty];
  }};
  const fake = fakeECharts(), opened = [];
  const charts = C.hydrate(fake, root, {theme: C.theme("dark"), onOpen: s => opened.push(s)});
  assert.equal(charts.length, 2);
  for (const el of [good, spark, broken, empty]) assert.equal(el.attrs["data-okc-done"], "1");
  assert.equal(broken.attrs.hidden, "");
  assert.equal(empty.attrs.hidden, "");
  assert.equal(good.attrs.hidden, undefined);
  fake.calls.handlers.click({data: {slug: "rival"}});
  assert.deepEqual(opened, ["rival"]);
  assert.deepEqual(C.hydrate(fake, {querySelectorAll: () => []}), []);
});

test("sparkSVG draws a numeric polyline, widens a flat range, and escapes its color", () => {
  assert.equal(C.sparkSVG([0.5]), "");
  assert.equal(C.sparkSVG("x"), "");
  const flat = C.sparkSVG([0.5, 0.5]);
  assert.match(flat, /points="2\.0,8\.0 70\.0,8\.0"/, "a constant series sits mid-height");
  const up = C.sparkSVG([0, "x", 1], {width: 20, height: 10, color: "#0af\"><script>"});
  assert.match(up, /points="2\.0,8\.0 18\.0,2\.0"/);
  assert.ok(!up.includes("<script>"));
  assert.match(up, /stroke="#0af&quot;&gt;&lt;script&gt;"/);
  assert.match(C.sparkSVG([0.2, 0.9]), /stroke="currentColor"/);
});
