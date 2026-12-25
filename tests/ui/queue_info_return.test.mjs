// The info page returns to the page that opened it (app.js + index.html).
// Run: node --test tests/ui/

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import test from "node:test";
import assert from "node:assert/strict";

const ui = resolve(dirname(fileURLToPath(import.meta.url)), "../../src/nightshift/assets/ui");
const src = readFileSync(resolve(ui, "app.js"), "utf8");
const html = readFileSync(resolve(ui, "index.html"), "utf8");
const start = src.indexOf("function openPlaylistInfo(name) {");
const end = src.indexOf("function renderPlaylistInfo() {");
assert.ok(start !== -1 && end > start, "info page functions not found in app.js");

function harness(view) {
  const state = { view };
  const loads = [];
  const api = new Function("state", "setView", "loadQueue",
    `${src.slice(start, end)} return { openPlaylistInfo, closePlaylistInfo };`)(
    state, (v) => { state.view = v; }, () => loads.push(state.view));
  return { state, loads, ...api };
}

test("back returns to whichever page opened the info page", () => {
  for (const view of ["queue", "playlists"]) {
    const h = harness(view);
    h.openPlaylistInfo("nightly");
    assert.equal(h.state.view, "playlist-info");
    h.openPlaylistInfo("nightly"); // reopened in place: the origin is kept
    h.closePlaylistInfo();
    assert.equal(h.state.view, view);
    assert.deepEqual(h.loads, view === "queue" ? ["queue"] : []);
  }
});

test("Up Next has the info button beside Play and + Add", () => {
  const at = (id) => html.indexOf(`id="${id}"`);
  assert.ok(at("queue-playlist") < at("queue-info"));
  assert.ok(at("queue-info") < at("queue-play") && at("queue-play") < at("btn-add-menu"));
});
