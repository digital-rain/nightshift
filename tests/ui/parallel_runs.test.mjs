// Two runs in one queue: a scheduled run goes on beside an ordinary task.
// Both must count as running, or the second looks queued and can be edited.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(here, "../../src/nightshift/assets/ui/app.js"), "utf8");

function grab(name) {
  const start = src.indexOf(`function ${name}(`);
  assert.ok(start !== -1, `${name} not found in app.js`);
  return src.slice(start, src.indexOf("\n}\n", start) + 3);
}

const names = ["runningHere", "runningTasks", "isRunning", "runIdFor", "upNextItems"];
function load(state) {
  return new Function(
    "state", "playPriorityAllows",
    `${names.map(grab).join("\n")}\nreturn { ${names.join(", ")} };`,
  )(state, () => true);
}

const player = {
  now_playing: "work", run_id: "r1", running_playlist: null,
  running: [{ task: "work", run_id: "r1" }, { task: "audit", run_id: "r2" }],
};
const queue = [{ task: "work" }, { task: "audit" }, { task: "next" }];

{
  const ui = load({ player, queue, activePlaylist: null });
  assert.ok(ui.isRunning("work") && ui.isRunning("audit") && !ui.isRunning("next"));
  assert.equal(ui.runIdFor("audit"), "r2");
  assert.deepEqual(ui.upNextItems().map((i) => i.task), ["next"]);
}
{
  const ui = load({ player, queue, activePlaylist: "other" });
  assert.equal(ui.isRunning("work"), false, "same name, another queue");
}
{
  const ui = load({ player: { ...player, running: undefined }, queue, activePlaylist: null });
  assert.equal(ui.runIdFor("work"), "r1");
}
console.log("ok parallel_runs");
