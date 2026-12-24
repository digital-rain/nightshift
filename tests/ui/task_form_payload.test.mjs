// Headless test for what the task form sends on Create and Save (app.js).
//
// Every setting the form shows must be in the payload, and every payload key
// must be a field the server's request model declares: the server ignores
// unknown keys without an error, which is how New Task lost the operator's
// model, PR and status choices.
//
// Run: node --test tests/ui/ (or `node tests/ui/task_form_payload.test.mjs`).

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import assert from "node:assert/strict";

const here = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(resolve(here, "../../src/nightshift", p), "utf8");
const src = read("assets/ui/app.js");
const api = read("manager/api_operator.py");
const schedulesSrc = read("assets/ui/schedules.js");

const start = src.indexOf("async function saveDetail(");
const end = src.indexOf("// ----- full-area detail pane");
assert.ok(start !== -1 && end > start, "sentinels not found in app.js");

function modelFields(name) {
  const body = api.split(`class ${name}(BaseModel):`)[1].split("\nclass ")[0];
  return new Set([...body.matchAll(/^    (\w+): /gm)].map((m) => m[1]));
}

const sent = [];
const factory = new Function(
  "sendJSON", "queueParam", "docsToPayload", "loadQueue", "closeDetailScreen", "loadBlocked", "state",
  `${schedulesSrc}\n${src.slice(start, end)}\n return { saveDetail, createDetail };`,
);
const { saveDetail, createDetail } = factory(
  async (url, method, payload) => { sent.push(payload); return { ok: true, data: { task: "t" } }; },
  () => "", (d) => d, async () => {}, () => {}, async () => {}, {},
);

const draft = {
  title: "T", body: "b", original_brief: "o", notes: "n", enhance: true,
  disabled: true, quarantined: true, failed: true, completed: true,
  evergreen: true, automerge: true, draft: true, split: true,
  model: "m", priority: 2, repo: "r", loop: true, loop_max_iterations: 4,
  workflow: "w", planner_model: "p", docs: ["d.md"],
};
const settings = [
  "notes", "disabled", "quarantined", "failed", "completed", "evergreen",
  "automerge", "draft", "split", "model", "priority", "repo", "loop",
  "loop_max_iterations", "workflow", "planner_model", "docs",
];

await createDetail(draft, null);
await saveDetail({ task: "t", frontmatter_raw: {} }, draft, null);

for (const [i, model] of ["TaskCreate", "TaskUpdate"].entries()) {
  const payload = sent[i];
  const fields = modelFields(model);
  for (const key of settings) assert.deepEqual(payload[key], draft[key], `${model}: ${key}`);
  for (const key of Object.keys(payload)) assert.ok(fields.has(key), `${model} ignores ${key}`);
}

// ---- Repeat decides whether a task or a schedule is saved -------------------

const plain = { ...draft, workflow: "", loop: false, split: false, evergreen: false };
const at = (over) => ({
  mode: "at", count: 1, unit: "d", time: "17:00", days: ["wed", "mon"],
  month_day: null, timezone: "Pacific/Guam", no_change: "success", ...over,
});
for (const [repeat, rule] of [
  [at({ mode: "every", count: 6, unit: "h" }), "every 6h"],
  [at({}), "mon,wed at 17:00"],
  [at({ days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] }), "daily at 17:00"],
  [at({ month_day: 3, time: "14:00" }), "monthly on 3 at 14:00"],
]) {
  sent.length = 0;
  await createDetail({ ...plain, repeat }, null);
  assert.equal(sent[0].schedule, rule);
  assert.equal(sent[0].timezone, "Pacific/Guam");
  for (const key of Object.keys(sent[0])) assert.ok(modelFields("TaskCreate").has(key), key);
}

const never = { ...plain, repeat: at({ mode: "never" }) };
sent.length = 0;
await saveDetail({ task: "t", frontmatter_raw: {} }, never, null);
assert.ok(!("schedule" in sent[0]), "an ordinary save must not mention a schedule");
await saveDetail({ task: null, frontmatter_raw: {} }, never, null, "t");
assert.equal(sent[1].schedule, null, "Never on a schedule turns it into a task");

sent.length = 0;
const err = {};
assert.equal(await createDetail({ ...plain, loop: true, repeat: at({}) }, err), false);
assert.equal(err.textContent, "Repeat can't be combined with Loop");
assert.equal(sent.length, 0);

console.log("task_form_payload: ok");
