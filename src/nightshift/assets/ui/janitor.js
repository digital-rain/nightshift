// The Janitor section of the playlist info page, and the Janitor's row in the
// Scheduled tab. Loaded before app.js and shares its globals.
//
// The switch, the buttons and the inventory act at once. The other settings are
// a draft, saved by the page's own Save or before any of those acts.

// What the open info page shows: {queue, data, draft, ask, edit}. `ask` is the
// repository the inventory describes when that has to be settled before turning
// on; `edit` is the inventory row being added or edited.
let janitorPage = null;
// Set by openJanitor for the section's first paint: {queue, ask}.
let janitorJump = null;

function janitorURL(queue, path = "") {
  return `/api/janitor${path}${namedQueue(queue)}`;
}

function openJanitor(queue, ask = null) {
  janitorJump = { queue, ask };
  openPlaylistInfo(queue ?? LIBRARY_QUEUE);
}

// Send a change that a still-failed run can block: ask, then delete it. Returns
// the new state, null when refused, or {ask} when the inventory's repository has
// to be settled first.
async function sendJanitor(queue, method, path, body) {
  const { ok, data } = await sendJSON(janitorURL(queue, path), method, body);
  if (ok) return data;
  if (data && data.inventory_repo) return { ask: data.inventory_repo };
  if (data && data.failed_run && !body.delete_failed_run) {
    if (!confirm(
      `"${data.failed_run}" is still failed. Delete it and re-activate the Janitor?\n\n`
      + "To keep it, cancel, then fix or retry it: the Janitor re-activates when it succeeds.",
    )) return null;
    return sendJanitor(queue, method, path, { ...body, delete_failed_run: true });
  }
  alert((data && data.error) || "could not change the Janitor");
  return null;
}

// ----- the Scheduled tab ---------------------------------------------------

async function toggleJanitor(item, on = !item.active) {
  const queue = state.activePlaylist;
  const resuming = on && item.paused_reason && item.paused_reason !== "operator";
  const result = resuming
    ? await sendJanitor(queue, "POST", "/resume", {})
    : await sendJanitor(queue, "PUT", "", { on });
  if (result && result.ask) openJanitor(queue, result.ask);
  else await loadQueue();
}

function janitorMenu(item) {
  const entries = [
    ["Run now", async () => {
      await sendJanitor(state.activePlaylist, "POST", "/run", {});
      await loadQueue();
    }],
    ["Edit…", () => openJanitor(state.activePlaylist)],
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

// Save the draft; returns the error to show, or null.
async function saveJanitorDraft() {
  const page = janitorPage;
  if (!page) return null;
  const changes = janitorChanges(page);
  if (!Object.keys(changes).length) return null;
  const { ok, data } = await sendJSON(janitorURL(page.queue), "PUT", changes);
  if (!ok) return (data && data.error) || "could not save the Janitor's settings";
  showJanitor(page, data);
  return null;
}

// Save the draft, then act. `act` returns what sendJanitor does.
async function janitorAct(page, act) {
  const error = await saveJanitorDraft();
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
  showJanitor(page, result.settings ? result : await getJSON(janitorURL(page.queue)));
}

function showJanitor(page, data) {
  page.data = data;
  page.draft = janitorDraft(data);
  paintJanitor(page);
}

// ----- the section ---------------------------------------------------------

function janitorSection(queue) {
  const section = document.createElement("section");
  section.className = "janitor-section";
  section.setAttribute("aria-label", "Janitor");
  janitorPage = null;
  getJSON(janitorURL(queue)).then((data) => {
    if (!section.isConnected) return;
    const jump = janitorJump && janitorJump.queue === queue ? janitorJump : null;
    janitorJump = null;
    janitorPage = { queue, section, ask: jump && jump.ask, edit: null };
    showJanitor(janitorPage, data);
    if (jump) section.scrollIntoView({ block: "start" });
  }).catch((e) => {
    section.append(janitorNote(`The Janitor's settings can't be shown: ${e.message}`));
  });
  return section;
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
  const { section, data, draft, queue } = page;
  const rerender = () => paintJanitor(page);
  section.innerHTML = "";
  const title = document.createElement("h3");
  title.className = "detail-h";
  title.textContent = "Janitor";
  section.append(title, janitorNote(
    "Reviews this playlist's repository on a schedule. What it finds waits in FINDINGS, on Up Next, until you promote it."));

  const send = (method, path, body) => () => sendJanitor(queue, method, path, body);
  const act = (method, path, body) => () => janitorAct(page, send(method, path, body));
  const blocked = !data.on && !!data.unavailable;
  const row = document.createElement("div");
  row.className = "settings-row";
  row.append(labeledSegment("", "Janitor", blocked, null, [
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

  const numbers = document.createElement("div");
  numbers.className = "janitor-numbers";
  numbers.append(
    janitorNumber(page, "areas_per_run", "Areas per run"),
    janitorNumber(page, "max_findings", "Findings per run"),
    janitorNumber(page, "max_open", "Stop when this many are open"),
    janitorField("Priority of promoted tasks", repeatSelect("Priority of promoted tasks",
      [["", "Not set"], ...[0, 1, 2, 3, 4, 5].map((p) => [String(p), `P${p}`])],
      draft.finding_priority === null ? "" : String(draft.finding_priority),
      (v) => { draft.finding_priority = v === "" ? null : Number(v); }, rerender, false)),
  );
  section.append(numbers);

  const auto = janitorField("Auto-promote", labeledSegment("", "Auto-promote", false, rerender, [
    ["Yes", () => draft.auto_promote, () => { draft.auto_promote = true; }],
    ["No", () => !draft.auto_promote, () => { draft.auto_promote = false; }],
  ]));
  const waiting = data.open.findings;
  if (waiting && !data.settings.auto_promote) {
    auto.append(janitorNote(
      `Also promotes the ${waiting === 1 ? "finding" : `${waiting} findings`} waiting now.`));
  }
  section.append(auto);

  const instructions = markdownField("Extra instructions", draft.instructions, "janitor-instructions",
    { rows: 4, placeholder: "added to the Janitor's standing instructions (markdown)" });
  instructions.querySelector("textarea").addEventListener("input", (e) => {
    draft.instructions = e.target.value;
  });
  section.append(instructions);

  if (data.removed) {
    const forget = janitorButton("Forget removed findings", async () => {
      if (confirm("The Janitor may then report them again. Forget them?")) {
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
    sendJanitor(page.queue, "PUT", "", { on: true, new_inventory: fresh }));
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
    const what = last.survey ? "Surveyed the repository"
      : `Reviewed ${last.rows.map((r) => r.name).join(", ")}`;
    const found = last.survey ? ""
      : `, ${last.findings} finding${last.findings === 1 ? "" : "s"}`;
    frag.append(janitorField("Last run", janitorButton(
      `${what} ${formatWhen(last.at)}${found}`, () => openTaskIn(last.task, queue), "link-btn")));
  }
  return frag;
}

// "29 areas, 4 runs a day: a full pass takes about 7 days".
function janitorPace({ inventory, pace }) {
  const areas = inventory.rows.length;
  if (!areas) return "No inventory yet: the first run surveys the repository";
  if (!pace) return `${areas} areas`;
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const tidy = (n) => Number(n.toFixed(1));
  const runs = pace.runs_per_day >= 1
    ? `${plural(tidy(pace.runs_per_day), "run")} a day`
    : `a run every ${plural(tidy(1 / pace.runs_per_day), "day")}`;
  return `${plural(areas, "area")}, ${runs}: a full pass takes about ${plural(Math.max(1, Math.round(pace.days)), "day")}`;
}

// ----- the inventory -------------------------------------------------------

function janitorInventory(page) {
  const { rows } = page.data.inventory;
  const { panel, body } = expando(`Inventory (${rows.length})`, { open: !!page.inventoryOpen || !!page.edit });
  panel.querySelector(".xpanel-head").addEventListener("click", () => {
    page.inventoryOpen = panel.classList.contains("open");
  });
  const same = (r) => page.edit && page.edit.was && page.edit.was.kind === r.kind && page.edit.was.name === r.name;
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

function inventoryRow(page, row) {
  const el = document.createElement("div");
  el.className = "inventory-row";
  const main = document.createElement("div");
  main.className = "schedule-main";
  const name = document.createElement("div");
  name.textContent = `${row.name} `;
  name.append(smallBadge(row.kind, row.kind === "area"
    ? "A path whose code and tests are reviewed" : "An idea that may have several implementations"));
  const detail = document.createElement("div");
  detail.className = "schedule-detail";
  const swept = row.last_swept ? `Reviewed ${formatWhen(row.last_swept)}` : "Never reviewed";
  detail.textContent = row.note ? `${swept} · ${row.note}` : swept;
  main.append(name, detail);
  el.append(
    main,
    janitorButton("Edit", () => {
      page.edit = { kind: row.kind, name: row.name, note: row.note, was: { kind: row.kind, name: row.name } };
      paintJanitor(page);
    }, "link-btn"),
    janitorButton("Remove", async () => {
      if (!confirm(`Remove ${row.name} from the inventory?`)) return;
      await janitorAct(page, () => sendJanitor(page.queue, "PUT", "/inventory",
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
      const result = await sendJanitor(page.queue, "PUT", "/inventory", { rows: [edit] });
      if (result) page.edit = null;
      return result;
    })),
    janitorButton("Cancel", close),
  );
  return el;
}
