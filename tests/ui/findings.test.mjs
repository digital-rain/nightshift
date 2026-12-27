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
  addEventListener(type, fn) { (this.on ??= {})[type] = fn; }
  setAttribute(k, v) { this.attrs[k] = v; }
}
const textOf = (n) => [n.textContent, ...n.children.map(textOf)].join(" ");

const finding = (name, more = {}) => ({
  name, title: `Title ${name}`, locations: ["src/a.py:1"], found_by: "r", needs_decision: false, new: false, ...more,
});

const reviewer = (id, more = {}) => ({ id, on: true, timing: null, auto_promote: false, last_run: null, ...more });

// The section, holding `names`; `answer` is what every request returns.
function harness(names, { answer = { ok: true, data: {} }, yes = true, store = {}, pages = {} } = {}) {
  const els = {};
  const $ = (id) => (els[id] ??= new Node());
  const state = {
    view: "queue", activePlaylist: null, queue: [], sortMode: "manual",
    selectedTask: "t", selectedTasks: new Set(["t"]), selectedFindings: new Set(),
    findings: { findings: names.map((n) => finding(n)), reviewers: [reviewer("_janitor")] },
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
    sendJanitor: async (r, ...a) => { calls.push([r.id, ...a]); },
    openJanitor: (r) => { state.opened = r.id; },
    labeledSegment: (_l, _a, _k, redraw, options) =>
      Object.assign(new Node(), { pick: (t) => { options.find(([x]) => x === t)[2](true); redraw(); } }),
    clearDetailState: () => {},
    setView: (view) => { state.view = view; },
    closeDetailScreen: () => { state.closed = true; },
    playlistInfoField: (_l, value, id) => Object.assign($(id), { value }),
    markdownField: (_l, value, id) => Object.assign($(id), { value }),
    metaGrid: (pairs) => Object.assign(new Node(), { textContent: pairs.flat().join(" ") }),
  };
  const api = new Function(...Object.keys(globals), "dragTask", `${ui("findings.js")}
    return { namedQueue, loadFindings, renderFindings, syncFold, toggleFold, selectFinding, findingTargets, findingsKeydown,
      findingsEmptyText, promoteFindings, promotable, wireFindings, removeFindings, reorderFindings, dropBefore, janitorRunPanel, openTaskIn, openFindingMenu, decisionField, openFinding, renderFindingDetail };`)(...Object.values(globals), null);
  return { $, state, api, calls, asked, alerts, store };
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("the section is hidden only when every reviewer is off and nothing waits", () => {
  const h = harness([]);
  h.api.renderFindings();
  assert.equal(h.$("findings-section").hidden, false);
  h.state.findings.reviewers = [reviewer("_janitor", { on: false }), reviewer("_quant")];
  h.api.renderFindings();
  assert.equal(h.$("findings-section").hidden, false);
  h.state.findings.reviewers[1].on = false;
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

test("a row that needs a decision shows the recommended one under its title", () => {
  const h = harness([]);
  h.state.findings.findings = [
    finding("a", { needs_decision: true, recommendation: "keep a." }),
    finding("b", { needs_decision: true, recommendation: null }),
    finding("c", { recommendation: "keep c." }),
  ];
  h.api.renderFindings();
  const lines = h.$("findings").children.map((li) =>
    li.children.find((c) => c.className === "q-main").children.map((c) => c.textContent));
  assert.deepEqual(lines, [
    ["Title a", "keep a.", "src/a.py:1"],
    ["Title b", "no recommendation", "src/a.py:1"],
    ["Title c", "src/a.py:1"],
  ]);
});

test("the row menu accepts the selected recommendations", async () => {
  const h = harness([]);
  h.state.findings.findings = [
    finding("a", { needs_decision: true, recommendation: "x" }),
    finding("b", { needs_decision: true, recommendation: null }),
    finding("c", { needs_decision: true, recommendation: "y" }),
  ];
  const labels = () => {
    h.api.openFindingMenu({}, h.state.findings.findings[0]);
    return h.state.menu.map(([label]) => label);
  };
  h.api.selectFinding("b");
  assert.deepEqual(labels(), ["Open", "Mark as decided", "Promote", "Remove"]);
  h.api.selectFinding("a");
  assert.deepEqual(labels(), ["Open", "Accept decision", "Accept and Promote", "Mark as decided", "Promote", "Remove"]);
  h.api.selectFinding("b", { extend: true });
  h.api.selectFinding("c", { extend: true });
  assert.equal(labels()[1], "Accept decision (2)");
  await h.state.menu[1][1]();
  assert.deepEqual(h.calls, ["a", "c"].map((n) =>
    [`/api/findings/${n}?queue=`, "PUT", { accept_decision: true }]));
  h.calls.length = 0;
  await h.state.menu.find(([label]) => label === "Accept and Promote (2)")[1]();
  assert.equal(h.calls.length, 3);
  assert.deepEqual(h.calls[2],
    ["/api/findings/promote?queue=", "POST", { names: ["a", "c"], before: null }]);
});

test("ACCEPT on the page sends its text, and is disabled with nothing to accept", async () => {
  const open = async (needs_decision, recommendation, more = {}) => {
    const h = harness([], { ...more, pages: { "/api/findings/a?queue=": {
      title: "T", body: "B", recommendation, frontmatter_raw: { needs_decision },
    } } });
    h.api.openFinding("a");
    await h.api.renderFindingDetail();
    const actions = h.$("detail-screen-body").children.at(-1);
    const button = (text) => actions.children.find((c) => c.textContent === text);
    return { ...h, accept: button("ACCEPT"), both: button("Accept and Promote") };
  };
  assert.equal((await open(undefined, "x")).accept.disabled, true);
  assert.equal((await open(true, null)).accept.disabled, true);
  const h = await open(true, "x");
  assert.equal(h.accept.disabled, false);
  h.$("finding-body").value = "Edited";
  await h.accept.on.click();
  assert.deepEqual(h.calls,
    [["/api/findings/a?queue=", "PUT", { title: "T", body: "Edited", accept_decision: true }]]);
  assert.equal(h.state.closed, true);
  const refused = await open(true, "x", { answer: { ok: false, data: { error: "no" } } });
  await refused.accept.on.click();
  assert.deepEqual([refused.alerts, refused.state.closed], [["no"], undefined]);

  assert.equal((await open(undefined, "x")).both.disabled, true);
  assert.equal((await open(true, null)).both.disabled, true);
  const both = await open(true, "x");
  await both.both.on.click();
  assert.deepEqual(both.calls, [
    ["/api/findings/a?queue=", "PUT", { title: "T", body: "B", accept_decision: true }],
    ["/api/findings/promote?queue=", "POST", { names: ["a"], before: null }],
  ]);
  assert.equal(both.state.closed, true);
  const stopped = await open(true, "x", { answer: { ok: false, data: { error: "no" } } });
  await stopped.both.on.click();
  assert.deepEqual([stopped.calls.length, stopped.state.closed], [1, undefined],
    "not promoted unless accepted");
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

test("Promote all leaves what waits for a decision; Accept and Promote all sends everything", async () => {
  const h = harness([]);
  const [promote, accept] = ["findings-promote", "findings-accept-promote"].map(h.$);
  h.state.findings.findings = [
    finding("a"), finding("b", { needs_decision: true, recommendation: "x" }),
    finding("c", { needs_decision: true, recommendation: null }),
  ];
  h.api.wireFindings();
  h.api.renderFindings();
  assert.match(promote.title, /except the 2 waiting/);
  assert.match(accept.title, /1 with no recommendation will stay/);
  await promote.on.click();
  await accept.on.click();
  assert.deepEqual(h.calls, [
    ["/api/findings/promote?queue=", "POST", { names: ["a"], before: null }],
    ["/api/findings/accept-and-promote?queue=", "POST", { names: ["a", "b", "c"] }],
  ]);

  h.api.selectFinding("c");
  assert.deepEqual(h.api.promotable(), ["c"], "a chosen finding is promoted as it is");
  assert.equal(accept.textContent, "Accept and Promote (1)");
  assert.deepEqual([promote.disabled, accept.disabled], [false, true]);

  h.state.selectedFindings.clear();
  h.state.findings.findings.shift();
  h.api.renderFindings();
  assert.deepEqual([promote.disabled, accept.disabled], [true, false], "all wait");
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
  const { api } = harness([]);
  const findingsEmptyText = (more) => api.findingsEmptyText({ reviewers: [reviewer("_janitor", more), reviewer("_quant", { on: false })] });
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
  assert.equal(api.findingsEmptyText({ reviewers: [reviewer("_janitor", { last_run: last }), reviewer("_quant", { timing })] }),
    "No findings waiting. Janitor: The last run reviewed billing (2h ago). Quant review: No run has reported yet. Next run Fri 09:00.");
});

test("a run in History shows its rows and the findings that still exist", async () => {
  const h = harness([], { pages: {
    "/api/findings?queue=side": { findings: [finding("a", { found_by: "run-1" }), finding("b", { found_by: "run-2" })] },
    "/api/queue?queue=side": [{ task: "c", title: "Title c", found_by: "run-1" }, { task: "d", title: "Title d" }],
  } });
  const panel = async (workflow) => {
    const p = h.api.janitorRunPanel({ playlist: "side" }, { task: "run-1", schedule: "_janitor", workflow });
    await new Promise((r) => setTimeout(r, 0));
    return p;
  };
  const p = await panel({ rows: [{ kind: "area", name: "src/a" }] });
  assert.match(textOf(p), /Reviewed src\/a \(area\)/);
  assert.deepEqual(p.children.filter((c) => c.tag === "button").map((c) => c.textContent),
    ["Title a", "Title c (promoted)"]);
  assert.match(textOf(await panel({ rows: [], survey: true })), /Survey of the repository/);
});

test("Stats counts the reviewers' runs apart from tasks", async () => {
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
  const both = await page([run("a", null, true), run("_janitor-run-1", "_janitor", false), run("_quant-run-1", "_quant", false)]);
  assert.match(both, /Janitor\s+Runs\s+1 reviews of the repository/);
  assert.match(both, /Quant review\s+Runs\s+1 reviews of the repository/);
  const tasksOnly = await page([run("a", null, true)]);
  assert.doesNotMatch(tasksOnly, /Janitor|Quant review/);
  // Everything but the card reads the same without the reviewers' runs.
  const words = (text) => text.replace(/Janitor\s+Runs.*panels above\./, "").replace(/\s+/g, " ");
  assert.equal(words(both), words(tasksOnly));
});

test("Run now says what an open run is doing, and is hidden without a Janitor", () => {
  const { api, state, $ } = harness(["a"]);
  const shown = (timing) => {
    state.findings.reviewers = [reviewer("_janitor", { timing }), reviewer("_quant")];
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

test("with two reviewers Run now asks which, and offers those that can start", async () => {
  const { api, state, calls, $ } = harness(["a"]);
  const set = (janitor, quant) => {
    state.findings.reviewers = [
      reviewer("_janitor", { timing: { open_run: janitor } }), reviewer("_quant", { timing: { open_run: quant } })];
    api.renderFindings();
  };
  $("findings-run").getBoundingClientRect = () => ({});
  api.wireFindings();
  const click = () => $("findings-run").on.click({ stopPropagation() {} });
  set(null, null);
  assert.equal($("findings-run").textContent, "Run now…");
  click();
  assert.deepEqual(state.menu.map(([t]) => t), ["Janitor", "Quant review"]);
  set({ waiting: "running" }, null);
  assert.equal($("findings-run").disabled, false);
  click();
  assert.deepEqual(state.menu.map(([t]) => t), ["Quant review"]);
  await state.menu[0][1]();
  assert.deepEqual(calls, [["_quant", null, "POST", "/run", {}]]);
  set({ waiting: "running" }, { waiting: "next in line" });
  assert.equal($("findings-run").disabled, true);
  // One that is off does not turn the button into a menu.
  set(null, null);
  state.findings.reviewers[0].on = false;
  click();
  assert.equal(calls.length, 2);
});

test("findings from a manager that is older than the page still show", async () => {
  const h = harness([], { pages: { "/api/findings?queue=": { findings: [finding("a")], on: true, timing: null } } });
  await h.api.loadFindings();
  h.api.renderFindings();
  assert.equal(h.$("findings-section").hidden, false);
  assert.equal(h.$("findings").children.length, 1);
  assert.equal(h.$("findings-run").hidden, true);
});

test("the Quant review's findings are tagged", () => {
  const h = harness([]);
  h.state.findings.findings = [finding("a", { review: "quant" }), finding("b")];
  h.api.renderFindings();
  const [a, b] = h.$("findings").children.map(textOf);
  assert.match(a, /Quant review/);
  assert.doesNotMatch(b, /Quant review/);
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
