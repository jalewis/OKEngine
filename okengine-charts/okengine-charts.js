/* okengine-charts.js — one chart definition for every surface that draws a page `panel:` (okengine#1151).
 *
 * The cockpit and reader run it in the browser with the vendored ECharts; the PDF paths (deck and page
 * exports) run the same file in Node with ECharts server-side rendering. A panel is agent-authored
 * frontmatter, so every field is untrusted: numbers are coerced, strings are clipped, and anything that
 * reaches HTML (the tooltip) is escaped. A panel that cannot be drawn yields null, never a throw.
 *
 * Panel kinds:
 *   two-axis  {x_label, y_label, nodes: [{label, slug, x, y, home?, note?}], quadrants?, x_bands?, edges?}
 *   series    {x: [labels], series: [{name, values}], y_label?, unit?, title?}   (a line per series)
 *   bar       same shape as series, drawn as grouped bars
 * plus sparklines (a bare list of numbers) for the cockpit's prediction trajectories.
 */
/* node:coverage disable */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.OkCharts = factory();   // the browser arm: Node never takes it
})(typeof self !== "undefined" ? self : this, function () {
  /* node:coverage enable */
  "use strict";

  const THEMES = {
    // the cockpit/reader palette (style.css :root); mount() overrides it from the live CSS variables
    dark: {bg: "transparent", text: "#e6edf3", muted: "#8b949e", grid: "#21262d", panel: "#161b22",
      dot: "#58a6ff", home: "#f85149", cell: "rgba(255,255,255,0.018)", band: "rgba(255,255,255,0.03)",
      edge: "#6e7681", font: "ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif",
      palette: ["#58a6ff", "#3fb950", "#d29922", "#bc8cff", "#f85149", "#39c5cf", "#db61a2"]},
    // PDFs print on white
    print: {bg: "#ffffff", text: "#111827", muted: "#6b7280", grid: "#e5e7eb", panel: "#ffffff",
      dot: "#2563eb", home: "#dc2626", cell: "rgba(17,24,39,0.025)", band: "rgba(17,24,39,0.035)",
      edge: "#9ca3af", font: "'DejaVu Sans', Helvetica, Arial, sans-serif",
      palette: ["#2563eb", "#16a34a", "#d97706", "#7c3aed", "#dc2626", "#0891b2", "#db2777"]},
  };
  const MAX_LABEL = 60, MAX_TITLE = 120, MAX_NOTE = 240, MAX_NODES = 200, MAX_POINTS = 500, MAX_SERIES = 12;
  const ARROWS = /[\u2190-\u2193]/g;

  function esc(s) {
    return String(s).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  }

  function text(v, max) {
    if (v === null || v === undefined || typeof v === "object") return "";
    return String(v).replace(/\s+/g, " ").trim().slice(0, max);
  }

  function axisName(v) {
    return text(v, MAX_LABEL).replace(ARROWS, "").trim();
  }

  // a coordinate in [0, 1]; null when it is not a finite number (the node is then dropped, not
  // silently drawn at the origin)
  function unit(v) {
    const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v;
    if (typeof n !== "number" || !Number.isFinite(n)) return null;
    return Math.min(1, Math.max(0, n));
  }

  // a measured value; null keeps a gap in a line instead of inventing a zero
  function value(v) {
    const n = typeof v === "string" && v.trim() !== "" ? Number(v.replace(/[%,]/g, "")) : v;
    return typeof n === "number" && Number.isFinite(n) ? n : null;
  }

  function list(v, max) {
    return Array.isArray(v) ? v.slice(0, max) : [];
  }

  // Nodes placed on exactly the same point (a lane that rates on a coarse scale stacks 21 of them)
  // fan out on a small sunflower around it, deterministically: the first keeps the point.
  function spread(nodes) {
    const seen = new Map();
    return nodes.map(n => {
      const key = n.x + "," + n.y, k = seen.get(key) || 0;
      seen.set(key, k + 1);
      if (!k) return n;
      const angle = k * 2.399963, r = 0.018 * Math.sqrt(k);
      return Object.assign({}, n, {x: Math.min(1, Math.max(0, n.x + r * Math.cos(angle))),
        y: Math.min(1, Math.max(0, n.y + r * Math.sin(angle)))});
    });
  }

  function normalizeTwoAxis(panel) {
    const nodes = [];
    for (const n of list(panel.nodes, MAX_NODES)) {
      if (!n || typeof n !== "object") continue;
      const x = unit(n.x), y = unit(n.y), label = text(n.label, MAX_LABEL) || text(n.slug, MAX_LABEL);
      if (x === null || y === null || !label) continue;
      nodes.push({label: label.replace(/\s*\(home\)$/i, ""), slug: text(n.slug, 200), x, y,
        home: n.home === true, note: text(n.note, MAX_NOTE)});
    }
    const q = panel.quadrants && typeof panel.quadrants === "object" ? panel.quadrants : {};
    const quadrants = {top_left: text(q.top_left, MAX_LABEL), top_right: text(q.top_right, MAX_LABEL),
      bottom_left: text(q.bottom_left, MAX_LABEL), bottom_right: text(q.bottom_right, MAX_LABEL)};
    const bands = [];
    for (const b of list(panel.x_bands, 12)) {
      if (!b || typeof b !== "object") continue;
      const from = unit(b.from), to = unit(b.to);
      if (from === null || to === null || to <= from) continue;
      bands.push({label: text(b.label, MAX_LABEL), from, to});
    }
    const placed = spread(nodes);
    const at = new Map(placed.map(n => [n.slug, n]));
    const edges = [];
    for (const e of list(panel.edges, 400)) {
      if (!Array.isArray(e) || e.length < 2) continue;
      const a = at.get(text(e[0], 200)), b = at.get(text(e[1], 200));
      if (a && b && a !== b) edges.push([a, b]);
    }
    return {xLabel: axisName(panel.x_label), yLabel: axisName(panel.y_label), nodes: placed, quadrants, bands, edges};
  }

  function normalizeSeries(panel) {
    const x = list(panel.x, MAX_POINTS).map(v => text(v, MAX_LABEL));
    const series = [];
    for (const s of list(panel.series, MAX_SERIES)) {
      if (!s || typeof s !== "object") continue;
      const values = list(s.values, x.length).map(value);
      if (!values.some(v => v !== null)) continue;
      series.push({name: text(s.name, MAX_LABEL) || `series ${series.length + 1}`, values});
    }
    return {x, series, yLabel: axisName(panel.y_label), unit: text(panel.unit, 12), title: text(panel.title, MAX_TITLE)};
  }

  function tooltipBox(t) {
    return {trigger: "item", confine: true, backgroundColor: t.panel, borderColor: t.grid,
      textStyle: {color: t.text, fontSize: 12}, extraCssText: "max-width:320px;white-space:normal;"};
  }

  function axis(t, name, extra) {
    return Object.assign({name, nameLocation: "middle", nameTextStyle: {color: t.muted, fontSize: 12},
      axisLine: {lineStyle: {color: t.grid}}, axisTick: {show: false},
      axisLabel: {color: t.muted}, splitLine: {lineStyle: {color: t.grid}}}, extra);
  }

  // a label right of a dot near the right edge runs off the chart: flip it to the left
  function side(n) {
    return n.x > 0.72 ? "left" : "right";
  }

  function twoAxisOption(panel, t) {
    const d = normalizeTwoAxis(panel);
    if (!d.nodes.length) return null;
    const point = n => ({name: n.label, value: [n.x, n.y], slug: n.slug, note: n.note,
      label: {position: side(n)}});
    const rivals = d.nodes.filter(n => !n.home), home = d.nodes.filter(n => n.home);
    const lowHigh = v => (v === 0 ? "Low" : v === 1 ? "High" : "");
    const crowded = d.nodes.length > 30;
    const areas = [];
    const cell = (x0, y0, x1, y1, name, position) => {
      if (name) areas.push([{xAxis: x0, yAxis: y0, name, label: {position, color: t.muted, fontSize: 11,
        fontWeight: 600}, itemStyle: {color: t.cell}}, {xAxis: x1, yAxis: y1}]);
    };
    cell(0, 0.5, 0.5, 1, d.quadrants.top_left, "insideTopLeft");
    cell(0.5, 0.5, 1, 1, d.quadrants.top_right, "insideTopRight");
    cell(0, 0, 0.5, 0.5, d.quadrants.bottom_left, "insideBottomLeft");
    cell(0.5, 0, 1, 0.5, d.quadrants.bottom_right, "insideBottomRight");
    d.bands.forEach((b, i) => areas.push([{xAxis: b.from, yAxis: 0, name: b.label,
      label: {position: "insideBottom", color: t.muted, fontSize: 11, fontWeight: 600},
      itemStyle: {color: i % 2 ? t.band : "transparent"}}, {xAxis: b.to, yAxis: 1}]));
    const tip = p => {
      const note = p.data && p.data.note ? `<div style="margin-top:4px;color:${t.muted}">${esc(p.data.note)}</div>` : "";
      return `<b>${esc(p.name)}</b>${note}`;
    };
    const rivalSeries = {type: "scatter", name: "rivals", data: rivals.map(point), symbolSize: crowded ? 7 : 11,
      itemStyle: {color: t.dot, borderColor: t.panel, borderWidth: 1.5},
      label: {show: true, formatter: "{b}", color: t.text, fontSize: crowded ? 10 : 12},
      labelLayout: crowded ? {hideOverlap: true} : {moveOverlap: "shiftY"},
      emphasis: {focus: "self", scale: 1.4}, tooltip: {formatter: tip},
      markArea: {silent: true, data: areas}};
    if (d.edges.length) {
      rivalSeries.markLine = {silent: true, symbol: ["none", "arrow"], symbolSize: 6,
        lineStyle: {color: t.edge, width: 1, type: "solid", opacity: 0.7}, label: {show: false},
        data: d.edges.map(([a, b]) => [{coord: [a.x, a.y]}, {coord: [b.x, b.y]}])};
    }
    const series = [rivalSeries];
    if (home.length) {
      series.push({type: "scatter", name: "home", data: home.map(point), symbolSize: 18, z: 5,
        itemStyle: {color: t.home, borderColor: "#ffffff", borderWidth: 2},
        label: {show: true, formatter: "{b}", color: t.home, fontWeight: 700, fontSize: 13},
        tooltip: {formatter: tip}});
    }
    return {backgroundColor: t.bg, animation: false, textStyle: {fontFamily: t.font},
      grid: {left: 56, right: 28, top: 20, bottom: 56}, tooltip: tooltipBox(t),
      // stage bands (a Wardley map) name the x axis's regions; Low/High would only repeat them
      xAxis: axis(t, d.xLabel ? d.xLabel + "  →" : "", {type: "value", min: 0, max: 1, interval: 0.5,
        nameGap: 30, axisLabel: {color: t.muted, show: !d.bands.length, formatter: lowHigh}}),
      yAxis: axis(t, d.yLabel ? d.yLabel + "  →" : "", {type: "value", min: 0, max: 1, interval: 0.5,
        nameGap: 36, axisLabel: {color: t.muted, formatter: lowHigh}}),
      series};
  }

  function seriesOption(panel, t, kind) {
    const d = normalizeSeries(panel);
    if (!d.x.length || !d.series.length) return null;
    const suffix = d.unit ? " " + d.unit : "";
    // a title takes the top line; a legend (several series) sits under it
    const head = d.title ? 28 : 0;
    return {backgroundColor: t.bg, animation: false, textStyle: {fontFamily: t.font}, color: t.palette,
      title: d.title ? {text: d.title, left: "center", top: 0,
        textStyle: {color: t.text, fontSize: 14, fontWeight: 600}} : undefined,
      grid: {left: 56, right: 24, top: head + (d.series.length > 1 ? 36 : 16), bottom: 40, containLabel: true},
      legend: d.series.length > 1 ? {top: head, textStyle: {color: t.muted}} : undefined,
      tooltip: Object.assign(tooltipBox(t), {trigger: "axis",
        formatter: ps => `<b>${esc(ps[0].axisValue)}</b>` + ps.map(p =>
          `<br>${esc(p.seriesName)}: ${p.value === null || p.value === undefined ? "—" : esc(p.value) + esc(suffix)}`).join("")}),
      xAxis: axis(t, "", {type: "category", data: d.x, boundaryGap: kind === "bar", splitLine: {show: false}}),
      yAxis: axis(t, d.yLabel, {type: "value", nameGap: 44, nameRotate: 90,
        axisLabel: {color: t.muted, formatter: v => v + suffix}}),
      series: d.series.map(s => kind === "bar"
        ? {type: "bar", name: s.name, data: s.values, barMaxWidth: 28}
        : {type: "line", name: s.name, data: s.values, showSymbol: d.x.length <= 40, connectNulls: false,
            lineStyle: {width: 2}})};
  }

  function sparklineOption(values, themeName) {
    const t = resolve(themeName);
    const v = list(values, MAX_POINTS).map(value);
    if (v.filter(x => x !== null).length < 2) return null;
    return {backgroundColor: "transparent", animation: false, grid: {left: 1, right: 1, top: 2, bottom: 2},
      xAxis: {type: "category", show: false, data: v.map((_, i) => i + 1)},
      yAxis: {type: "value", show: false, scale: true},
      tooltip: Object.assign(tooltipBox(t), {trigger: "axis",
        formatter: ps => `${esc(ps[0].axisValue)}: ${esc(ps[0].value)}`}),
      series: [{type: "line", data: v, showSymbol: false, lineStyle: {width: 1.5, color: t.dot},
        areaStyle: {color: t.dot, opacity: 0.12}}]};
  }

  function theme(name) {
    return Object.assign({}, THEMES[name] || THEMES.dark);
  }

  function resolve(themeName) {
    return typeof themeName === "object" && themeName ? themeName : theme(themeName);
  }

  function optionFor(panel, themeName) {
    if (!panel || typeof panel !== "object") return null;
    const t = resolve(themeName);
    if (panel.kind === "two-axis") return twoAxisOption(panel, t);
    if (panel.kind === "series" || panel.kind === "bar") return seriesOption(panel, t, panel.kind);
    return null;
  }

  function chartable(panel) {
    return optionFor(panel, "dark") !== null;
  }

  // Server-side render (Node): SVG markup, or null when the panel cannot be drawn. dispose() also
  // releases ECharts' timer, which otherwise keeps a Node process alive.
  function renderSVG(echarts, panel, opts) {
    const o = opts || {};
    const option = optionFor(panel, o.theme || "print");
    if (!option) return null;
    const chart = echarts.init(null, null, {renderer: "svg", ssr: true, width: o.width || 900, height: o.height || 540});
    try {
      chart.setOption(option);
      return chart.renderToSVGString();
    } finally {
      chart.dispose();
    }
  }

  // Browser: the live page palette wins over the built-in dark theme
  function themeFromCSS(style) {
    const t = theme("dark");
    const pick = (key, cssVar) => {
      const v = style.getPropertyValue(cssVar).trim();
      if (v) t[key] = v;
    };
    pick("text", "--text"); pick("muted", "--muted"); pick("grid", "--border"); pick("panel", "--panel");
    pick("dot", "--live"); pick("home", "--fail"); pick("edge", "--dim"); pick("font", "--sans");
    return t;
  }

  // Browser: draw `panel` into `el`. onOpen(slug) runs when a node is clicked.
  function mount(echarts, el, panel, opts) {
    const o = opts || {};
    const option = o.sparkline ? sparklineOption(panel, o.theme) : optionFor(panel, o.theme);
    if (!option) return null;
    const chart = echarts.init(el, null, {renderer: o.renderer || "svg"});
    chart.setOption(option);
    if (o.onOpen) {
      chart.on("click", p => {
        if (p.data && p.data.slug) o.onOpen(p.data.slug);
      });
    }
    return chart;
  }

  // Browser: the placeholder a view writes into its HTML; hydrate() draws it. "" when there is
  // nothing to draw, so a view can concatenate it unconditionally.
  function placeholder(panel, opts) {
    const o = opts || {};
    if (o.sparkline ? !sparklineOption(panel, "dark") : !chartable(panel)) return "";
    const size = /^[a-z-]{1,20}$/.test(o.size || "") ? ` okc-${o.size}` : "";
    const cls = (o.sparkline ? "okc-chart okc-trend" : "okc-chart") + size;
    return `<div class="${cls}"${o.sparkline ? ' data-sparkline="1"' : ""} data-panel="${esc(JSON.stringify(panel))}"></div>`;
  }

  // Browser: draw every placeholder under `root` not drawn yet. Returns the new chart instances.
  function hydrate(echarts, root, opts) {
    const o = opts || {};
    const charts = [];
    for (const el of root.querySelectorAll(".okc-chart:not([data-okc-done])")) {
      el.setAttribute("data-okc-done", "1");
      let panel = null;
      try {
        panel = JSON.parse(el.getAttribute("data-panel") || "null");
      } catch (e) {
        panel = null;
      }
      const sparkline = el.getAttribute("data-sparkline") === "1";
      const chart = mount(echarts, el, panel, {theme: o.theme, sparkline, onOpen: sparkline ? null : o.onOpen});
      if (chart) charts.push(chart);
      else el.setAttribute("hidden", "");
    }
    return charts;
  }

  // A table-cell trend line: a tiny static SVG (one ECharts instance per row would be heavy). Values
  // are numbers only after normalization, so nothing agent-written reaches the markup.
  function sparkSVG(values, opts) {
    const o = opts || {};
    const v = list(values, MAX_POINTS).map(value).filter(x => x !== null);
    if (v.length < 2) return "";
    const w = o.width || 72, h = o.height || 16, pad = 2;
    let lo = Math.min(...v), hi = Math.max(...v);
    if (hi - lo < 0.2) {
      const mid = (hi + lo) / 2;
      lo = mid - 0.1;
      hi = mid + 0.1;
    }
    const px = i => pad + (i * (w - 2 * pad)) / (v.length - 1);
    const py = x => h - pad - ((x - lo) * (h - 2 * pad)) / (hi - lo);
    const pts = v.map((x, i) => `${px(i).toFixed(1)},${py(x).toFixed(1)}`).join(" ");
    const last = v.length - 1;
    const color = esc(o.color || "currentColor");
    return `<svg class="okc-spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">` +
      `<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="1.5" stroke-linejoin="round"/>` +
      `<circle cx="${px(last).toFixed(1)}" cy="${py(v[last]).toFixed(1)}" r="2" fill="${color}"/></svg>`;
  }

  return {THEMES, theme, themeFromCSS, esc, normalizeTwoAxis, normalizeSeries, optionFor, chartable,
    sparklineOption, renderSVG, mount, placeholder, hydrate, sparkSVG};
});
