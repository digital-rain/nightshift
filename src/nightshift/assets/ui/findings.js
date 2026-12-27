// The FINDINGS section of Up Next: what the Janitor and the Quant review found,
// held until the operator promotes or removes it. Also the two sections' folding, and the page
// opened on a finding. Loaded before app.js and shares its globals.

// The built-in reviewers, by the id of their schedule. Each has its own settings,
// inventory and runs, and all of them report to FINDINGS.
const REVIEWERS = {
  __proto__: null,  // looked up with any schedule's id
  _janitor: {
    id: "_janitor", key: "janitor", title: "Janitor", name: "the Janitor",
    about: "Reviews this playlist's repository on a schedule. What it finds waits in FINDINGS, on Up Next, until you promote it.",
    quota: "Bugs per run",
  },
  _quant: {
    id: "_quant", key: "quant", title: "Quant review", name: "the Quant review",
    about: "Checks the numbers in this playlist's repository on a schedule, as a senior quant would: formulas, pricing, EV and R, "
      + "options, scenarios, projections, models and research. What it finds waits in FINDINGS, on Up Next, tagged Quant review. "
      + "To include research kept in a database, name a read-only API for it in the extra instructions.",
    quota: "Findings per run",
  },
};
const FINDING_DRAG = "application/x-nightshift-finding";

// `queueParam` leaves the main queue out, which the server reads as "the focused
// one". These pages can show another queue, so they always name theirs.
function namedQueue(queue = state.activePlaylist) {
  return `?queue=${encodeURIComponent(queue || "")}`;
}

function noFindings() {
  return { findings: [], reviewers: [] };
}

async function loadFindings() {
  try {
    // A manager not yet restarted since an update may leave out newer keys.
    state.findings = { ...noFindings(), ...await getJSON(`/api/findings${namedQueue()}`) };
  } catch { state.findings = noFindings(); }
  const present = new Set(state.findings.findings.map((f) => f.name));
  for (const name of [...state.selectedFindings]) {
    if (!present.has(name)) state.selectedFindings.delete(name);
  }
}

// ----- folding -------------------------------------------------------------

// One per section: [localStorage key, header button, folded part, header controls].
const FOLDS = {
  next: ["nightshift-fold-next", "queue-fold", "queue-list", "queue-actions"],
  findings: ["nightshift-fold-findings", "findings-fold", "findings-list", "findings-actions"],
};

function isFolded(section) {
  return localStorage.getItem(FOLDS[section][0]) === "1";
}

function syncFold(section) {
  const [, head, list, actions] = FOLDS[section];
  const folded = isFolded(section);
  $(head).setAttribute("aria-expanded", folded ? "false" : "true");
  $(list).hidden = folded;
  $(actions).hidden = folded;
}

// Folding drops the section's selection, so Delete never acts on hidden rows.
function toggleFold(section) {
  localStorage.setItem(FOLDS[section][0], isFolded(section) ? "0" : "1");
  if (section === "next") clearTaskSelection();
  else state.selectedFindings.clear();
  renderQueue();
}

// ----- selection -----------------------------------------------------------

// Only one of the two lists has a selection at a time.
function clearTaskSelection() {
  state.selectedTasks.clear();
  state.selectedTask = null;
}

function selectFinding(name, { extend = false } = {}) {
  clearTaskSelection();
  const chosen = state.selectedFindings;
  if (!extend) {
    chosen.clear();
    chosen.add(name);
  } else if (!chosen.delete(name)) {
    chosen.add(name);
  }
  renderQueue();
}

// The selection in list order, or every finding shown.
function findingTargets() {
  const names = state.findings.findings.map((f) => f.name);
  const chosen = names.filter((n) => state.selectedFindings.has(n));
  return chosen.length ? chosen : names;
}

// What the header's Promote moves: the selection as it is, since picking a row is
// a choice, but of the whole list only what does not wait for a decision.
function promotable() {
  if (state.selectedFindings.size) return findingTargets();
  return state.findings.findings.filter((f) => !f.needs_decision).map((f) => f.name);
}

// Keys while findings are selected. True when the key was used here.
function findingsKeydown(e) {
  if (state.view !== "queue" || !state.selectedFindings.size) return false;
  e.preventDefault();
  if (e.key === "Delete" || e.key === "Backspace") {
    removeFindings(findingTargets());
  } else if (e.key === "Enter") {
    openFinding(findingTargets()[0]);
  } else {
    const names = state.findings.findings.map((f) => f.name);
    const [first] = findingTargets();
    const next = names.indexOf(first) + (e.key === "ArrowDown" ? 1 : -1);
    selectFinding(names[Math.max(0, Math.min(names.length - 1, next))]);
  }
  return true;
}

// ----- the list ------------------------------------------------------------

function renderFindings() {
  renderList("findings", renderFindingsNow);
}

function renderFindingsNow() {
  const { findings, reviewers } = state.findings;
  $("findings-section").hidden = !reviewers.some((r) => r.on) && !findings.length;
  $("findings-count").textContent = findings.length ? `(${findings.length})` : "";
  const ul = $("findings");
  ul.innerHTML = "";
  for (const item of findings) ul.append(findingRow(item));
  $("findings-empty").hidden = findings.length > 0;
  $("findings-empty").textContent = findingsEmptyText(state.findings);
  const n = state.selectedFindings.size;
  const targets = findingTargets();
  const waiting = findings.filter((f) => f.needs_decision && targets.includes(f.name));
  const unanswered = waiting.filter((f) => !f.recommendation).length;
  const promote = $("findings-promote"), accept = $("findings-accept-promote");
  promote.textContent = n ? `Promote (${n})` : "Promote all";
  promote.title = n || !waiting.length ? "Move to the end of UP NEXT"
    : `Move to the end of UP NEXT, except the ${waiting.length} waiting for a decision`;
  promote.disabled = !promotable().length;
  accept.textContent = n ? `Accept and Promote (${n})` : "Accept and Promote all";
  accept.disabled = waiting.length === unanswered;
  accept.title = accept.disabled ? "No recommended decision to accept"
    : "Accept the recommended decisions, and move to the end of UP NEXT"
      + (unanswered ? `. ${unanswered} with no recommendation will stay here` : "");
  $("findings-remove").textContent = n ? `Remove (${n})` : "Clear all";
  $("findings-remove").disabled = !findings.length;
  syncRunButton(runnable(reviewers));
  syncFold("findings");
}

// The reviewers that Run now is for: those that are on, or else any set up.
function runnable(reviewers) {
  const ready = reviewers.filter((r) => r.timing);
  return ready.some((r) => r.on) ? ready.filter((r) => r.on) : ready;
}

// "Run now", or what the run that is already in the queue is doing.
function runLabel({ timing: { open_run: run } }) {
  if (!run || run.failed) return "Run now";
  return run.waiting === "running" ? "Running…" : "Run queued";
}

// With one reviewer the button is about its run; with more it opens a menu.
function syncRunButton(ready) {
  const button = $("findings-run");
  button.hidden = !ready.length;
  if (!ready.length) return;
  const labels = ready.map(runLabel);
  button.disabled = !labels.includes("Run now");
  if (ready.length > 1) {
    button.textContent = button.disabled ? "Runs queued" : "Run now…";
    button.title = ready.map((r, i) => `${REVIEWERS[r.id].title}: ${
      labels[i] === "Run now" ? "ready" : scheduleState(r.timing)[0]}`).join("\n");
    return;
  }
  const [{ id, timing }] = ready;
  button.textContent = labels[0];
  button.title = timing.open_run ? scheduleState(timing)[0] : `Start a ${REVIEWERS[id].title} run now`;
}

function runFromFindings(e) {
  e.stopPropagation();  // or the click would close the menu it opens
  const ready = runnable(state.findings.reviewers);
  if (ready.length === 1) return runReviewNow(ready[0]);
  openActionMenu($("findings-run").getBoundingClientRect(), ready
    .filter((r) => runLabel(r) === "Run now")
    .map((r) => [REVIEWERS[r.id].title, () => runReviewNow(r)]));
}

async function runReviewNow({ id, timing: { open_run: run } }) {
  const queue = state.activePlaylist;
  // A failed run is in the way: its page section has Resume.
  if (run && run.failed) { openJanitor(REVIEWERS[id], queue); return; }
  $("findings-run").disabled = true;
  await sendJanitor(REVIEWERS[id], queue, "POST", "/run", {});
  await loadQueue();
}

// What an empty section says: the last run, the next one, and where findings go,
// for each reviewer that is on. Named when there is more than one.
function findingsEmptyText({ reviewers }) {
  const on = reviewers.filter((r) => r.on);
  if (on.length < 2) return on.map((r) => reviewerText(r)).join("");
  return `No findings waiting. ${on.map((r) => `${REVIEWERS[r.id].title}: ${reviewerText(r, true)}`).join(" ")}`;
}

function reviewerText({ last_run: last, timing, auto_promote: auto }, short = false) {
  const parts = [];
  if (!last) {
    parts.push("No run has reported yet.");
  } else {
    const what = last.survey ? "surveyed the repository"
      : `reviewed ${last.rows.map((r) => r.name).join(", ")}`;
    parts.push(`${short ? "" : "No findings waiting. "}The last run ${what} (${formatWhen(last.at)}).`);
  }
  if (timing) {
    const [text, attention] = scheduleState(timing);
    if (attention || timing.held || timing.open_run) parts.push(`${text}.`);
    else if (timing.active && timing.next.length) {
      parts.push(`Next run ${formatSlot(timing.next[0], timing.timezone)}.`);
    }
  }
  if (auto) parts.push("Auto-promote is on, so findings go straight to UP NEXT.");
  return parts.join(" ");
}

function smallBadge(text, title, cls = "") {
  const badge = document.createElement("span");
  badge.className = `badge ${cls}`.trim();
  badge.textContent = text;
  badge.title = title;
  return badge;
}

function decisionBadge() {
  return smallBadge("Needs decision",
    "The brief asks a question. Accept its recommended answer, or write your own there "
    + "and mark it as decided.", "schedule-attention");
}

const REVIEW_BADGES = {
  thermo: ["Thermo", "Found by the second, stricter review"],
  cleanup: ["Cleanup", "Found by the cleanup review: code to delete, merge, simplify or split"],
  quant: ["Quant review", "Found by the Quant review: a number, formula, model or conclusion that is wrong", "quant"],
};

function reviewBadge(review) {
  return smallBadge(...REVIEW_BADGES[review]);
}

// The first line of the answer the brief recommends, under the row's title.
function recommendationLine(text) {
  const line = document.createElement("div");
  line.className = `finding-answer${text ? "" : " none"}`;
  line.textContent = text || "no recommendation";
  line.title = text ? `Recommended decision: ${text}` : "The brief recommends no answer to its question";
  return line;
}

function findingRow(item) {
  const li = document.createElement("li");
  li.className = "q-item finding-row";
  li.dataset.finding = item.name;
  li.title = "Click to select · shift-click to multi-select · double-click to open · Delete to remove";
  li.classList.toggle("selected", state.selectedFindings.has(item.name));

  const grip = document.createElement("span");
  grip.className = "q-grip";
  grip.title = "Drag to reorder, or to UP NEXT to promote";
  grip.setAttribute("aria-hidden", "true");
  grip.innerHTML = "&#8942;&#8942;";
  grip.draggable = true;
  grip.addEventListener("click", (e) => e.stopPropagation());
  grip.addEventListener("dragstart", (e) => {
    dragTask = null;
    const names = state.selectedFindings.has(item.name) ? findingTargets() : [item.name];
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData(FINDING_DRAG, JSON.stringify(names));
    li.classList.add("dragging");
  });
  grip.addEventListener("dragend", () => {
    li.classList.remove("dragging");
    clearDropMarks();
  });

  const main = document.createElement("div");
  main.className = "q-main";
  const title = document.createElement("div");
  title.className = "q-title";
  title.textContent = item.title;
  const where = document.createElement("div");
  where.className = "q-file";
  where.textContent = item.locations.join(", ");
  main.append(title);
  if (item.needs_decision) main.append(recommendationLine(item.recommendation));
  main.append(where);
  li.append(grip, main);

  if (item.new) li.append(smallBadge("New", "From the latest run", "now"));
  if (item.review) li.append(reviewBadge(item.review));
  if (item.needs_decision) li.append(decisionBadge());
  const more = document.createElement("button");
  more.type = "button";
  more.className = "q-menu-btn";
  more.textContent = ELLIPSIS_GLYPH;
  more.setAttribute("aria-label", "Finding actions");
  more.addEventListener("click", (e) => {
    e.stopPropagation();
    const anchor = more.getBoundingClientRect();
    if (!state.selectedFindings.has(item.name)) selectFinding(item.name);
    openFindingMenu(anchor, item);
  });
  li.append(more);
  li.addEventListener("click", (e) => selectFinding(item.name, { extend: e.shiftKey }));
  li.addEventListener("dblclick", () => openFinding(item.name));
  return li;
}

function openFindingMenu(anchor, item) {
  const targets = findingTargets();
  const suffix = targets.length > 1 ? ` (${targets.length})` : "";
  const undecided = state.findings.findings
    .filter((f) => f.needs_decision && targets.includes(f.name));
  const open = undecided.map((f) => f.name);
  const answered = undecided.filter((f) => f.recommendation).map((f) => f.name);
  const entry = (label, names, act) => (names.length
    ? [[`${label}${names.length > 1 ? ` (${names.length})` : ""}`, () => act(names)]] : []);
  openActionMenu(anchor, [
    ["Open", () => openFinding(item.name)],
    ...entry("Accept decision", answered, acceptDecisions),
    ...entry("Accept and Promote", answered, acceptAndPromote),
    ...entry("Mark as decided", open, markDecided),
    [`Promote${suffix}`, () => promoteFindings(targets)],
    [`Remove${suffix}`, () => removeFindings(targets)],
  ]);
}

// ----- actions -------------------------------------------------------------

async function promoteFindings(names, { before = null, queue = state.activePlaylist } = {}) {
  const { ok, data } = await sendJSON(
    `/api/findings/promote${namedQueue(queue)}`, "POST", { names, before });
  if (!ok) alert((data && data.error) || "could not promote");
  await loadQueue();
  return ok;
}

// The header's button: the whole list or selection in one step on the server,
// which leaves behind what has no recommendation to accept.
async function acceptAndPromoteAll(names) {
  const { ok, data } = await sendJSON(
    `/api/findings/accept-and-promote${namedQueue()}`, "POST", { names });
  if (!ok) alert((data && data.error) || "could not accept and promote");
  await loadQueue();
}

// The brief's question is answered: drop the tag, so it promotes ready to run.
async function markDecided(names, queue = state.activePlaylist) {
  for (const name of names) {
    const { ok, data } = await sendJSON(
      `/api/findings/${encodeURIComponent(name)}${namedQueue(queue)}`, "PUT",
      { needs_decision: false });
    if (!ok) { alert((data && data.error) || "could not mark as decided"); break; }
  }
  await loadQueue();
}

// Answer the brief's question with what it recommends; the brief then says so.
// `edits` is unsaved text from the finding's page, saved with it.
async function acceptDecisions(names, queue = state.activePlaylist, edits = {}) {
  let accepted = true;
  for (const name of names) {
    const { ok, data } = await sendJSON(
      `/api/findings/${encodeURIComponent(name)}${namedQueue(queue)}`, "PUT",
      { ...edits, accept_decision: true });
    if (!ok) {
      alert((data && data.error) || "could not accept the decision");
      accepted = false;
      break;
    }
  }
  await loadQueue();
  return accepted;
}

// True once accepted: if only the promotion is refused, the finding waits in
// FINDINGS as decided, and there is nothing left to accept.
async function acceptAndPromote(names, queue = state.activePlaylist, edits = {}) {
  if (!await acceptDecisions(names, queue, edits)) return false;
  await promoteFindings(names, { queue });
  return true;
}

async function removeFindings(names, queue = state.activePlaylist) {
  const what = names.length === 1 ? "this finding" : `these ${names.length} findings`;
  if (!confirm(`Remove ${what}? Later reviews will not report ${names.length === 1 ? "it" : "them"} again.`)) {
    return false;
  }
  const { ok, data } = await sendJSON(
    `/api/findings/remove${namedQueue(queue)}`, "POST", { names });
  if (!ok) alert((data && data.error) || "could not remove");
  await loadQueue();
  return ok;
}

// Put `moved` before the finding `before`, or last when it is null.
async function reorderFindings(moved, before) {
  const list = state.findings.findings;
  const rest = list.filter((f) => !moved.includes(f.name));
  const at = before === null ? rest.length : rest.findIndex((f) => f.name === before);
  rest.splice(at, 0, ...list.filter((f) => moved.includes(f.name)));
  state.findings.findings = rest;
  renderFindings();
  const { ok, data } = await sendJSON(
    `/api/findings/order${namedQueue()}`, "PUT", { names: rest.map((f) => f.name) });
  if (ok) return;
  alert((data && data.error) || "could not save the order");
  await loadQueue();
}

// ----- dragging ------------------------------------------------------------

function clearDropMarks() {
  for (const el of document.querySelectorAll(".drop-before, .drop-after, .drop-end")) {
    el.classList.remove("drop-before", "drop-after", "drop-end");
  }
}

// The row under the pointer and which half of it, or null off the rows.
function dropSpot(e, attribute) {
  const row = e.target.closest(`[data-${attribute}]`);
  if (!row) return null;
  const box = row.getBoundingClientRect();
  return { row, name: row.dataset[attribute], after: e.clientY > box.top + box.height / 2 };
}

// The name a drop goes before: the row, or the one after it. Null is the end.
function dropBefore(names, spot) {
  if (!spot) return null;
  return names[names.indexOf(spot.name) + (spot.after ? 1 : 0)] ?? null;
}

// Accept findings on `el`; `spotOf(event)` is where they would land, null for the end.
function acceptFindings(el, spotOf, onDrop) {
  el.addEventListener("dragover", (e) => {
    if (!e.dataTransfer.types.includes(FINDING_DRAG)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    clearDropMarks();
    const spot = spotOf(e);
    if (spot) spot.row.classList.add(spot.after ? "drop-after" : "drop-before");
    else el.classList.add("drop-end");
  });
  el.addEventListener("dragleave", (e) => {
    if (!el.contains(e.relatedTarget)) clearDropMarks();
  });
  el.addEventListener("drop", (e) => {
    const data = e.dataTransfer.getData(FINDING_DRAG);
    if (!data) return;
    e.preventDefault();
    clearDropMarks();
    onDrop(JSON.parse(data), spotOf(e));
  });
}

function wireFindings() {
  $("queue-fold").addEventListener("click", () => toggleFold("next"));
  $("findings-fold").addEventListener("click", () => toggleFold("findings"));
  $("findings-run").addEventListener("click", runFromFindings);
  $("findings-promote").addEventListener("click", () => promoteFindings(promotable()));
  $("findings-accept-promote").addEventListener("click", () => acceptAndPromoteAll(findingTargets()));
  $("findings-remove").addEventListener("click", () => removeFindings(findingTargets()));
  acceptFindings($("findings"), (e) => dropSpot(e, "finding"), (moved, spot) => {
    const names = state.findings.findings.map((f) => f.name);
    let before = dropBefore(names, spot);
    // Dropped on part of what is being moved: the next row that stays.
    while (before !== null && moved.includes(before)) before = names[names.indexOf(before) + 1] ?? null;
    reorderFindings(moved, before);
  });
  // A list sorted by priority has no positions to drop at.
  const taskSpot = (e) => (state.sortMode === "priority" ? null : dropSpot(e, "task"));
  acceptFindings($("queue-list"), taskSpot, (names, spot) =>
    promoteFindings(names, { before: dropBefore(state.queue.map((i) => i.task), spot) }));
  acceptFindings($("queue-head"), () => null, (names) => promoteFindings(names));
}

// ----- the page opened on a finding ----------------------------------------

function openFinding(name, queue = state.activePlaylist) {
  const back = pageBehind();
  clearDetailState();
  state.detailFinding = { name, queue };
  state.detailReturn = back;
  setView("detail");
}

// Decision — Needs decision | Decided, for a finding whose brief asks a question.
// Applied by Save or Promote, like the other fields on the page.
function decisionField(onChange) {
  const wrap = document.createElement("div");
  let undecided = true;
  const draw = () => {
    wrap.innerHTML = "";
    const set = (value) => () => { undecided = value; onChange(value); };
    const note = document.createElement("div");
    note.className = "ctl-note";
    note.textContent = undecided
      ? "The brief asks a question. ACCEPT its recommended answer, or write your own there and choose Decided. "
        + "Until then it is promoted disabled."
      : "It will be promoted ready to run.";
    wrap.append(labeledSegment("Decision", "Decision", false, draw, [
      ["Needs decision", () => undecided, set(true)],
      ["Decided", () => !undecided, set(false)],
    ]), note);
  };
  draw();
  return wrap;
}

async function renderFindingDetail() {
  const open = state.detailFinding;
  const url = `/api/findings/${encodeURIComponent(open.name)}${namedQueue(open.queue)}`;
  let brief = null;
  try { brief = await getJSON(url); } catch { /* shown as gone below */ }
  if (state.detailFinding !== open || state.view !== "detail") return;
  const body = $("detail-screen-body");
  body.innerHTML = "";
  $("detail-screen-title").textContent = brief ? brief.title : open.name;
  if (!brief) {
    const p = document.createElement("p");
    p.className = "empty";
    p.textContent = "This finding was promoted or removed.";
    body.append(p);
    return;
  }

  const meta = brief.frontmatter_raw;
  const pairs = [
    ["Status", "In FINDINGS: no worker takes it until it is promoted"],
    ["Found", formatWhen(meta.found_at)],
    ["Where", meta.locations || "—"],
  ];
  body.append(metaGrid(pairs));
  let undecided = !!meta.needs_decision;
  if (undecided) body.append(decisionField((value) => { undecided = value; }));
  body.append(
    playlistInfoField("Title", brief.title, "finding-title"),
    markdownField("Brief", brief.body, "finding-body", { rows: 16 }),
  );

  const err = document.createElement("p");
  err.className = "error detail-save-error";
  err.hidden = true;
  const save = async () => {
    const title = $("finding-title").value;
    const text = $("finding-body").value;
    const decided = !!meta.needs_decision && !undecided;
    if (title === brief.title && text === brief.body && !decided) return true;
    const { ok, data } = await sendJSON(url, "PUT",
      { title, body: text, ...(decided ? { needs_decision: false } : {}) });
    if (!ok) {
      err.textContent = (data && data.error) || "could not save the finding";
      err.hidden = false;
    }
    return ok;
  };
  const button = (text, cls, act) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = `btn ${cls}`.trim();
    b.textContent = text;
    b.addEventListener("click", async () => {
      b.disabled = true;
      const done = await act();
      b.disabled = false;
      if (done) closeDetailScreen();
    });
    return b;
  };
  const accepting = (act) => () => act([open.name], open.queue,
    { title: $("finding-title").value, body: $("finding-body").value });
  const accept = button("ACCEPT", "", accepting(acceptDecisions));
  const acceptPromote = button("Accept and Promote", "", accepting(acceptAndPromote));
  accept.disabled = acceptPromote.disabled = !meta.needs_decision || !brief.recommendation;
  accept.title = acceptPromote.title = !meta.needs_decision ? "No decision is required"
    : brief.recommendation ? `Accept the recommended decision: ${brief.recommendation}`
      : "The brief recommends no answer to its question";
  const actions = document.createElement("div");
  actions.className = "detail-actions";
  actions.append(
    button("Remove", "danger", () => removeFindings([open.name], open.queue)),
    err,
    accept,
    acceptPromote,
    button("Promote", "", async () =>
      await save() && promoteFindings([open.name], { queue: open.queue })),
    button("Save", "primary", async () => {
      const ok = await save();
      if (ok) await loadQueue();
      return ok;
    }),
  );
  body.append(actions);
}

// ----- a reviewer's run in History -----------------------------------------

// What the run reviewed, and links to what it found that still exists.
function janitorRunPanel(run, rec) {
  const { panel, body } = expando(REVIEWERS[rec.schedule].title, { open: true });
  const block = rec.workflow || {};
  const rows = (block.rows || []).map((r) => `${r.name} (${r.kind})`).join(", ");
  body.append(metaGrid([["Reviewed", block.survey ? "Survey of the repository" : rows || "—"]]));
  const queue = run.playlist === "main" ? null : run.playlist;
  Promise.all([
    getJSON(`/api/findings${namedQueue(queue)}`),
    getJSON(`/api/queue${namedQueue(queue)}`),
  ]).then(([held, tasks]) => {
    const links = [
      ...held.findings.filter((f) => f.found_by === rec.task)
        .map((f) => [f.title, () => openFinding(f.name, queue)]),
      ...tasks.filter((t) => t.found_by === rec.task)
        .map((t) => [`${t.title} (promoted)`, () => openTaskIn(t.task, queue)]),
    ];
    for (const [text, act] of links) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "link-btn";
      b.textContent = text;
      b.addEventListener("click", act);
      body.append(b);
    }
    if (!links.length) {
      const note = document.createElement("div");
      note.className = "ctl-note";
      note.textContent = "None of its findings is waiting in FINDINGS or UP NEXT.";
      body.append(note);
    }
  }).catch(() => { /* the rows above still stand */ });
  return panel;
}

// Where back goes from a page opened here: a page opened from another task's
// page goes where that one would have.
const pageBehind = () => (state.view === "detail" ? state.detailReturn : state.view);

// Open a task of another playlist, which needs that playlist focused. Its back
// arrow returns to the page the link was on.
async function openTaskIn(task, queue) {
  const back = pageBehind();
  if (state.activePlaylist !== queue) await activatePlaylist(queue, "queue");
  await openTaskDetail(task);
  if (state.view === "detail") state.detailReturn = back;
}
