#!/usr/bin/env node
/* render.js — server-side chart render for the PDF paths (okengine#1151).
 *
 *   echo '{"panel": {...}, "theme": "print", "width": 900, "height": 540}' | node render.js
 *
 * Writes the chart's SVG to stdout. Exit 0 = drawn; 2 = the panel cannot be drawn (wrong kind, no
 * usable data); 1 = bad input. The caller (okengine.chart_render) treats anything but 0 as "no chart".
 */
"use strict";
const path = require("path");

const LIMITS = {width: [200, 2400], height: [120, 1600]};

function size(v, key, fallback) {
  const n = Number(v);
  if (!Number.isFinite(n)) return fallback;
  return Math.round(Math.min(LIMITS[key][1], Math.max(LIMITS[key][0], n)));
}

function main(input, deps) {
  const d = deps || {};
  const charts = d.charts || require(path.join(__dirname, "okengine-charts.js"));
  const echarts = d.echarts || require(path.join(__dirname, "vendor", "echarts.min.js"));
  let req;
  try {
    req = JSON.parse(input);
  } catch (e) {
    return {code: 1, out: "", err: "input is not JSON"};
  }
  if (!req || typeof req !== "object" || !req.panel || typeof req.panel !== "object") {
    return {code: 1, out: "", err: "input needs a panel object"};
  }
  const svg = charts.renderSVG(echarts, req.panel, {theme: req.theme === "dark" ? "dark" : "print",
    width: size(req.width, "width", 900), height: size(req.height, "height", 540)});
  if (svg === null) return {code: 2, out: "", err: "panel cannot be drawn"};
  return {code: 0, out: svg, err: ""};
}

/* node:coverage disable */
if (require.main === module) {
  const chunks = [];
  process.stdin.on("data", c => chunks.push(c));
  process.stdin.on("end", () => {
    const r = main(Buffer.concat(chunks).toString("utf8"));
    if (r.err) process.stderr.write(r.err + "\n");
    process.stdout.write(r.out, () => process.exit(r.code));
  });
}
/* node:coverage enable */

module.exports = {main, size};
