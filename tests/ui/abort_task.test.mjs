// Abort acts on the run that is live now, and asks first. A held task leaves Up
// next, and an open detail pane shows the hold, so that Ready and Save release it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(here, "../../src/nightshift/assets/ui/app.js"), "utf8");
function grab(head) {
  const start = src.indexOf(head);
  assert.ok(start !== -1, `${head} not found in app.js`);
  return src.slice(start, src.indexOf("\n}\n", start) + 3);
}

async function abort(tasks, { yes = true, reply = { ok: true, data: {} } } = {}) {
  const state = {
    activePlaylist: null, view: "detail", detailScreenTask: "work",
    player: {
      running_playlist: null, now_playing: "work", run_id: "r1",
      running: [{ task: "work", run_id: "r1" }, { task: "audit", run_id: "r2" }],
    },
  };
  const sent = [], alerts = [];
  const nop = async () => {};
  const fn = new Function(
    "state", "confirm", "alert", "sendJSON", "loadBlocked", "refreshQueues",
    "applyFocusedState", "loadRuns", "loadQueue", "renderDetailScreen",
    `${grab("function runningHere(")}${grab("function runningTasks(")}`
    + `${grab("async function abortTasks(")}return abortTasks;`,
  )(state, () => yes, (m) => alerts.push(m),
    async (url, method) => { sent.push(`${method} ${url}`); return reply; },
    nop, nop, nop, nop, nop, nop);
  await fn(tasks);
  return { sent, alerts };
}

{
  const { sent } = await abort(["work"]);
  assert.deepEqual(sent, ["POST /api/runs/r1/abort"]);
}
{
  const { sent } = await abort(["audit", "idle"]);
  assert.deepEqual(sent, ["POST /api/runs/r2/abort"], "only running tasks");
}
assert.deepEqual((await abort(["work"], { yes: false })).sent, []);
assert.deepEqual((await abort(["idle"])).sent, []);
{
  const { alerts } = await abort(["work"], { reply: { ok: false, data: { error: "too late" } } });
  assert.deepEqual(alerts, ["work: too late"]);
}
console.log("ok abort_task");

// A task that a worker picks up while the page is open must become abortable,
// without rebuilding a pane that shows another task.
async function live(detailScreenTask, running) {
  const state = {
    activePlaylist: null, view: "detail", detailScreenTask,
    player: { state: "idle", now_playing: null, running_playlist: null, running: [] },
    players: { main: {
      state: "playing", now_playing: running, running_playlist: null,
      running: [{ task: running, run_id: "r9" }],
    } },
  };
  let rebuilt = 0;
  const fn = new Function(
    "state", "refreshQueues", "focusedQueueKey", "updatePlayerState", "renderDetailScreen",
    `${grab("function runningHere(")}${grab("function runningTasks(")}${grab("function isRunning(")}`
    + `${grab("async function refreshPlayer(")}return refreshPlayer;`,
  )(state, async () => {}, () => "main",
    (p, { detail }) => { assert.equal(detail, false); state.player = p; }, () => { rebuilt += 1; });
  await fn();
  await fn();
  return { rebuilt, now: state.player.now_playing };
}
assert.deepEqual(await live("work", "work"), { rebuilt: 1, now: "work" });
assert.deepEqual(await live("draft", "work"), { rebuilt: 0, now: "work" });
console.log("ok abort_task live");

async function hold(blockedTasks, open = "work") {
  const state = {
    view: "detail", detailScreenTask: open, blockedTasks,
    detailDraft: { title: "edited", blocked: false, blockedInitial: false },
  };
  const fn = new Function("state", "loadBlocked", "renderDetailScreen",
    `${grab("async function holdDetailDraft(")}return holdDetailDraft;`)(state, async () => {}, () => {});
  await fn("work");
  return state.detailDraft;
}
const held = { work: { state: "blocked" } };
assert.deepEqual(await hold(held), { title: "edited", blocked: true, blockedInitial: true });
assert.equal((await hold({})).blocked, false, "it just finished");
assert.equal((await hold(held, "other")).blocked, false, "another task's pane");

{
  const upNext = new Function("state", "isRunning", "playPriorityAllows",
    `${grab("function upNextItems(")}return upNextItems;`)(
    { queue: [{ task: "work" }, { task: "failed" }, { task: "next" }],
      blockedTasks: { ...held, failed: { state: "failed" } } }, () => false, () => true);
  assert.deepEqual(upNext().map((i) => i.task), ["failed", "next"], "Play releases failed tasks");
}
console.log("ok abort_task holds");
