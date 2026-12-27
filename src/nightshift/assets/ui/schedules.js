// Scheduled tasks: the form's Repeat control, the Scheduled tab of Up Next,
// and the detail pane opened on a schedule. Loaded before app.js and shares its
// globals (state, getJSON, sendJSON, queueParam, …), which exist by call time.
//
// `draft.repeat` is the form's timing: mode "never" is an ordinary task.

const REPEAT_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_LABELS = { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" };
const REPEAT_UNITS = [["m", "minutes"], ["h", "hours"], ["d", "days"], ["w", "weeks"]];

function defaultTimezone() {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
}

// Seed the control from a schedule's `timing` view, or a task (no timing).
function repeatFromTiming(timing) {
  const rule = (timing && timing.rule) || {};
  return {
    mode: rule.mode || "never",
    count: rule.count || 1,
    unit: rule.unit || "d",
    time: rule.time || "09:00",
    days: rule.days && rule.days.length ? [...rule.days] : [...REPEAT_DAYS],
    month_day: rule.month_day || null,
    timezone: (timing && timing.timezone) || defaultTimezone(),
    no_change: (timing && timing.no_change) || "success",
  };
}

function isRepeating(draft) {
  return !!draft.repeat && draft.repeat.mode !== "never";
}

// The rule string the server parses.
function repeatRule(repeat) {
  if (repeat.mode === "every") return `every ${repeat.count}${repeat.unit}`;
  if (repeat.month_day) return `monthly on ${repeat.month_day} at ${repeat.time}`;
  const days = REPEAT_DAYS.filter((d) => repeat.days.includes(d));
  return `${days.length === 7 ? "daily" : days.join(",")} at ${repeat.time}`;
}

function repeatPayload(draft) {
  return {
    schedule: repeatRule(draft.repeat),
    timezone: draft.repeat.timezone,
    no_change: draft.repeat.no_change,
  };
}

// The rule in words, for rows and headers.
function repeatWords(timing) {
  const rule = timing.rule;
  if (!rule) return timing.schedule || "No timing";
  if (rule.mode === "every") {
    const unit = REPEAT_UNITS.find(([u]) => u === rule.unit)[1];
    return rule.count === 1 ? `Every ${unit.slice(0, -1)}` : `Every ${rule.count} ${unit}`;
  }
  const when = `at ${rule.time} (${timing.timezone})`;
  if (rule.month_day) return `Monthly on day ${rule.month_day} ${when}`;
  if (rule.days.length === 7) return `Daily ${when}`;
  return `${rule.days.map((d) => DAY_LABELS[d]).join(", ")} ${when}`;
}

// Slots are shown in the schedule's own zone, which is where its rule is meant.
function formatSlot(iso, timezone) {
  return new Date(iso).toLocaleString(undefined, {
    weekday: "short", day: "numeric", month: "short",
    hour: "2-digit", minute: "2-digit", timeZone: timezone,
  });
}

// What stops this draft from repeating, or null.
function repeatConflict(draft) {
  if (draft.workflow) return "a workflow";
  if (draft.loop) return "Loop";
  if (draft.split) return "Split";
  if (draft.evergreen) return "Evergreen";
  if (draft.hasAttachments || (draft.pendingAttachments || []).length) return "attachments";
  return null;
}

function repeatControl(brief, draft, rerender, locked) {
  const wrap = document.createElement("div");
  wrap.className = "repeat-control";
  const owner = brief.frontmatter_raw && brief.frontmatter_raw.kind === "scheduled"
    ? brief.frontmatter_raw.schedule : null;
  if (owner) {
    const note = document.createElement("span");
    note.className = "ctl-note";
    note.textContent = "Created by ";
    const link = document.createElement("button");
    link.type = "button";
    link.className = "link-btn";
    link.textContent = REVIEWERS[owner] ? REVIEWERS[owner].name : owner;
    link.addEventListener("click", () => openScheduleDetail(owner));
    note.append(link, ". Changes here affect this run only.");
    wrap.append(note);
    return wrap;
  }

  const repeat = draft.repeat;
  const conflict = repeatConflict(draft);
  const blocked = () => !!conflict && !isRepeating(draft);
  const mode = (name) => [() => repeat.mode === name, () => { repeat.mode = name; }];
  const row = document.createElement("div");
  row.className = "settings-row";
  row.append(labeledSegment("Repeat", "Repeat", locked, rerender, [
    ["Never", ...mode("never")],
    ["Every…", ...mode("every"), blocked],
    ["At…", ...mode("at"), blocked],
  ]));
  wrap.append(row);
  const note = document.createElement("div");
  note.className = "ctl-note";
  if (conflict) {
    note.textContent = `Repeat can't be combined with ${conflict}.`;
    wrap.append(note);
  }
  // Never on a schedule adds a ready task, which has no due time to wait for.
  if (brief.timing && !isRepeating(draft) && !brief.timing.open_run && !draft.disabled) {
    note.textContent = "Saving makes this an ordinary task, which can start as soon as a worker is free.";
    wrap.append(note);
  }
  if (!isRepeating(draft)) return wrap;

  timingInputs(row, repeat, rerender, locked);
  row.append(repeatSelect("If nothing changes",
    [["success", "No changes is a success"], ["failure", "No changes is a failure"]],
    repeat.no_change, (v) => { repeat.no_change = v; }, rerender, locked));
  wrap.append(repeatNext(repeat));
  return wrap;
}

function repeatField(tag, props, onInput, rerender, locked) {
  const el = document.createElement(tag);
  el.className = "ctl-select";
  Object.assign(el, props, { disabled: locked });
  el.addEventListener("change", () => { onInput(el.value); rerender(); });
  return el;
}

function repeatSelect(label, options, value, onInput, rerender, locked) {
  const el = repeatField("select", { ariaLabel: label }, onInput, rerender, locked);
  for (const [val, text] of options) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = text;
    el.append(opt);
  }
  el.value = value;
  return el;
}

// The interval, or the days and time, and the zone.
function timingInputs(row, repeat, rerender, locked) {
  const field = (props, onInput) => repeatField("input", props, onInput, rerender, locked);
  const select = (label, options, value, onInput) =>
    repeatSelect(label, options, value, onInput, rerender, locked);
  if (repeat.mode === "every") {
    row.append(
      field({ type: "number", min: 1, value: repeat.count, ariaLabel: "Interval" },
        (v) => { repeat.count = Math.max(1, parseInt(v, 10) || 1); }),
      select("Unit", REPEAT_UNITS, repeat.unit, (v) => { repeat.unit = v; }),
    );
  } else {
    row.append(select("On", [["week", "On weekdays"], ["month", "On a day of the month"]],
      repeat.month_day ? "month" : "week",
      (v) => { repeat.month_day = v === "month" ? 1 : null; }));
    if (repeat.month_day) {
      row.append(field(
        { type: "number", min: 1, max: 31, value: repeat.month_day, ariaLabel: "Day of the month" },
        (v) => { repeat.month_day = Math.min(31, Math.max(1, parseInt(v, 10) || 1)); }));
    } else {
      row.append(labeledSegment("", "Weekdays", locked, rerender, REPEAT_DAYS.map((day) => [
        DAY_LABELS[day],
        () => repeat.days.includes(day),
        (on) => {
          const next = REPEAT_DAYS.filter((d) => (d === day ? on : repeat.days.includes(d)));
          if (next.length) repeat.days = next;  // at least one day stays chosen
        },
      ])));
    }
    row.append(field({ type: "time", value: repeat.time, ariaLabel: "Time" },
      (v) => { if (v) repeat.time = v; }));
  }
  const zones = typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : [];
  const zoneList = [...new Set([repeat.timezone, defaultTimezone(), "UTC", ...zones])];
  row.append(select("Timezone", zoneList.map((z) => [z, z]), repeat.timezone,
    (v) => { repeat.timezone = v; }));
}

// The line that lists the next slots, filled in when the server answers.
function repeatNext(repeat) {
  const next = document.createElement("div");
  next.className = "ctl-note repeat-next";
  previewRepeat(repeat).then((text) => { next.textContent = text; });
  return next;
}

async function previewRepeat(repeat) {
  const { timezone } = repeat;
  const schedule = repeatRule(repeat);
  const { ok, data } = await sendJSON("/api/schedules/preview", "POST", { schedule, timezone });
  if (!ok) return (data && data.error) || "This timing isn't valid.";
  return `Next: ${data.next.map((s) => formatSlot(s, timezone)).join(" · ")}`;
}

// --------------------------------------------------------------------------
// The Scheduled tab
// --------------------------------------------------------------------------

async function loadSchedules() {
  try {
    const list = await getJSON(`/api/schedules${queueParam()}`);
    state.schedules = Array.isArray(list) ? list : [];
  } catch { state.schedules = []; }
}

function setQueueTab(tab) {
  state.queueTab = tab;
  renderQueue();
}

// Show one of the two lists and keep both counts on the switch.
function renderQueueTabs(pending) {
  const scheduled = state.queueTab === "scheduled";
  const count = (n) => (n ? ` (${n})` : "");
  for (const [id, on, text] of [
    ["queue-tab-next", !scheduled, `Up Next${count(pending)}`],
    ["queue-tab-scheduled", scheduled, `Scheduled${count(state.schedules.length)}`],
  ]) {
    const btn = $(id);
    btn.textContent = text;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  }
  $("queue-next-pane").hidden = scheduled;
  $("queue-scheduled-pane").hidden = !scheduled;
  if (scheduled) renderSchedules();
}

function renderSchedules() {
  const ul = $("schedules");
  ul.innerHTML = "";
  $("schedules-empty").hidden = state.schedules.length > 0;
  for (const item of state.schedules) ul.append(scheduleRow(item));
}

// One line on what the schedule is doing: [text, needs attention]. `held` is why
// a reviewer may not start a run: too much open work, or every row disabled.
function scheduleState(item) {
  if (item.error) return [`Can't run: ${item.error}`, true];
  if (item.clock_ahead) return ["Its last run is dated in the future", true];
  const run = item.open_run;
  if (!item.active) {
    return item.paused_reason === "operator"
      ? ["Paused", false] : ["Paused: last run failed", true];
  }
  if (run && run.failed) return ["Last run failed", true];
  if (run && run.waiting === "running") return ["Running", false];
  if (run) return [`Waiting: ${run.waiting}`, false];
  if (item.held) return [item.held, false];
  if (item.playlist_disabled) return ["Waiting: the playlist is disabled", false];
  return ["Active", false];
}

const RUN_RESULTS = {
  landed: "Landed", no_change: "No changes", running: "Running", landing: "Landing",
  resolving: "Resolving", skipped: "Skipped", aborted: "Stopped", expired: "Expired",
};

function scheduleRow(item) {
  const li = document.createElement("li");
  li.className = "q-item schedule-row";
  const main = document.createElement("div");
  main.className = "schedule-main";
  const title = document.createElement("div");
  title.className = "q-title";
  title.textContent = item.title;
  const detail = document.createElement("div");
  detail.className = "schedule-detail";
  const parts = [repeatWords(item)];
  if (item.active && item.next.length) {
    parts.push(`Queued next ${formatSlot(item.next[0], item.timezone)}`);
  }
  detail.textContent = parts.join(" · ");
  main.append(title, detail);
  li.append(main);

  const last = item.runs[0];
  if (last) {
    const link = document.createElement("button");
    link.type = "button";
    link.className = "link-btn";
    link.textContent = RUN_RESULTS[last.state] || "Failed";
    link.title = "Open the last run";
    link.addEventListener("click", (e) => { e.stopPropagation(); openTaskDetail(last.task); });
    li.append(link);
  }
  const [text, attention] = scheduleState(item);
  const badge = document.createElement("span");
  badge.className = `badge${attention ? " schedule-attention" : ""}`;
  badge.textContent = text;
  li.append(badge);

  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "ghost-btn";
  toggle.textContent = item.active ? "Pause" : "Re-activate";
  toggle.addEventListener("click", (e) => {
    e.stopPropagation();
    if (REVIEWERS[item.id]) toggleJanitor(item);
    else if (item.active) scheduleAction(item, "pause");
    else resumeSchedule(item);
  });
  li.append(toggle);

  const more = document.createElement("button");
  more.type = "button";
  more.className = "q-menu-btn";
  more.textContent = ELLIPSIS_GLYPH;
  more.setAttribute("aria-label", "Schedule actions");
  more.addEventListener("click", (e) => {
    e.stopPropagation();
    openScheduleMenu(more.getBoundingClientRect(), item);
  });
  li.append(more);
  li.addEventListener("click", () => openScheduleDetail(item.id));
  return li;
}

function openScheduleMenu(anchor, item) {
  if (REVIEWERS[item.id]) {
    openActionMenu(anchor, janitorMenu(item));
    return;
  }
  const entries = [
    ["Run now", () => scheduleAction(item, "run")],
    ["Edit…", () => openScheduleDetail(item.id)],
  ];
  // Without this a failure pause ends by itself when the run later succeeds.
  if (!item.active && item.paused_reason !== "operator") {
    entries.push(["Keep paused", () => scheduleAction(item, "pause")]);
  }
  if (item.clock_ahead) entries.push(["Reset position", () => scheduleAction(item, "reset-position")]);
  entries.push(["Delete…", () => deleteSchedule(item)]);
  openActionMenu(anchor, entries);
}

// A row's "…" menu: `entries` are [label, action].
function openActionMenu(anchor, entries) {
  closeRowMenu();
  const menu = document.createElement("div");
  menu.className = "row-menu";
  menu.setAttribute("role", "menu");
  for (const [label, act] of entries) {
    const b = document.createElement("button");
    b.className = "row-menu-item";
    b.setAttribute("role", "menuitem");
    b.textContent = label;
    b.addEventListener("click", (e) => { e.stopPropagation(); closeRowMenu(); act(); });
    menu.append(b);
  }
  document.body.append(menu);
  rowMenuEl = menu;
  const box = menu.getBoundingClientRect();
  menu.style.left = `${Math.max(8, anchor.right - box.width)}px`;
  menu.style.top = `${Math.min(anchor.bottom + 4, window.innerHeight - box.height - 8)}px`;
}

function scheduleURL(id, action = "") {
  return `/api/schedules/${encodeURIComponent(id)}${action && `/${action}`}${queueParam()}`;
}

async function scheduleAction(item, action, body = {}) {
  const { ok, data } = await sendJSON(scheduleURL(item.id, action), "POST", body);
  if (!ok) { alert((data && data.error) || `could not ${action} this schedule`); return; }
  await loadQueue();
}

async function resumeSchedule(item) {
  const run = item.open_run;
  if (run && run.failed) {
    if (!confirm(
      `"${run.task}" is still failed. Delete it and re-activate the schedule?\n\n`
      + "To keep it, cancel, then fix or retry it: the schedule re-activates when it succeeds.",
    )) return;
    await scheduleAction(item, "resume", { delete_failed_run: true });
    return;
  }
  await scheduleAction(item, "resume");
}

async function deleteSchedule(item) {
  const tail = item.open_run ? ` Its current run, "${item.open_run.task}", stays in the playlist.` : "";
  if (!confirm(`Delete the schedule "${item.title}"?${tail}`)) return false;
  const { ok, data } = await sendJSON(scheduleURL(item.id), "DELETE");
  if (!ok) { alert((data && data.error) || "could not delete the schedule"); return false; }
  await loadQueue();
  return true;
}

// --------------------------------------------------------------------------
// The task form, opened on a schedule
// --------------------------------------------------------------------------

function openScheduleDetail(id) {
  if (REVIEWERS[id]) {
    openJanitor(REVIEWERS[id], state.activePlaylist);
    return;
  }
  clearDetailState();
  state.detailSchedule = id;
  state.detailReturn = "queue";
  setView("detail");
}

function renderScheduleDetail() {
  const id = state.detailSchedule;
  const body = $("detail-screen-body");
  const paint = (brief) => {
    if (state.detailSchedule !== id || state.view !== "detail") return;
    $("detail-screen-title").textContent = brief.title || id;
    body.innerHTML = "";
    body.append(taskDetailContent(brief, state.detailDraft, {
      scheduleId: id,
      rerender: () => paint(brief),
      isActive: () => state.detailSchedule === id && state.view === "detail",
    }));
  };
  getJSON(scheduleURL(id)).then((brief) => {
    if (state.detailSchedule !== id) return;
    if (!state.detailDraft) state.detailDraft = draftFromBrief(brief);
    paint(brief);
  }).catch((e) => {
    // A run outlives its schedule, so its links can lead here. Any other error
    // is transient: keep the current render.
    if (state.detailSchedule !== id || !/ -> 404\b/.test(e.message)) return;
    $("detail-screen-title").textContent = id;
    body.innerHTML = "";
    const p = document.createElement("p");
    p.className = "empty";
    p.textContent = "This schedule no longer exists.";
    body.append(p);
  });
}

// The read-only head of the pane: state, next slots and past runs.
function scheduleHead(timing) {
  const pairs = [
    ["Schedule", repeatWords(timing)],
    ["Status", scheduleState(timing)[0]],
    ["Next", timing.active && timing.next.length
      ? timing.next.map((s) => formatSlot(s, timing.timezone)).join(" · ") : "—"],
  ];
  const frag = document.createDocumentFragment();
  frag.append(metaGrid(pairs));
  if (!timing.runs.length) return frag;
  const past = expando("Past runs", { open: false });
  for (const run of timing.runs) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "link-btn";
    const when = run.finished_at ? ` · ${formatWhen(run.finished_at)}` : "";
    b.textContent = `${RUN_RESULTS[run.state] || "Failed"}${when}`;
    b.addEventListener("click", () => openTaskDetail(run.task));
    past.body.append(b);
  }
  frag.append(past.panel);
  return frag;
}
