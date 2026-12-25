// Headless test for the FINDINGS section of Up Next (findings.js), and for the
// Stats page keeping Janitor runs apart from task runs (analytics.js).
//
// Loads the REAL findings.js against a minimal DOM shim and stubbed app globals.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import assert from "node:assert/strict";

const here = dirname(fileURLToPath(import.meta.url));
const ui = (name) => readFileSync(resolve(here, "../../src/nightshift/assets/ui", name), "utf8");

class Node {
  constructor(tag = "div") {
    Object.assign(this, { tag, children: [], dataset: {}, style: {}, attrs: {}, hidden: false });
    this.textContent = "";
    const classes = new Set();
    this.classList = {
      add: (...cs) => cs.forEach((c) => classes.add(c)),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      contains: (c) => classes.has(c),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
    };
  }
  set innerHTML(v) { this.children = []; }
  append(...kids) { this.children.push(...kids); }
  appendChild(kid) { this.children.push(kid); return kid; }
  get firstChild() { return this.children[0] || null; }
  removeChild(kid) { this.children = this.children.filter((c) => c !== kid); }
  addEventListener() {}
  setAttribute(k, v) { this.attrs[k] = v; }
}
const textOf = (n) => [n.textContent, ...n.children.map(textOf)].join(" ");

const finding = (name, more = {}) => ({
  name, title: `Title ${name}`, locations: ["src/a.py:1"], found_by: "r", needs_decision: false, new: false, ...more,
});

// The section, holding `names`; `answer` is what every request returns.
function harness(names, { answer = { ok: true, data: {} }, yes = true, store = {}, pages = {} } = {}) {
  const els = {};
  const $ = (id) => (els[id] ??= new Node());
  const state = {
    view: "queue", activePlaylist: null, queue: [], sortMode: "manual",
    selectedTask: "t", selectedTasks: new Set(["t"]), selectedFindings: new Set(),
    findings: { findings: names.map((n) => finding(n)), on: true, timing: null, auto_promote: false, last_run: null },
  };
  const calls = [], asked = [], alerts = [];
  const globals = {
    $, state,
    document: { createElement: (t) => new Node(t), querySelectorAll: () => [] },
    localStorage: { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = v; } },
    ELLIPSIS_GLYPH: "…",
    renderList: (_id, fn) => fn(),
    renderQueue: () => api.renderFindings(),
    loadQueue: async () => {},
    formatWhen: () => "2h ago",
    formatSlot: () => "Fri 09:00",
    scheduleState: (t) => [t.text || "Active", !!t.attention],
    sendJSON: async (...a) => { calls.push(a); return answer; },
    confirm: (q) => { asked.push(q); return yes; },
    alert: (m) => alerts.push(m),
    getJSON: async (url) => pages[url],
    activatePlaylist: async (name, view) => { state.activePlaylist = name; state.view = view; },
    openTaskDetail: async () => { state.view = "detail"; state.detailReturn = "now"; },
    expando: () => { const panel = new Node(); return { panel, body: panel }; },
    openActionMenu: (_a, entries) => { state.menu = entries; },
    labeledSegment: (_l, _a, _k, redraw, options) =>
      Object.assign(new Node(), { pick: (t) => { options.find(([x]) => x === t)[2](true); redraw(); } }),
    metaGrid: (pairs) => Object.assign(new Node(), { textContent: pairs.flat().join(" ") }),
  };
  const api = new Function(...Object.keys(globals), "dragTask", `${ui("findings.js")}
    return { namedQueue, renderFindings, syncFold, toggleFold, selectFinding, findingTargets, findingsKeydown,
      findingsEmptyText, promoteFindings, removeFindings, reorderFindings, dropBefore, janitorRunPanel, openTaskIn, openFindingMenu, decisionField };`)(...Object.values(globals), null);
  return { $, state, api, calls, asked, alerts, store };
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("the section is hidden only when the Janitor is off and nothing waits", () => {
  const h = harness([]);
  h.api.renderFindings();
  assert.equal(h.$("findings-section").hidden, false);
  h.state.findings.on = false;
  h.api.renderFindings();
  assert.equal(h.$("findings-section").hidden, true);
  h.state.findings.findings = [finding("a")];
  h.api.renderFindings();
  assert.equal(h.$("findings-section").hidden, false);
});

test("rows show New and Needs decision", () => {
  const h = harness([]);
  h.state.findings.findings = [finding("a", { new: true, needs_decision: true }), finding("b")];
  h.api.renderFindings();
  const [a, b] = h.$("findings").children.map(textOf);
  assert.match(a, /New/);
  assert.match(a, /Needs decision/);
  assert.doesNotMatch(b, /New|Needs decision/);
  assert.equal(h.$("findings-count").textContent, "(2)");
});

test("the row menu marks the selected open questions as decided", async () => {
  const h = harness(["a", "b"]);
  h.state.findings.findings.push(finding("c", { needs_decision: true }));
  const labels = () => h.state.menu.map(([label]) => label);
  h.api.selectFinding("a");
  h.api.openFindingMenu({}, h.state.findings.findings[0]);
  assert.deepEqual(labels(), ["Open", "Promote", "Remove"]);
  h.api.selectFinding("c", { extend: true });
  h.api.openFindingMenu({}, h.state.findings.findings[2]);
  await h.state.menu.find(([label]) => label === "Mark as decided")[1]();
  assert.deepEqual(h.calls, [["/api/findings/c?queue=", "PUT", { needs_decision: false }]]);
});

test("the finding page's Decision control can be set and unset", () => {
  const seen = [];
  const field = harness([]).api.decisionField((v) => seen.push(v));
  assert.match(textOf(field), /promoted disabled/);
  field.children[0].pick("Decided");
  assert.match(textOf(field), /ready to run/);
  field.children[0].pick("Needs decision");
  assert.deepEqual(seen, [false, true]);
});

test("the buttons act on the selection, or on everything", () => {
  const h = harness(["a", "b", "c"]);
  h.api.renderFindings();
  assert.equal(h.$("findings-promote").textContent, "Promote all");
  assert.equal(h.$("findings-remove").textContent, "Clear all");
  assert.deepEqual(h.api.findingTargets(), ["a", "b", "c"]);
  h.api.selectFinding("c");
  h.api.selectFinding("a", { extend: true });
  assert.equal(h.$("findings-promote").textContent, "Promote (2)");
  assert.equal(h.$("findings-remove").textContent, "Remove (2)");
  assert.deepEqual(h.api.findingTargets(), ["a", "c"], "in list order, not click order");
});

test("selecting a finding clears the task selection", () => {
  const h = harness(["a"]);
  h.api.selectFinding("a");
  assert.equal(h.state.selectedTasks.size, 0);
  assert.equal(h.state.selectedTask, null);
});

test("folding is remembered and drops the selection", () => {
  const h = harness(["a"]);
  h.api.selectFinding("a");
  h.api.toggleFold("findings");
  assert.equal(h.$("findings-list").hidden, true);
  assert.equal(h.$("findings-fold").attrs["aria-expanded"], "false");
  assert.equal(h.state.selectedFindings.size, 0);
  const next = harness(["a"], { store: h.store });
  next.api.syncFold("findings");
  next.api.syncFold("next");
  assert.equal(next.$("findings-list").hidden, true);
  assert.equal(next.$("queue-list").hidden, false, "the sections fold separately");
});

test("Delete asks, then removes the selection from this queue", async () => {
  const h = harness(["a", "b"]);
  h.api.selectFinding("b");
  assert.equal(h.api.findingsKeydown({ key: "Delete", preventDefault() {} }), true);
  await null;
  assert.match(h.asked[0], /this finding.*will not report it again/);
  assert.deepEqual(h.calls, [["/api/findings/remove?queue=", "POST", { names: ["b"] }]]);
});

test("a declined removal sends nothing", async () => {
  const h = harness(["a", "b"], { yes: false });
  assert.equal(await h.api.removeFindings(["a", "b"]), false);
  assert.match(h.asked[0], /these 2 findings/);
  assert.equal(h.calls.length, 0);
});

test("requests name the playlist", async () => {
  const h = harness(["a"]);
  h.state.activePlaylist = "a b";
  await h.api.promoteFindings(["a"], { before: "t" });
  assert.deepEqual(h.calls, [["/api/findings/promote?queue=a%20b", "POST", { names: ["a"], before: "t" }]]);
});

test("a refused promotion shows the reason", async () => {
  const h = harness(["a"], { answer: { ok: false, data: { error: "name taken" } } });
  assert.equal(await h.api.promoteFindings(["a"]), false);
  assert.deepEqual(h.alerts, ["name taken"]);
});

test("a drop goes before the row, or before the one after it", () => {
  const { dropBefore } = harness([]).api;
  assert.equal(dropBefore(["a", "b"], { name: "a", after: false }), "a");
  assert.equal(dropBefore(["a", "b"], { name: "a", after: true }), "b");
  assert.equal(dropBefore(["a", "b"], { name: "b", after: true }), null);
  assert.equal(dropBefore(["a", "b"], null), null);
});

test("reordering keeps the moved findings in list order", async () => {
  const h = harness(["a", "b", "c", "d"]);
  await h.api.reorderFindings(["d", "b"], "a");
  assert.deepEqual(h.calls[0][2], { names: ["b", "d", "a", "c"] });
  await h.api.reorderFindings(["b"], null);
  assert.deepEqual(h.calls[1][2], { names: ["d", "a", "c", "b"] });
});

test("an empty section says what happened and what is next", () => {
  const { findingsEmptyText } = harness([]).api;
  const timing = { active: true, next: ["x"], timezone: "UTC" };
  const last = { rows: [{ name: "billing" }], survey: false, at: "x" };
  assert.equal(findingsEmptyText({ last_run: null, timing, auto_promote: false }),
    "No run has reported yet. Next run Fri 09:00.");
  assert.equal(findingsEmptyText({ last_run: last, timing, auto_promote: true }),
    "No findings waiting. The last run reviewed billing (2h ago). Next run Fri 09:00. "
    + "Auto-promote is on, so findings go straight to UP NEXT.");
  assert.match(findingsEmptyText({
    last_run: last, timing: { ...timing, text: "Paused: last run failed", attention: true }, auto_promote: false,
  }), /Paused: last run failed\.$/);
});

test("a run in History shows its rows and the findings that still exist", async () => {
  const h = harness([], { pages: {
    "/api/findings?queue=side": { findings: [finding("a", { found_by: "run-1" }), finding("b", { found_by: "run-2" })] },
    "/api/queue?queue=side": [{ task: "c", title: "Title c", found_by: "run-1" }, { task: "d", title: "Title d" }],
  } });
  const panel = async (workflow) => {
    const p = h.api.janitorRunPanel({ playlist: "side" }, { task: "run-1", workflow });
    await new Promise((r) => setTimeout(r, 0));
    return p;
  };
  const p = await panel({ rows: [{ kind: "area", name: "src/a" }] });
  assert.match(textOf(p), /Reviewed src\/a \(area\)/);
  assert.deepEqual(p.children.filter((c) => c.tag === "button").map((c) => c.textContent),
    ["Title a", "Title c (promoted)"]);
  assert.match(textOf(await panel({ rows: [], survey: true })), /Survey of the repository/);
});

test("Stats counts Janitor runs apart from tasks", async () => {
  const document = { createElement: (t) => new Node(t), createElementNS: (_n, t) => new Node(t) };
  const window = {};
  new Function("window", "document", ui("analytics.js"))(window, document);
  const started = Date.now() - 3600000;
  const run = (task, schedule, landed) => ({
    task, schedule, landed, queue: "q", model: "m", backend: "nightshift", worker_id: "w", status: "completed",
    turns: 1, input_tokens: 1, output_tokens: 1, cost_usd: 1, failure_kind: null,
    started_at: new Date(started).toISOString(), finished_at: new Date(started + 60000).toISOString(),
  });
  const page = async (runs) => {
    const box = new Node();
    window.Analytics.render(box, { fetchRuns: async () => runs });
    await new Promise((r) => setTimeout(r, 0));
    return textOf(box);
  };
  const both = await page([run("a", null, true), run("_janitor-run-1", "_janitor", false)]);
  assert.match(both, /Janitor\s+Runs\s+1 reviews of the repository/);
  const tasksOnly = await page([run("a", null, true)]);
  assert.doesNotMatch(tasksOnly, /Janitor/);
  // Everything but the card reads the same without the Janitor's run.
  const words = (text) => text.replace(/Janitor\s+Runs.*panels above\./, "").replace(/\s+/g, " ");
  assert.equal(words(both), words(tasksOnly));
});

test("Run now says what an open run is doing, and is hidden without a Janitor", () => {
  const { api, state, $ } = harness(["a"]);
  const shown = (timing) => {
    state.findings.timing = timing;
    api.renderFindings();
    const b = $("findings-run");
    return [b.hidden, b.disabled, b.textContent];
  };
  assert.deepEqual(shown(null).slice(0, 1), [true]);
  assert.deepEqual(shown({ open_run: null }), [false, false, "Run now"]);
  assert.deepEqual(shown({ open_run: { waiting: "running" } }), [false, true, "Running…"]);
  assert.deepEqual(shown({ open_run: { waiting: "next in line" } }), [false, true, "Run queued"]);
  assert.deepEqual(shown({ open_run: { failed: true } }), [false, false, "Run now"]);
});

test("a task opened by a link goes back to the page the link was on", async () => {
  const { api, state } = harness([]);
  for (const queue of [null, "other"]) { // the queue in view, and one that needs switching to
    Object.assign(state, { view: "playlist-info", activePlaylist: null });
    await api.openTaskIn("t", queue);
    assert.equal(state.detailReturn, "playlist-info");
  }
  // From a run's page: where that page would have gone back to.
  Object.assign(state, { view: "detail", detailReturn: "history" });
  await api.openTaskIn("t", state.activePlaylist);
  assert.equal(state.detailReturn, "history");
});

for (const [name, fn] of tests) {
  await fn();
  console.log(`ok - ${name}`);
}
console.log(`\n${tests.length} passing`);
