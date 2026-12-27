// The sections of the playlist info page for the built-in reviewers (REVIEWERS in
// findings.js): the Janitor and the Quant review. Also their rows in the
// Scheduled tab. Loaded before app.js and shares its globals.
//
// The switch, the buttons and the inventory act at once. The other settings are
// a draft, saved by the page's own Save or before any of those acts.

// What the open info page shows, by reviewer id: {reviewer, queue, data, draft,
// ask, edit}. `ask` is the repository the inventory describes when that has to be
// settled before turning on; `edit` is the inventory row being added or edited.
const janitorPages = new Map();
// Set by openJanitor for the section's first paint: {reviewer, queue, ask}.
let janitorJump = null;

const isShown = (page) => janitorPages.get(page.reviewer.id) === page;

function janitorURL(reviewer, queue, path = "") {
  return `/api/${reviewer.key}${path}${namedQueue(queue)}`;
}

function openJanitor(reviewer, queue, ask = null) {
  janitorJump = { reviewer, queue, ask };
  openPlaylistInfo(queue ?? LIBRARY_QUEUE);
}

// Send a change that a still-failed run can block: ask, then delete it. Returns
// the new state, null when refused, or {ask} when the inventory's repository has
// to be settled first.
async function sendJanitor(reviewer, queue, method, path, body) {
  const { ok, data } = await sendJSON(janitorURL(reviewer, queue, path), method, body);
  if (ok) return data;
  if (data && data.inventory_repo) return { ask: data.inventory_repo };
  if (data && data.failed_run && !body.delete_failed_run) {
    if (!confirm(path === "/discover"
      ? `"${data.failed_run}" is still failed. Delete it and discover again?`
      : `"${data.failed_run}" is still failed. Delete it and re-activate ${reviewer.name}?\n\n`
        + `To keep it, cancel, then fix or retry it: ${reviewer.name} re-activates when it succeeds.`,
    )) return null;
    return sendJanitor(reviewer, queue, method, path, { ...body, delete_failed_run: true });
  }
  alert((data && data.error) || `could not change ${reviewer.name}`);
  return null;
}

// ----- the Scheduled tab ---------------------------------------------------

async function toggleJanitor(item, on = !item.active) {
  const queue = state.activePlaylist;
  const reviewer = REVIEWERS[item.id];
  const resuming = on && item.paused_reason && item.paused_reason !== "operator";
  const result = resuming
    ? await sendJanitor(reviewer, queue, "POST", "/resume", {})
    : await sendJanitor(reviewer, queue, "PUT", "", { on });
  if (result && result.ask) openJanitor(reviewer, queue, result.ask);
  else await loadQueue();
}

function janitorMenu(item) {
  const reviewer = REVIEWERS[item.id];
  const entries = [
    ["Run now", async () => {
      await sendJanitor(reviewer, state.activePlaylist, "POST", "/run", {});
      await loadQueue();
    }],
    ["Edit…", () => openJanitor(reviewer, state.activePlaylist)],
  ];
  if (!item.active && item.paused_reason !== "operator") {
    entries.push(["Keep paused", () => toggleJanitor(item, false)]);
  }
  return entries;
}

// ----- the draft -----------------------------------------------------------

function janitorDraft(data) {
  const repeat = repeatFromTiming(data.timing);
  // A rule that cannot be read has no mode; start from the usual one.
  if (repeat.mode === "never") Object.assign(repeat, { mode: "at", time: "02:00" });
  return { ...data.settings, repeat };
}

// Only what the operator changed, so a save cannot undo someone else's change.
function janitorChanges({ data, draft }) {
  const changes = {};
  for (const key of Object.keys(data.settings)) {
    if (draft[key] !== data.settings[key]) changes[key] = draft[key];
  }
  const schedule = repeatRule(draft.repeat);
  if (schedule !== data.timing.schedule) changes.schedule = schedule;
  if (draft.repeat.timezone !== data.timing.timezone) changes.timezone = draft.repeat.timezone;
  return changes;
}

// Save every reviewer's draft; returns the first error to show, or null.
async function saveJanitorDrafts() {
  for (const page of janitorPages.values()) {
    const error = await saveJanitorDraft(page);
    if (error) return `${page.reviewer.title}: ${error}`;
  }
  return null;
}

async function saveJanitorDraft(page) {
  const changes = janitorChanges(page);
  if (!Object.keys(changes).length) return null;
  const { ok, data } = await sendJSON(janitorURL(page.reviewer, page.queue), "PUT", changes);
  if (!ok) return (data && data.error) || `could not save the settings of ${page.reviewer.name}`;
  showJanitor(page, data);
  return null;
}

// Save the draft, then act. `act` returns what sendJanitor does.
async function janitorAct(page, act) {
  const error = await saveJanitorDraft(page);
  if (error) { alert(error); return; }
  const result = await act();
  if (!result) return;
  if (result.ask) {
    page.ask = result.ask;
    paintJanitor(page);
    return;
  }
  page.ask = null;
  // Run now answers with the run, not the state.
  showJanitor(page, result.settings ? result : await getJSON(janitorURL(page.reviewer, page.queue)));
}

function showJanitor(page, data) {
  page.data = data;
  page.draft = janitorDraft(data);
  paintJanitor(page);
}

// Called with the page's periodic refresh: while a run is open, show what it does
// to the inventory. Never repaints over something the operator is editing.
async function refreshJanitor() {
  await Promise.all([...janitorPages.values()].map(refreshPage));
}

async function refreshPage(page) {
  const idle = () => isShown(page) && page.section.isConnected
    && page.data.timing.open_run && !page.edit && !page.ask
    && !page.section.contains(document.activeElement)
    && !Object.keys(janitorChanges(page)).length;
  if (!idle()) return;
  const before = page.data;
  let data;
  try { data = await getJSON(janitorURL(page.reviewer, page.queue)); } catch { return; }
  if (page.data !== before || !idle()) return;
  if (JSON.stringify(data) !== JSON.stringify(before)) showJanitor(page, data);
}

// Back on the page from a run opened here, which may have moved on since: show
// the current state under the unsaved edits.
async function reloadJanitor() {
  await Promise.all([...janitorPages.values()].map(reloadPage));
}

async function reloadPage(page) {
  let data;
  try { data = await getJSON(janitorURL(page.reviewer, page.queue)); } catch { return; }
  if (!isShown(page) || page.section.contains(document.activeElement)) return;
  if (JSON.stringify(data) === JSON.stringify(page.data)) return;
  const { schedule, timezone, ...settings } = janitorChanges(page);
  const draft = { ...janitorDraft(data), ...settings };
  if (schedule !== undefined || timezone !== undefined) draft.repeat = page.draft.repeat;
  Object.assign(page, { data, draft });
  paintJanitor(page);
}

// ----- the section ---------------------------------------------------------

// A section for each reviewer. The page scrolls to the one it was opened for once
// all of them are filled, because one above it would push it down.
function janitorSections(queue) {
  const jump = janitorJump && janitorJump.queue === queue ? janitorJump : null;
  janitorJump = null;
  janitorPages.clear();
  const filled = [];
  const sections = Object.values(REVIEWERS).map((reviewer) => {
    const section = document.createElement("section");
    section.className = "janitor-section";
    section.setAttribute("aria-label", reviewer.title);
    const wanted = jump && jump.reviewer === reviewer;
    filled.push(fillSection(section, reviewer, queue, wanted ? jump.ask : null)
      .then(() => (wanted ? section : null)));
    return section;
  });
  Promise.all(filled).then((all) => {
    const target = all.find(Boolean);
    if (target && target.isConnected) target.scrollIntoView({ block: "start" });
  });
  return sections;
}

async function fillSection(section, reviewer, queue, ask) {
  try {
    const data = await getJSON(janitorURL(reviewer, queue));
    if (!section.isConnected) return;
    const page = { reviewer, queue, section, ask, edit: null };
    janitorPages.set(reviewer.id, page);
    showJanitor(page, data);
  } catch (e) {
    section.append(janitorNote(`The settings of ${reviewer.name} can't be shown: ${e.message}`));
  }
}

function janitorNote(text) {
  const p = document.createElement("p");
  p.className = "ctl-note";
  p.textContent = text;
  return p;
}

function janitorButton(text, act, cls = "ghost-btn") {
  const b = document.createElement("button");
  b.type = "button";
  b.className = cls;
  b.textContent = text;
  b.addEventListener("click", async () => {
    b.disabled = true;
    try { await act(); } finally { b.disabled = false; }
  });
  return b;
}

function janitorField(label, ...controls) {
  const field = document.createElement("div");
  field.className = "detail-field";
  const span = document.createElement("span");
  span.className = "detail-field-label";
  span.textContent = label;
  field.append(span, ...controls);
  return field;
}

function paintJanitor(page) {
  const { section, data, draft, queue, reviewer } = page;
  const rerender = () => paintJanitor(page);
  section.innerHTML = "";
  const title = document.createElement("h3");
  title.className = "detail-h";
  title.textContent = reviewer.title;
  section.append(title, janitorNote(reviewer.about));

  const send = (method, path, body) => () => sendJanitor(reviewer, queue, method, path, body);
  const act = (method, path, body) => () => janitorAct(page, send(method, path, body));
  const blocked = !data.on && !!data.unavailable;
  const row = document.createElement("div");
  row.className = "settings-row";
  row.append(labeledSegment("", reviewer.title, blocked, null, [
    ["On", () => data.on, () => { if (!data.on) act("PUT", "", { on: true })(); }],
    ["Off", () => !data.on, () => { if (data.on) act("PUT", "", { on: false })(); }],
  ]));
  if (data.on) row.append(janitorButton("Run now", act("POST", "/run", {})));
  section.append(row);
  if (blocked) section.append(janitorNote(data.unavailable));
  if (page.ask) section.append(janitorQuestion(page));
  if (data.on) section.append(janitorFailure(page, act("POST", "/resume", {})));
  section.append(janitorFacts(page));

  const timing = document.createElement("div");
  timing.className = "settings-row";
  const mode = (name) => [() => draft.repeat.mode === name, () => { draft.repeat.mode = name; }];
  timing.append(labeledSegment("", "Schedule", false, rerender,
    [["Every…", ...mode("every")], ["At…", ...mode("at")]]));
  timingInputs(timing, draft.repeat, rerender, false);
  const schedule = janitorField("Schedule", timing, repeatNext(draft.repeat));
  schedule.classList.add("repeat-control");
  section.append(schedule);

  if ("thermo" in draft) section.append(janitorField("Thermo review", labeledSegment("", "Thermo review", false, rerender, [
    ["Yes", () => draft.thermo, () => { draft.thermo = true; }],
    ["No", () => !draft.thermo, () => { draft.thermo = false; }],
  ]), janitorNote(
    "A second, stricter review of the same areas, for correctness, security and structure. It makes each run longer and costlier.")));
  if ("cleanup" in draft) section.append(janitorField("Cleanup review", labeledSegment("", "Cleanup review", false, rerender, [
    ["Yes", () => draft.cleanup, () => { draft.cleanup = true; }],
    ["No", () => !draft.cleanup, () => { draft.cleanup = false; }],
  ]), janitorNote(
    "A review of the same areas for dead and duplicate code, needless complexity, and functions and files that are too big. It makes each run longer and costlier.")));

  const numbers = document.createElement("div");
  numbers.className = "janitor-numbers";
  numbers.append(
    janitorNumber(page, "areas_per_run", "Areas per run"),
    janitorNumber(page, "max_findings", reviewer.quota),
    ...(draft.thermo ? [janitorNumber(page, "max_thermo", "Thermo bugs per run")] : []),
    ...(draft.cleanup ? [janitorNumber(page, "max_cleanup", "Cleanup items per run")] : []),
    janitorNumber(page, "max_open", "Skip runs at this many open"),
    janitorField("Priority of promoted tasks", repeatSelect("Priority of promoted tasks",
      [["", "Not set"], ...[0, 1, 2, 3, 4, 5].map((p) => [String(p), `P${p}`])],
      draft.finding_priority === null ? "" : String(draft.finding_priority),
      (v) => { draft.finding_priority = v === "" ? null : Number(v); }, rerender, false)),
  );
  section.append(numbers, janitorNote(
    `${data.open.findings + data.open.queued} open now: ${data.open.findings} in FINDINGS and `
    + `${data.open.queued} in Up Next. At the limit, runs are skipped until there are fewer.`));

  const auto = janitorField("Auto-promote", labeledSegment("", "Auto-promote", false, rerender, [
    ["Yes", () => draft.auto_promote, () => { draft.auto_promote = true; }],
    ["No", () => !draft.auto_promote, () => { draft.auto_promote = false; }],
  ]), janitorNote(
    "Moves every finding to UP NEXT and accepts the recommended decisions, so workers start on them without you. One that needs a decision but recommends none arrives disabled."));
  const { waiting } = data;
  if (waiting && !data.settings.auto_promote) {
    auto.append(janitorNote(
      `Also promotes the ${waiting === 1 ? "finding" : `${waiting} findings`} waiting now.`));
  }
  section.append(auto);

  const instructions = markdownField("Extra instructions", draft.instructions, `${reviewer.key}-instructions`,
    { rows: 4, placeholder: `added to the standing instructions of ${reviewer.name} (markdown)` });
  instructions.querySelector("textarea").addEventListener("input", (e) => {
    draft.instructions = e.target.value;
  });
  section.append(instructions);

  if (data.removed) {
    const forget = janitorButton("Forget removed findings", async () => {
      if (confirm("They may then be reported again. Forget them?")) {
        await act("DELETE", "/removed", {})();
      }
    });
    section.append(janitorField("Removed findings",
      janitorNote(`${data.removed} removed, and not reported again.`), forget));
  }
  section.append(janitorInventory(page));
}

function janitorNumber({ data, draft }, key, label) {
  const [low, high] = data.limits[key];
  const input = document.createElement("input");
  input.type = "number";
  input.min = low;
  input.max = high;
  input.value = draft[key];
  input.setAttribute("aria-label", label);
  input.addEventListener("change", () => {
    const value = parseInt(input.value, 10);
    draft[key] = Number.isNaN(value) ? data.settings[key] : Math.min(high, Math.max(low, value));
    input.value = draft[key];
  });
  return janitorField(label, input);
}

// Turning on after the repository changed: whose rows are these?
function janitorQuestion(page) {
  const box = document.createElement("div");
  box.className = "janitor-question";
  const answer = (fresh) => () => janitorAct(page, () =>
    sendJanitor(page.reviewer, page.queue, "PUT", "", { on: true, new_inventory: fresh }));
  const row = document.createElement("div");
  row.className = "settings-row";
  row.append(
    janitorButton("Start a new inventory", answer(true)),
    janitorButton("Keep the current one", answer(false)),
    janitorButton("Cancel", () => { page.ask = null; paintJanitor(page); }),
  );
  box.append(janitorNote(
    `The inventory describes ${page.ask}, but this playlist now uses ${page.data.repo}.`), row);
  return box;
}

function janitorFailure({ data, queue }, resume) {
  const frag = document.createDocumentFragment();
  const { timing } = data;
  if (timing.active || timing.paused_reason === "operator") return frag;
  const row = document.createElement("div");
  row.className = "settings-row janitor-failure";
  row.append(janitorNote("Paused, because the last run failed."));
  if (timing.paused_by) {
    row.append(janitorButton("Open the failed run", () => openTaskIn(timing.paused_by, queue), "link-btn"));
  }
  row.append(janitorButton("Resume", resume));
  frag.append(row);
  return frag;
}

function janitorFacts({ data, queue }) {
  const { timing, last_run: last } = data;
  const status = data.on ? scheduleState(timing)[0] : "Off";
  const next = data.on && timing.active && timing.next.length
    ? formatSlot(timing.next[0], timing.timezone) : "—";
  const pairs = [["Status", status], ["Next run", next], ["Pace", janitorPace(data)]];
  const frag = document.createDocumentFragment();
  frag.append(metaGrid(pairs));
  if (last) {
    const byReview = ["thermo", "cleanup"].filter((r) => typeof last[r] === "number")
      .map((r) => `${last[r]} ${r}`).join(", ");
    const what = last.survey ? "Surveyed the repository"
      : `Reviewed ${last.rows.map((r) => r.name).join(", ")}`;
    const found = last.survey
      ? (last.added === undefined ? "" : `, ${last.added} row${last.added === 1 ? "" : "s"} added`)
      : `, ${last.findings} finding${last.findings === 1 ? "" : "s"}`
        + (byReview ? ` (${byReview})` : "");
    frag.append(janitorField("Last run", janitorButton(
      `${what} ${formatWhen(last.at)}${found}`, () => openTaskIn(last.task, queue), "link-btn")));
  }
  return frag;
}

// "29 areas, 4 runs a day: a full pass takes about 7 days".
function janitorPace({ inventory, pace }) {
  if (!inventory.rows.length) return "No inventory yet: Discover, or the first run, fills it";
  const areas = enabledRows(inventory).length;
  if (!areas) return "Every row of the inventory is disabled";
  if (!pace) return `${areas} areas`;
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const tidy = (n) => Number(n.toFixed(1));
  const runs = pace.runs_per_day >= 1
    ? `${plural(tidy(pace.runs_per_day), "run")} a day`
    : `a run every ${plural(tidy(1 / pace.runs_per_day), "day")}`;
  return `${plural(areas, "area")}, ${runs}: a full pass takes about ${plural(Math.max(1, Math.round(pace.days)), "day")}`;
}

// ----- the inventory -------------------------------------------------------

// The rows that runs may review.
function enabledRows({ rows }) {
  return rows.filter((r) => !r.disabled);
}

function janitorInventory(page) {
  const { rows } = page.data.inventory;
  const { panel, body } = expando(inventoryTitle(page.data), { open: page.inventoryOpen ?? (!rows.length || !!page.edit) });
  panel.querySelector(".xpanel-head").addEventListener("click", () => {
    page.inventoryOpen = panel.classList.contains("open");
  });
  const same = (r) => page.edit && page.edit.was && page.edit.was.kind === r.kind && page.edit.was.name === r.name;
  body.append(inventoryDiscover(page));
  for (const row of rows) body.append(same(row) ? inventoryForm(page) : inventoryRow(page, row));
  if (page.edit && !page.edit.was) {
    body.append(inventoryForm(page));
  } else {
    body.append(janitorButton("+ Add a row", () => {
      page.edit = { kind: "area", name: "", note: "" };
      paintJanitor(page);
    }));
  }
  return panel;
}

// "Inventory (30) · 15 sessions for a full pass, about 15 days", from the saved
// settings and schedule. Disabled rows are counted apart: "Inventory (30, 2 disabled)".
function inventoryTitle({ inventory, settings, pace }) {
  const total = inventory.rows.length;
  const areas = enabledRows(inventory).length;
  const off = total - areas;
  const title = `Inventory (${total}${off ? `, ${off} disabled` : ""})`;
  if (!areas) return title;
  const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const time = pace ? `, about ${count(Math.max(1, Math.round(pace.days)), "day")}` : "";
  return `${title} · ${count(Math.ceil(areas / settings.areas_per_run), "session")} for a full pass${time}`;
}

// Discover asks an agent to list what is worth reviewing. It only adds rows.
function inventoryDiscover(page) {
  const { data, queue, reviewer } = page;
  const run = data.timing.open_run;
  const row = document.createElement("div");
  row.className = "settings-row";
  const button = janitorButton("Discover", () => {
    page.inventoryOpen = true;  // to stay open when the rows arrive
    return janitorAct(page, () => sendJanitor(reviewer, queue, "POST", "/discover", {}));
  });
  let note = data.inventory.rows.length
    ? "Looks for areas and concepts that are not listed yet. Your rows stay as they are, and ones you removed are not added again."
    : "An agent reads the repository and lists what is worth reviewing. You can then change the list.";
  if (data.unavailable) {
    note = data.unavailable;
  } else if (run && run.failed) {
    note = "The last run failed. Discover asks before it deletes that run.";
  } else if (run) {
    note = run.waiting === "running" ? "A run is in progress." : `A run is waiting: ${run.waiting}.`;
  }
  row.append(button, janitorNote(note));
  if (run) row.append(janitorButton("Open the run", () => openTaskIn(run.task, queue), "link-btn"));
  button.disabled = !!data.unavailable || !!(run && !run.failed);
  return row;
}

// When a row was last reviewed: how long ago if that was today, else the date and time.
function reviewedWhen(iso) {
  if (!iso) return "not reviewed";
  const when = new Date(iso);
  if (when.toDateString() === new Date(serverNow()).toDateString()) return formatWhen(iso);
  return when.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function inventoryRow(page, row) {
  const el = document.createElement("div");
  el.className = row.disabled ? "inventory-row disabled" : "inventory-row";
  const main = document.createElement("div");
  main.className = "schedule-main";
  const name = document.createElement("div");
  const when = document.createElement("span");
  when.className = row.last_swept ? "inventory-when" : "inventory-when never";
  when.textContent = reviewedWhen(row.last_swept);
  const title = document.createElement("span");
  title.textContent = ` • ${row.name} `;
  name.append(when, title, smallBadge(row.kind, row.kind === "area"
    ? "A path whose code and tests are reviewed" : "An idea that may have several implementations"));
  if (row.disabled) name.append(" ", smallBadge("disabled", "Kept, but not reviewed until you enable it"));
  main.append(name);
  if (row.note) {
    const detail = document.createElement("div");
    detail.className = "schedule-detail";
    detail.textContent = row.note;
    main.append(detail);
  }
  el.append(
    main,
    janitorButton(row.disabled ? "Enable" : "Disable", () => janitorAct(page, () =>
      sendJanitor(page.reviewer, page.queue, "PUT", "/inventory", { rows: [{
        kind: row.kind, name: row.name, disabled: !row.disabled, was: { kind: row.kind, name: row.name },
      }] })), "link-btn"),
    janitorButton("Edit", () => {
      page.edit = { kind: row.kind, name: row.name, note: row.note, was: { kind: row.kind, name: row.name } };
      paintJanitor(page);
    }, "link-btn"),
    janitorButton("Remove", async () => {
      if (!confirm(`Remove ${row.name} from the inventory?`)) return;
      await janitorAct(page, () => sendJanitor(page.reviewer, page.queue, "PUT", "/inventory",
        { removed: [{ kind: row.kind, name: row.name }] }));
    }, "link-btn"),
  );
  return el;
}

function inventoryForm(page) {
  const { edit } = page;
  const el = document.createElement("div");
  el.className = "inventory-row";
  const input = (label, key) => {
    const i = document.createElement("input");
    i.type = "text";
    i.value = edit[key] || "";
    i.placeholder = label;
    i.setAttribute("aria-label", label);
    i.addEventListener("input", () => { edit[key] = i.value; });
    return i;
  };
  const close = () => { page.edit = null; paintJanitor(page); };
  el.append(
    repeatSelect("Kind", [["area", "area"], ["concept", "concept"]], edit.kind,
      (v) => { edit.kind = v; }, () => {}, false),
    input("Path or concept", "name"),
    input("Note", "note"),
    janitorButton("Save row", () => janitorAct(page, async () => {
      const result = await sendJanitor(page.reviewer, page.queue, "PUT", "/inventory", { rows: [edit] });
      if (result) page.edit = null;
      return result;
    })),
    janitorButton("Cancel", close),
  );
  return el;
}
