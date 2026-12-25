/* verify-vendor.js must reject a tampered, missing or unlisted vendored file (okengine#1151). */
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const crypto = require("node:crypto");
const {check} = require(path.join(__dirname, "..", "verify-vendor.js"));

function fixture(files, manifestFiles) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "okcharts-vendor-"));
  fs.mkdirSync(path.join(dir, "vendor"));
  for (const [rel, body] of Object.entries(files)) fs.writeFileSync(path.join(dir, rel), body);
  fs.writeFileSync(path.join(dir, "VENDOR.json"), JSON.stringify({files: manifestFiles}));
  return dir;
}
const sha = s => crypto.createHash("sha256").update(s).digest("hex");

test("the checked-in vendored bundle matches its recorded sha256", () => {
  assert.deepEqual(check(path.join(__dirname, "..")), []);
});

test("an intact file passes", () => {
  assert.deepEqual(check(fixture({"vendor/lib.js": "ok"}, {"vendor/lib.js": {sha256: sha("ok")}})), []);
});

test("a modified file is rejected with both hashes", () => {
  const [p] = check(fixture({"vendor/lib.js": "tampered"}, {"vendor/lib.js": {sha256: sha("ok")}}));
  assert.match(p, /^vendor\/lib\.js: sha256 [0-9a-f]{64}, recorded [0-9a-f]{64}$/);
});

test("a missing file and an empty manifest are rejected", () => {
  assert.deepEqual(check(fixture({}, {"vendor/lib.js": {sha256: sha("ok")}})), ["vendor/lib.js: missing"]);
  assert.deepEqual(check(fixture({}, {})), ["VENDOR.json lists no files"]);
  const dir = fixture({}, {});
  fs.writeFileSync(path.join(dir, "VENDOR.json"), "{}");
  assert.deepEqual(check(dir), ["VENDOR.json lists no files"]);
});
