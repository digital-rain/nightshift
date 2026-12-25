// The Expired status: what a brief shows, and how Ready clears it (app.js).
// Run: node --test tests/ui/

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import test from "node:test";
import assert from "node:assert/strict";

const ui = resolve(dirname(fileURLToPath(import.meta.url)), "../../src/nightshift/assets/ui");
const src = readFileSync(resolve(ui, "app.js"), "utf8");

function slice(start, end) {
  const from = src.indexOf(start);
  const to = src.indexOf(end, from);
  assert.ok(from !== -1 && to !== -1, `not found in app.js: ${start}`);
  return src.slice(from, to);
}

const info = { task: "a", reason: "the worker restarted", waiting_on: ["the queue is paused"] };

test("an expired brief shows Expired until it is set to Ready", () => {
  const state = { expiredTasks: { a: info } };
  const { statusFromRun, expiredLines } = new Function("state",
    `${slice("function statusFromRun(", "// Workers page dismiss")}
     return { statusFromRun, expiredLines };`)(state);
  const rec = { status: "expired" };
  assert.equal(statusFromRun("a", rec), "expired");
  assert.match(expiredLines(info).join(" "), /restarted.*Waiting to retry: the queue is paused/);
  state.expiredTasks = {};
  assert.equal(statusFromRun("a", rec), "pending");
  assert.equal(statusFromRun("a", { status: "blocked" }), "blocked");
  assert.equal(statusFromRun("a", null), "pending");
});

test("the status control selects Expired, and Ready replaces it", () => {
  const statusOptions = new Function("isRepeating",
    `${slice("function statusOptions(", "function labeledSegment(")} return statusOptions;`)(() => false);
  const draft = { expired: true };
  const on = () => statusOptions(draft).filter(([, isOn]) => isOn()).map(([label]) => label);
  const pick = (label) => statusOptions(draft).find(([l]) => l === label)[2](true);
  assert.deepEqual(on(), ["Expired"]);
  pick("Ready");
  assert.deepEqual(on(), ["Ready"]);
  pick("Expired"); // set by the manager only
  assert.deepEqual(on(), ["Ready"]);
  Object.assign(draft, { expired: true, disabled: true });
  assert.deepEqual(on(), ["Disabled"]);
});

async function save(draft, resetStatus = 200) {
  const calls = [];
  const noop = async () => {};
  let closed = false;
  const saveDetail = new Function(
    "sendJSON", "queueParam", "docsToPayload", "loadQueue", "closeDetailScreen", "loadBlocked",
    "isRepeating",
    `${slice("async function saveDetail(", "// Create a new task from")} return saveDetail;`,
  )(async (url) => {
    calls.push(url);
    const status = url.includes("/reset") ? resetStatus : 200;
    return { ok: status === 200, status, data: {} };
  }, () => "?queue=q", (d) => d, noop, () => { closed = true; }, noop, () => false);
  await saveDetail({ task: "a" }, { title: "T", ...draft }, {});
  return { released: calls.includes("/api/tasks/a/reset?queue=q"), closed };
}

test("saving releases the expiry only when the status was changed", async () => {
  assert.equal((await save({ expiredInitial: true, expired: true })).released, false);
  assert.deepEqual(await save({ expiredInitial: true, expired: false }), { released: true, closed: true });
});

test("a brief that was picked up meanwhile still saves", async () => {
  assert.equal((await save({ expiredInitial: true, expired: false }, 404)).closed, true);
  assert.equal((await save({ blockedInitial: true, blocked: false }, 404)).closed, false);
  assert.equal((await save({ expiredInitial: true, expired: false }, 500)).closed, false);
});
