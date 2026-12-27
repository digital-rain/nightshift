// Headless test for the reviewers' settings (janitor.js) and the timing inputs it
// shares with the task form (schedules.js).
//
// Loads the REAL modules against a small DOM shim and stubbed app globals.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import assert from "node:assert/strict";

const here = dirname(fileURLToPath(import.meta.url));
const ui = (name) => readFileSync(resolve(here, "../../src/nightshift/assets/ui", name), "utf8");

class Node {
  constructor(tag = "div") {
    Object.assign(this, { tag, children: [], dataset: {}, attrs: {}, on: {}, className: "", textContent: "", isConnected: true });
    this.classList = { add() {}, contains: () => false, toggle() {} };
  }
  set innerHTML(v) { this.children = []; }
  append(...kids) { this.children.push(...kids); }
  addEventListener(type, fn) { this.on[type] = fn; }
  setAttribute(k, v) { this.attrs[k] = v; }
  contains() { return false; }
  querySelector() { return new Node(); }
  scrollIntoView() { this.scrolled = true; }
}
const all = (n) => [n, ...(n.children || []).flatMap(all)];
const textOf = (n) => all(n).map((x) => x.textContent).filter(Boolean).join(" ");
const button = (n, text) => all(n).find((x) => x.tag === "button" && x.textContent === text);
const settle = () => new Promise((r) => setTimeout(r, 0));

const janitorState = (more = {}) => ({
  on: true, unavailable: null, repo: "shop",
  timing: {
    schedule: "daily at 02:00", timezone: "UTC", active: true, paused_reason: null, paused_by: null,
    rule: { mode: "at", time: "02:00", days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], month_day: null },
    next: ["2026-12-26T02:00:00Z"], open_run: null, runs: [],
  },
  settings: { areas_per_run: 1, max_findings: 3, max_thermo: 2, max_cleanup: 3, max_open: 20, thermo: true, cleanup: true, auto_promote: false, finding_priority: null, instructions: "" },
  limits: { areas_per_run: [1, 5], max_findings: [1, 10], max_thermo: [1, 10], max_cleanup: [1, 10], max_open: [1, 100] },
  inventory: { repo: "shop", rows: [] }, pace: null, open: { findings: 0, queued: 0 }, waiting: 0, removed: 0, last_run: null,
  ...more,
});

// The Quant review's: the same without the further reviews.
const quantState = (more = {}) => {
  const data = janitorState();
  for (const key of ["thermo", "max_thermo", "cleanup", "max_cleanup"]) {
    delete data.settings[key];
    delete data.limits[key];
  }
  return { ...data, ...more };
};

const REVIEWERS = new Function(`${ui("findings.js").match(/const REVIEWERS = \{[\s\S]*?\n\};/)[0]} return REVIEWERS;`)();

// `answers` are given to the changes sent, in order; the last one repeats.
function harness(data, { answers = [{ ok: true, data }], yes = true } = {}) {
  const shown = { data, quant: quantState() };
  const calls = [], asked = [], alerts = [], opened = [];
  const globals = {
    state: { activePlaylist: "side" },
    LIBRARY_QUEUE: "__library__",
    document: { activeElement: null, createElement: (t) => new Node(t), createDocumentFragment: () => new Node("frag") },
    getJSON: async (url) => (url.startsWith("/api/quant") ? shown.quant : shown.data),
    sendJSON: async (url, method, body) => {
      if (url === "/api/schedules/preview") return { ok: true, data: { next: [] } };
      calls.push([method, url, body]);
      return answers.length > 1 ? answers.shift() : answers[0];
    },
    confirm: (q) => { asked.push(q); return yes; },
    alert: (m) => alerts.push(m),
    openPlaylistInfo: (name) => opened.push(name),
    openTaskIn: (...a) => opened.push(a),
    loadQueue: async () => {},
    formatWhen: () => "2h ago",
    serverNow: () => new Date(2026, 11, 25, 12, 0).getTime(),
    metaGrid: (pairs) => { const n = new Node(); n.textContent = pairs.flat().join(" "); return n; },
    markdownField: () => new Node(),
    smallBadge: () => new Node(),
    expando: (caption) => {
      const panel = new Node(), body = new Node();
      panel.textContent = caption;
      panel.append(body);
      return { panel, body };
    },
    labeledSegment: (_l, aria, locked, rerender, options) => {
      const seg = new Node();
      for (const [text, get, set] of options) {
        const b = new Node("button");
        b.textContent = text;
        b.disabled = locked;
        b.pick = () => { set(!get()); if (rerender) rerender(); };
        seg.append(b);
      }
      return Object.assign(seg, { aria });
    },
    REVIEWERS,
    namedQueue: (q) => `?queue=${q || ""}`,
  };
  const api = new Function(...Object.keys(globals), `${ui("schedules.js")}
    ${ui("janitor.js")}
    return { janitorSections, janitorPace, saveJanitorDrafts, refreshJanitor, reloadJanitor, toggleJanitor, janitorMenu, openJanitor, openScheduleDetail,
      page: (id = "_janitor") => janitorPages.get(id) };`)(...Object.values(globals));
  return { api, shown, calls, asked, alerts, opened };
}
async function open(data, options, queue = "side") {
  const h = harness(data, options);
  const [section, quant] = h.api.janitorSections(queue);
  await settle();
  const pick = (aria, text) => all(section).find((n) => n.aria === aria).children.find((b) => b.textContent === text);
  return { ...h, section, quant, pick };
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("the pace is stated in the spec's words", () => {
  const { janitorPace } = harness(janitorState()).api;
  const pace = (areas, runs_per_day, days) =>
    janitorPace({ inventory: { rows: Array(areas).fill({}) }, pace: { runs_per_day, days } });
  assert.equal(pace(29, 4, 7.25), "29 areas, 4 runs a day: a full pass takes about 7 days");
  assert.equal(pace(1, 1, 1), "1 area, 1 run a day: a full pass takes about 1 day");
  assert.equal(pace(3, 0.5, 6), "3 areas, a run every 2 days: a full pass takes about 6 days");
  assert.match(pace(0, 1, 0), /Discover, or the first run/);
});

test("the switch is disabled, with the reason, when there is no repository", async () => {
  const h = await open(janitorState({ on: false, unavailable: "This playlist has no repository." }));
  assert.equal(h.pick("Janitor", "On").disabled, true);
  assert.match(textOf(h.section), /This playlist has no repository\./);
});

test("Save sends only what changed", async () => {
  const h = await open(janitorState());
  assert.equal(await h.api.saveJanitorDrafts(), null);
  assert.deepEqual(h.calls, []);
  Object.assign(h.api.page().draft, { max_findings: 5, finding_priority: 0 });
  h.api.page().draft.repeat.time = "04:30";
  await h.api.saveJanitorDrafts();
  assert.deepEqual(h.calls, [["PUT", "/api/janitor?queue=side",
    { max_findings: 5, finding_priority: 0, schedule: "daily at 04:30" }]]);
});

test("a refused save returns the reason", async () => {
  const h = await open(janitorState(), { answers: [{ ok: false, data: { error: "too many" } }] });
  h.api.page().draft.max_open = 7;
  assert.equal(await h.api.saveJanitorDrafts(), "Janitor: too many");
  assert.equal(h.api.page().draft.max_open, 7, "the draft is kept");
});

test("the switch saves the draft before it acts", async () => {
  const h = await open(janitorState({ on: false }));
  h.api.page().draft.areas_per_run = 2;
  h.pick("Janitor", "On").pick();
  await settle();
  assert.deepEqual(h.calls.map((c) => c[2]), [{ areas_per_run: 2 }, { on: true }]);
});

test("the auto-promote switch states how many findings it promotes", async () => {
  const text = async (more) => textOf((await open(janitorState(more))).section);
  assert.match(await text({ open: { findings: 6 }, waiting: 4 }), /Also promotes the 4 findings waiting now\./);
  assert.match(await text({ open: { findings: 6 }, waiting: 1 }), /Also promotes the finding waiting now\./);
  assert.doesNotMatch(await text(), /Also promotes/);
});

test("a failure links to the run and offers Resume, which asks before deleting it", async () => {
  const failed = janitorState();
  Object.assign(failed.timing, { active: false, paused_reason: "run failed", paused_by: "_janitor-run-1" });
  const h = await open(failed, {
    answers: [{ ok: false, data: { error: "x", failed_run: "_janitor-run-1" } }, { ok: true, data: janitorState() }],
  });
  await button(h.section, "Open the failed run").on.click();
  assert.deepEqual(h.opened, [["_janitor-run-1", "side"]]);
  await button(h.section, "Resume").on.click();
  assert.match(h.asked[0], /still failed\. Delete it/);
  assert.deepEqual(h.calls, [
    ["POST", "/api/janitor/resume?queue=side", {}],
    ["POST", "/api/janitor/resume?queue=side", { delete_failed_run: true }],
  ]);
  assert.equal(button(h.section, "Resume"), undefined);
});

test("another repository's inventory is asked about, then settled", async () => {
  const h = await open(janitorState({ on: false }), {
    answers: [{ ok: false, data: { error: "x", inventory_repo: "old" } }, { ok: true, data: janitorState() }],
  });
  h.pick("Janitor", "On").pick();
  await settle();
  assert.match(textOf(h.section), /The inventory describes old, but this playlist now uses shop\./);
  await button(h.section, "Start a new inventory").on.click();
  assert.deepEqual(h.calls[1][2], { on: true, new_inventory: true });
  assert.doesNotMatch(textOf(h.section), /describes old/);
});

test("the Scheduled tab's row uses the Janitor's own endpoints", async () => {
  const h = harness(janitorState());
  await h.api.toggleJanitor({ id: "_janitor", active: true });
  await h.api.toggleJanitor({ id: "_janitor", active: false, paused_reason: "operator" });
  await h.api.toggleJanitor({ id: "_janitor", active: false, paused_reason: "run failed" });
  assert.deepEqual(h.calls, [
    ["PUT", "/api/janitor?queue=side", { on: false }],
    ["PUT", "/api/janitor?queue=side", { on: true }],
    ["POST", "/api/janitor/resume?queue=side", {}],
  ]);
  const labels = (item) => h.api.janitorMenu({ id: "_janitor", ...item }).map(([label]) => label);
  assert.deepEqual(labels({ active: true }), ["Run now", "Edit…"]);
  assert.deepEqual(labels({ active: false, paused_reason: "run failed" }), ["Run now", "Edit…", "Keep paused"]);
});

test("opening the Janitor's schedule leads to its section on the info page", async () => {
  const h = harness(janitorState());
  h.api.openScheduleDetail("_janitor");
  assert.deepEqual(h.opened, ["side"]);
  let [janitor, quant] = h.api.janitorSections("side");
  await settle();
  assert.deepEqual([janitor.scrolled, quant.scrolled], [true, undefined]);
  h.api.openScheduleDetail("_quant");
  [janitor, quant] = h.api.janitorSections("side");
  await settle();
  assert.deepEqual([janitor.scrolled, quant.scrolled], [undefined, true]);
  h.opened.pop();
  h.api.openJanitor(REVIEWERS._janitor, null);
  assert.equal(h.opened[1], "__library__");
});

for (const [name, key, limit, label] of [["Thermo", "thermo", 2, "Thermo bugs per run"], ["Cleanup", "cleanup", 3, "Cleanup items per run"]]) test(`the ${key} review has a switch, and its limit shows only when it is on`, async () => {
  const h = await open(janitorState());
  const field = () => all(h.section).find((n) => n.attrs["aria-label"] === label);
  assert.equal(field().value, limit);
  h.pick(`${name} review`, "No").pick();
  assert.equal(field(), undefined);
  await h.api.saveJanitorDrafts();
  assert.deepEqual(h.calls[0][2], { [key]: false });
});

const rows = (n) => ({ repo: "shop", rows: Array.from({ length: n }, (_, i) => ({ kind: "area", name: `src/${i}`, note: "" })) });

test("the inventory's title says how many sessions a full pass takes", async () => {
  const title = async (n, areas, pace) => {
    const data = janitorState({ inventory: rows(n), pace });
    data.settings.areas_per_run = areas;
    return textOf((await open(data)).section);
  };
  assert.match(await title(30, 1, { days: 30 }), /Inventory \(30\) · 30 sessions for a full pass, about 30 days/);
  assert.match(await title(5, 2, { days: 0.4 }), /Inventory \(5\) · 3 sessions for a full pass, about 1 day/);
  assert.match(await title(2, 5, null), /Inventory \(2\) · 1 session for a full pass/);
  assert.match(await title(0, 1, null), /Inventory \(0\)/);
});

test("an inventory row leads with when it was last reviewed", async () => {
  const at = (...local) => new Date(...local).toISOString();
  const row = (name, last_swept, note = "") => ({ kind: "area", name, note, last_swept });
  const h = await open(janitorState({ inventory: { repo: "shop", rows: [
    row("src/today", at(2026, 11, 25, 0, 5), "a note"),
    row("src/yesterday", at(2026, 11, 24, 23, 55)),
    row("src/never", ""),
  ] } }));
  const [today, yesterday, never] = all(h.section).filter((n) => n.className === "inventory-row").map(textOf);
  assert.match(today, /^2h ago +• src\/today .*a note/);
  // Yesterday is a date and a time, even when it was less than 24 hours ago.
  assert.match(yesterday, /^(?=.*24)(?=.*55).* • src\/yesterday/);
  assert.doesNotMatch(yesterday, /ago/);
  assert.match(never, /^not reviewed +• src\/never/);
});

test("a row can be disabled and enabled, and a disabled one is not counted", async () => {
  const inventory = rows(3);
  inventory.rows[1].disabled = true;
  const h = await open(janitorState({ inventory, pace: { runs_per_day: 1, days: 2 } }));
  assert.match(textOf(h.section), /Inventory \(3, 1 disabled\) · 2 sessions for a full pass, about 2 days/);
  assert.match(textOf(h.section), /2 areas, 1 run a day/);
  const row = (i) => all(h.section).filter((n) => /^inventory-row/.test(n.className))[i];
  const sent = (name, disabled) => ["PUT", "/api/janitor/inventory?queue=side",
    { rows: [{ kind: "area", name, disabled, was: { kind: "area", name } }] }];
  assert.match(row(1).className, /disabled/);
  await button(row(1), "Enable").on.click();
  await button(row(0), "Disable").on.click();
  assert.deepEqual(h.calls, [sent("src/1", false), sent("src/0", true)]);

  inventory.rows.forEach((r) => { r.disabled = true; });
  const none = textOf((await open(janitorState({ inventory, pace: { runs_per_day: 1, days: 0 } }))).section);
  assert.match(none, /Every row of the inventory is disabled/);
  assert.match(none, /Inventory \(3, 3 disabled\)(?! ·)/);
});

test("Discover works while the Janitor is off, and waits for an open run", async () => {
  const h = await open(janitorState({ on: false }));
  await button(h.section, "Discover").on.click();
  assert.deepEqual(h.calls, [["POST", "/api/janitor/discover?queue=side", {}]]);
  const busy = janitorState();
  busy.timing.open_run = { task: "_janitor-run-1", failed: false, waiting: "running" };
  const b = await open(busy);
  assert.equal(button(b.section, "Discover").disabled, true);
  assert.match(textOf(b.section), /A run is in progress\./);
  busy.timing.open_run.failed = true;
  assert.equal(button((await open(busy)).section, "Discover").disabled, false);
});

test("the rows appear when the run ends, unless something is being edited", async () => {
  const busy = janitorState();
  busy.timing.open_run = { task: "_janitor-run-1", failed: false, waiting: "running" };
  const h = await open(busy);
  h.shown.data = janitorState({ inventory: rows(2) });
  h.api.page().draft.max_open = 7;
  await h.api.refreshJanitor();
  assert.match(textOf(h.section), /Inventory \(0\)/);
  h.api.page().draft.max_open = 20;
  await h.api.refreshJanitor();
  assert.match(textOf(h.section), /Inventory \(2\)/);
});

test("coming back to the page shows the current state and keeps unsaved edits", async () => {
  const h = await open(janitorState());
  const page = h.api.page();
  page.draft.max_findings = 7;
  page.draft.repeat.time = "04:30";
  page.edit = { kind: "area", name: "src/new", note: "" };
  const now = janitorState({ open: { findings: 6, queued: 0 }, waiting: 4 });
  now.settings.max_open = 50; // saved elsewhere meanwhile
  h.shown.data = now;
  await h.api.reloadJanitor();
  assert.match(textOf(h.section), /Also promotes the 4 findings/);
  assert.equal(page.edit.name, "src/new");
  assert.equal(page.draft.max_open, 50);
  await h.api.saveJanitorDrafts();
  assert.deepEqual(h.calls, [["PUT", "/api/janitor?queue=side", { max_findings: 7, schedule: "daily at 04:30" }]]);
});

test("coming back without edits takes the saved schedule", async () => {
  const h = await open(janitorState());
  const now = janitorState();
  now.timing.schedule = "daily at 05:00";
  now.timing.rule.time = "05:00";
  h.shown.data = now;
  await h.api.reloadJanitor();
  assert.equal(await h.api.saveJanitorDrafts(), null);
  assert.deepEqual(h.calls, []);
});

test("the Quant review has its own section, draft and endpoints", async () => {
  const h = await open(janitorState());
  const text = textOf(h.quant);
  assert.match(text, /Quant review/);
  assert.match(text, /Findings per run/);
  assert.doesNotMatch(text, /Thermo|Cleanup|undefined/);
  h.api.page().draft.max_findings = 5;
  h.api.page("_quant").draft.max_findings = 7;
  await h.api.saveJanitorDrafts();
  assert.deepEqual(h.calls, [
    ["PUT", "/api/janitor?queue=side", { max_findings: 5 }],
    ["PUT", "/api/quant?queue=side", { max_findings: 7 }],
  ], "the page's Save saves both");
  h.calls.length = 0;
  await h.api.toggleJanitor({ id: "_quant", active: true });
  assert.deepEqual(h.calls, [["PUT", "/api/quant?queue=side", { on: false }]]);
});

for (const [name, fn] of tests) {
  await fn();
  console.log(`ok - ${name}`);
}
console.log(`\n${tests.length} passing`);
