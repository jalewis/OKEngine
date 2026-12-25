#!/usr/bin/env node
/* Fails when a vendored file no longer matches the sha256 recorded in VENDOR.json (okengine#1151):
 * a hand-edited or swapped bundle must not reach the browser or the PDF renderer unnoticed. */
"use strict";
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

function check(root) {
  const manifest = JSON.parse(fs.readFileSync(path.join(root, "VENDOR.json"), "utf8"));
  const problems = [];
  const entries = Object.entries(manifest.files || {});
  if (!entries.length) problems.push("VENDOR.json lists no files");
  for (const [rel, meta] of entries) {
    const file = path.join(root, rel);
    if (!fs.existsSync(file)) {
      problems.push(`${rel}: missing`);
      continue;
    }
    const got = crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");
    if (got !== meta.sha256) problems.push(`${rel}: sha256 ${got}, recorded ${meta.sha256}`);
  }
  return problems;
}

/* node:coverage disable */
if (require.main === module) {
  const problems = check(__dirname);
  for (const p of problems) console.error("FAIL " + p);
  if (problems.length) process.exit(1);
  console.log("vendored files match VENDOR.json");
}
/* node:coverage enable */

module.exports = {check};
