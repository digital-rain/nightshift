"use strict";

const $ = (id) => document.getElementById(id);

// --------------------------------------------------------------------------
// Render guard: keep live-refresh from eating in-progress clicks
// --------------------------------------------------------------------------
// The list renderers rebuild their rows from scratch (innerHTML = ""), and they
// run both on the periodic poll and on every manager SSE lifecycle event. While
// a task is running those events arrive often, so a rebuild can swap a row's DOM
// node out from under the pointer between mousedown and mouseup — the browser
// only fires `click` when both land on the same element, so the click is
// silently dropped and the controls (change queue, the row "+"/"…"/chevron,
// add-task) feel unresponsive.
//
// While the pointer is held down inside an interactive list we defer any
// requested rebuild of that list until the gesture finishes, so the click can
// complete on a live node. Renders triggered by the user's own action (a real
// view switch, a selection change) still run immediately because they happen on
// pointerup/click, not during the press.
const guardedRenderers = new Map();   // container id -> render fn to replay on release
let pointerDownInList = false;
let pendingRenderReplay = false;

document.addEventListener("pointerdown", (e) => {
  pointerDownInList = !!(e.target && e.target.closest &&
    e.target.closest("#queue, #findings, #playlists, #now-body"));
}, true);

function releasePointerHold() {
  if (!pointerDownInList) return;
  pointerDownInList = false;
  if (!pendingRenderReplay) return;
  pendingRenderReplay = false;
  // Replay any rebuilds that were deferred during the gesture so the lists pick
  // up whatever changed while the pointer was held.
  for (const replay of guardedRenderers.values()) replay();
}
document.addEventListener("pointerup", releasePointerHold, true);
document.addEventListener("pointercancel", releasePointerHold, true);

// --------------------------------------------------------------------------
// Button wink: brief fill inversion on press for non-segmented buttons
// --------------------------------------------------------------------------
document.addEventListener("click", (e) => {
  const btn = e.target.closest("button");
  if (!btn || btn.disabled) return;
  if (btn.matches(".seg-opt, .mode-opt, .pf-opt, .navbtn")) return;
  if (btn.classList.contains("wink")) return;
  btn.classList.add("wink");
  setTimeout(() => btn.classList.remove("wink"), 300);
}, true);

// Run `build` to (re)render `container`, unless the user is mid-click inside an
// interactive list — in which case defer it to the next pointer release.
function renderList(containerId, build) {
  guardedRenderers.set(containerId, build);
  if (pointerDownInList) { pendingRenderReplay = true; return; }
  build();
}

const state = {
  view: "now",
  queue: [],
  sortMode: "manual",    // active queue's sort mode: "manual" (drag order) or "priority"
  hideDisabled: false,   // UP NEXT list: drop disabled tasks from the rows when true
  playPriorities: [],    // play-priority filter (0-5 levels allowed to play); [] = all
  runs: [],
  playlists: [],         // [{name, task_count, disabled}]
  showHidden: false,     // Playlists view: reveal disabled (hidden) playlists when true
  libraryCount: 0,       // main `.tasks` queue's task count (the "library" row)
  activePlaylist: null,  // focused queue: null = main `.tasks`, else playlist name
  player: { state: "idle", mode: "auto", now_playing: null, running: [], cursor: null, run_id: null, active_playlist: null, running_playlist: null },
  players: {},           // per-queue runner state keyed by queue ("main" | playlist name), fed by multiplexed SSE
  logCache: {},          // "runId/task" -> full text
  expandedLogs: new Set(),
  expandedFm: new Set(),
  currentRunId: null,
  selectedTask: null,    // selection anchor (cursor): the last task clicked, drives keyboard nav + detail target
  selectedTasks: new Set(), // multi-selection: every selected task id (shift-click extends it)
  detailScreenTask: null, // task open in the full-area editable detail pane (view "detail")
  detailHistory: null,   // { run, rec } when the detail pane shows a read-only history task
  schedules: [],         // the focused queue's schedules (/api/schedules)
  queueTab: "next",      // Up Next screen: "next" (tasks) or "scheduled"
  detailSchedule: null,  // schedule id open in the detail pane
  findings: noFindings(), // the focused queue's /api/findings payload
  selectedFindings: new Set(), // selected finding names; empty while tasks are selected
  detailFinding: null,   // { name, queue } of the finding open in the detail pane
  detailCreate: false,   // true when the detail pane is creating a new task (no file yet)
  createBrief: null,     // cached brief-shaped defaults (model options + flags) for create
  detailReturn: "now",   // view to return to when the detail pane's back is pressed
  detailDraft: null,     // buffered, unsaved edits for the open detail pane (discarded on back)
  detailDocumentsSummary: null, // /api/tasks/<id>/documents payload for the current detail pane
  libraryTasks: null,    // cached main-queue tasks for the Add-from "library" source
  addToTargets: [],      // task ids the Add-to-playlist picker will copy into the chosen queue
  repos: null,           // /api/repos payload (workspace, known repos, per-queue bindings, warnings)
  playlistInfoName: null, // playlist open in the full-area info pane (view "playlist-info")
  playlistInfoReturn: "playlists", // view the info pane was opened from; back and Save return there
  playlistInfoData: null, // loaded {name, repository, task_count} for the info pane
  expiredTasks: {},      // task id -> {reason, waiting_on} for this queue's briefs whose last run expired
  blockedTasks: {},      // task id -> {reason, state} for tasks blocked or quarantined by manager
  workflows: {},         // /api/workflows payload: {name: [ordered step ids]}
  selectedPlaylist: null,        // playlist-list cursor (name string, null = library)
  selectedPlaylists: new Set(),  // multi-selected playlist names (shift-click extends)
};

// Whether the shared analytics module is currently mounted on the stats page.
// Reset on explicit navigation to stats (so a queue switch reloads), left set
// across SSE refreshes (so the module keeps the operator's window/filter).
var _analyticsMounted = false;

const LIBRARY_QUEUE = "__library__";

// Transport glyphs for the Now box (borderless triangle / pause bars).
const PLAY_GLYPH = "\u25B6";          // ▶
const PAUSE_GLYPH = "\u275A\u275A";   // ❚❚

// Bottom-bar transport icons as SVGs sharing one 24×24 viewBox so play, pause,
// skip, and stop all center on the same axis (text glyphs don't align).
const PLAY_SVG = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 4v16l13-8z"/></svg>';
const PAUSE_SVG = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="4" width="3" height="16" rx="1"/><rect x="15" y="4" width="3" height="16" rx="1"/></svg>';

// Expando-panel disclosure chevron: points right when collapsed, rotates 90° to
// point down when open (the rotation lives in CSS, 150ms). Mirrors longitude's
// CollapsibleSection from the style guide, built on Nightshift's vanilla stack.
const CHEVRON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>';

// Playlist hide/unhide affordance: an eye (visible/unhide) and a crossed-out
// eye (hidden/hide). Same 24×24 stroked style as the other inline icons.
const EYE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7-11-7-11-7z"/><circle cx="12" cy="12" r="3"/></svg>';
const EYE_OFF_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';

// Build an expando panel: a section whose head is the whole toggle (chevron +
// UPPERCASE caption, with an optional right-aligned collapsed-state preview).
// Returns { panel, body } so callers fill the body; clicking the head shows or
// hides it. `open` sets the initial state. `accessory`, when given, is an
// interactive element pinned to the right of the head bar (outside the toggle
// button, so clicking it never opens/closes the panel); it is shown only while
// the panel is open, since it acts on the body's contents.
function expando(caption, { open = true, subtitle = "", accessory = null } = {}) {
  const panel = document.createElement("section");
  panel.className = "xpanel" + (open ? " open" : "");

  const head = document.createElement("button");
  head.type = "button";
  head.className = "xpanel-head";
  head.setAttribute("aria-expanded", open ? "true" : "false");

  const chev = document.createElement("span");
  chev.className = "xpanel-chev";
  chev.innerHTML = CHEVRON_SVG;
  const cap = document.createElement("span");
  cap.className = "xpanel-cap";
  cap.textContent = caption;
  const sub = document.createElement("span");
  sub.className = "xpanel-sub";
  sub.textContent = subtitle;
  sub.hidden = open || !subtitle;
  head.append(chev, cap, sub);

  const body = document.createElement("div");
  body.className = "xpanel-body";
  body.hidden = !open;

  // With an accessory, the head bar is a flex row holding the toggle button and
  // the accessory as siblings; without one, the button is the bar itself.
  let headHost = head;
  if (accessory) {
    accessory.classList.add("xpanel-accessory");
    accessory.hidden = !open;
    headHost = document.createElement("div");
    headHost.className = "xpanel-headrow";
    headHost.append(head, accessory);
  }

  head.addEventListener("click", () => {
    const isOpen = panel.classList.toggle("open");
    head.setAttribute("aria-expanded", isOpen ? "true" : "false");
    body.hidden = !isOpen;
    sub.hidden = isOpen || !subtitle;
    if (accessory) accessory.hidden = !isOpen;
  });

  panel.append(headHost, body);
  return { panel, body };
}

// --------------------------------------------------------------------------
// Execution-state vocabulary (one consistent set across every screen)
// --------------------------------------------------------------------------
// Maps the engine's raw task status to the media-player vocabulary and the CSS
// class that colours its pill.
const STATE_LABELS = {
  pending: "Queued",
  blocked: "Blocked",
  // An operator-disabled task is held out of scheduling indefinitely — it reads
  // as "Disabled" on the muted pill rather than the blue "Queued", so the row
  // needs no second badge to say the same thing.
  disabled: "Disabled",
  quarantined: "Quarantined",
  failed: "Failed",
  running: "Running",
  paused: "Paused",
  // A task whose resolved target repo isn't present in the workspace is paused
  // (auto-resumable), never failed — it reads as "Paused" with the warn pill.
  repo_unavailable: "Paused",
  // A task whose monitored repo has a failing CI run on main is held (auto-
  // resumable when CI goes green), never failed. "CI hold" names the state
  // (like the other labels here — Paused, Blocked — describe the state, not
  // the cause) while staying distinct from "Paused" so the operator can tell
  // the two pauses apart at a glance.
  ci_red: "CI hold",
  completed: "Completed",
  expired: "Expired",
  error: "Failed",
  stopped: "Cancelled",
  skipped: "Skipped",
  aborted: "Aborted",
};
function stateLabel(status) {
  return STATE_LABELS[status] || (status ? status[0].toUpperCase() + status.slice(1) : "—");
}
// The CSS class that colours a status pill. Most statuses map to a same-named
// class, but a few synonyms collapse onto a shared visual: `repo_unavailable`
// and `ci_red` (both paused, auto-resumable holds) reuse the `.status.paused`
// warn treatment. `blocked` (needs user action before it can run) reuses the
// error treatment.
function statusClass(status) {
  if (status === "repo_unavailable") return "paused";
  if (status === "ci_red") return "paused";
  if (status === "blocked") return "error";
  if (status === "failed") return "error";
  if (status === "quarantined") return "quarantined";
  return status || "running";
}
function statusPill(status) {
  const span = document.createElement("span");
  span.className = "status " + statusClass(status);
  span.textContent = stateLabel(status);
  return span;
}

// Build-status dot for a Playlists row (`playlistRow`, below): the bound
// repo's CI state at a glance. Unlike `statusPill`, the dot carries no visible
// text of its own, so colour can never be the only signal -- it always gets a
// `title` (hover) and `aria-label` (screen reader) spelling the state out,
// the same "colour plus a readable label" pattern `ciBadge`/`statusPill` use
// elsewhere. Five states: green/red mirror CI green/red, amber is PENDING (a
// run in flight), white is UNKNOWN (no runs yet, or `gh` couldn't answer),
// and gray is the fallback for `ci_state === null` -- either the playlist's
// repo isn't monitored, or it is but no CI row has been recorded yet.
function ciDot(ciState) {
  const dot = document.createElement("span");
  const cls = {
    green: "ci-dot-green",
    red: "ci-dot-red",
    pending: "ci-dot-amber",
    unknown: "ci-dot-white",
  }[ciState] || "ci-dot-gray";
  dot.className = "ci-dot " + cls;
  dot.setAttribute("role", "img");
  const label = ciState ? `CI ${ciState}` : "CI not monitored for this playlist";
  dot.title = label;
  dot.setAttribute("aria-label", label);
  return dot;
}

// Classified failure reasons (engine `failure_kind`) → short operator-facing
// labels, so History shows *why* a task failed without opening the log.
const CHART_PALETTE = ["stat-fill-c0", "stat-fill-c1", "stat-fill-c2", "stat-fill-c3", "stat-fill-c4", "stat-fill-c5"];

const FAILURE_LABELS = {
  merge_conflict: "merge conflict",
  merge_rejected: "merge rejected",
  validation_error: "validation",
  worker_error: "worker error",
  worker_launch: "worker launch",
  timeout: "timeout",
  aborted: "aborted",
  no_changes: "no changes",
};

// A small labelled chip for a failed task's classified reason. Returns null
// when there's nothing to show (succeeded, or no classified kind).
function failureBadge(kind) {
  const label = FAILURE_LABELS[kind];
  if (!label) return null;
  const span = document.createElement("span");
  span.className = "fail-badge fail-" + kind;
  span.textContent = label;
  return span;
}

// A task's preserved work can be finished via resolve when the squash-merge
// failed or when post-run validation failed (branch still holds the agent's work).
function isResolvable(task) {
  return (
    task.status === "error" &&
    (task.recoverable ||
      task.failure_kind === "merge_conflict" ||
      task.failure_kind === "merge_rejected" ||
      task.failure_kind === "validation_error")
  );
}

function resolveButtonLabel(rec) {
  return rec.failure_kind === "validation_error" ? "Revalidate & land" : "Resolve";
}

function appendResolveButton(actions, runId, task, rec) {
  const resolve = document.createElement("button");
  resolve.className = "btn primary btn-resolve";
  if (rec.failure_kind === "validation_error") {
    resolve.textContent = resolveButtonLabel(rec);
    resolve.title = (
      "Rebase the preserved branch onto main, re-run validate, and squash-land "
      + "the agent's work (no full re-run)."
    );
  } else {
    resolve.innerHTML = resolveButtonInner();
    resolve.title = "Resolve merge conflicts and land the preserved work.";
  }
  resolve.addEventListener("click", () => resolveTask(runId, task, resolve));
  actions.append(resolve);
}

// --------------------------------------------------------------------------
// API helpers
// --------------------------------------------------------------------------
async function getJSON(url) {
  const r = await fetch(url, { headers: { Accept: "application/json" } });
  if (!r.ok) {
    // Surface a clean HTTP error instead of letting r.json() choke on a
    // non-JSON error body (e.g. a 500's plain-text "Internal Server Error").
    const detail = (await r.text().catch(() => "")).trim();
    throw new Error(`${url} -> ${r.status}` + (detail ? `: ${detail.slice(0, 200)}` : ""));
  }
  return r.json();
}
async function sendJSON(url, method, body) {
  const r = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  return { ok: r.ok, status: r.status, data };
}

// Build a `?queue=<name>` query string from the client-side active playlist so
// queue-scoped requests carry the intended target explicitly rather than relying
// on the server's in-memory active-playlist state (which resets on restart).
function queueParam(q = state.activePlaylist) {
  return q ? `?queue=${encodeURIComponent(q)}` : "";
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// Inline Markdown on an already-escaped string: code spans, links, bold, italic.
// The input is HTML-escaped (so `<`/`>`/`"` are entities already), which keeps
// this safe — we only ever re-introduce a fixed set of tags. Links are limited
// to http(s)/mailto/relative targets so a `javascript:` URL can't sneak in.
function inlineMd(s) {
  // Split on code spans so emphasis/link rules never touch code contents: with a
  // capturing split the odd-indexed parts are the code, the even parts are prose.
  return s.split(/`([^`]+)`/).map((part, idx) => {
    if (idx % 2 === 1) return `<code>${part}</code>`;
    return part
      .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m, text, url) =>
        /^(https?:|mailto:)/i.test(url) || /^[/#]/.test(url)
          ? `<a href="${url}" target="_blank" rel="noopener noreferrer">${text}</a>`
          : m)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/__([^_]+)__/g, "<strong>$1</strong>")
      .replace(/\*([^*]+)\*/g, "<em>$1</em>")
      .replace(/(^|[^\w])_([^_]+)_(?=[^\w]|$)/g, "$1<em>$2</em>");
  }).join("");
}

// Minimal, dependency-free Markdown → HTML for the brief preview. The whole
// source is HTML-escaped up front, so no author-supplied markup survives; the
// block parser then emits a safe, fixed tag set (headings, lists, blockquotes,
// fenced code, rules, paragraphs) with inline formatting via inlineMd.
function renderMarkdown(src) {
  const lines = escapeHtml(src || "").split("\n");
  const out = [];
  let para = [];
  let list = null;   // { type: "ul" | "ol", items: [] }
  let quote = [];

  const closePara = () => {
    if (para.length) { out.push(`<p>${inlineMd(para.join("<br>"))}</p>`); para = []; }
  };
  const closeList = () => {
    if (list) {
      const items = list.items.map((it) => `<li>${inlineMd(it)}</li>`).join("");
      out.push(`<${list.type}>${items}</${list.type}>`);
      list = null;
    }
  };
  const closeQuote = () => {
    if (quote.length) { out.push(`<blockquote>${inlineMd(quote.join("<br>"))}</blockquote>`); quote = []; }
  };
  const closeAll = () => { closePara(); closeList(); closeQuote(); };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];

    // Fenced code block — copy verbatim until the closing fence (or EOF).
    const fence = line.match(/^\s*(`{3,}|~{3,})/);
    if (fence) {
      closeAll();
      const marker = fence[1][0];
      const buf = [];
      const close = new RegExp(`^\\s*\\${marker}{3,}\\s*$`);
      for (i++; i < lines.length && !close.test(lines[i]); i++) buf.push(lines[i]);
      out.push(`<pre><code>${buf.join("\n")}</code></pre>`);
      continue;
    }
    if (/^\s*$/.test(line)) { closeAll(); continue; }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) { closeAll(); out.push("<hr>"); continue; }

    const h = line.match(/^\s*(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (h) { closeAll(); out.push(`<h${h[1].length}>${inlineMd(h[2])}</h${h[1].length}>`); continue; }

    const bq = line.match(/^\s*&gt;\s?(.*)$/);  // `>` is escaped to `&gt;`
    if (bq) { closePara(); closeList(); quote.push(bq[1]); continue; }
    closeQuote();

    const ul = line.match(/^\s*[-*+]\s+(.*)$/);
    const ol = ul ? null : line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (ul || ol) {
      closePara();
      const type = ul ? "ul" : "ol";
      if (!list || list.type !== type) { closeList(); list = { type, items: [] }; }
      list.items.push((ul || ol)[1]);
      continue;
    }
    closeList();
    para.push(line.trim());
  }
  closeAll();
  return out.join("\n");
}

// --------------------------------------------------------------------------
// Theme
// --------------------------------------------------------------------------
const THEME_KEY = "nightshift-theme";
function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
}
function initTheme(defaultTheme) {
  let theme = localStorage.getItem(THEME_KEY);
  if (!theme) {
    theme = defaultTheme
      || (window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
  }
  applyTheme(theme);
}

// --------------------------------------------------------------------------
// Navigation (Home / Now / Queue / Playlists / History)
// --------------------------------------------------------------------------
function setView(view) {
  // Home is an action, not a screen: it returns to the main `.tasks` queue and
  // shows Now.
  if (view === "home") {
    activatePlaylist(null);
    return;
  }
  state.view = view;
  document.body.setAttribute("data-view", view);
  // The full-area detail takeover (used for both editing and creating a task)
  // is a sub-view of Now: keep Now/Home lit while it's open (it has no nav tab).
  // The Stats page is likewise a sub-view of History — keep History lit.
  let navView = view;
  if (view === "detail") navView = "now";
  else if (view === "stats") navView = "history";
  // The playlist-info takeover is a sub-view of the page that opened it.
  else if (view === "playlist-info") navView = state.playlistInfoReturn;
  for (const b of document.querySelectorAll("#bottomnav .navbtn")) {
    let on = b.dataset.view === navView;
    if (b.dataset.view === "home") on = state.activePlaylist === null && navView === "now";
    b.classList.toggle("active", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  }
  if (view === "now") renderNow();
  else if (view === "queue") renderQueue();
  else if (view === "playlists") renderPlaylists();
  else if (view === "history") renderHistory();
  else if (view === "stats") { _analyticsMounted = false; renderStats(); }
  else if (view === "repos") { renderRepos(); loadRepos(); }
  else if (view === "detail") renderDetailScreen();
  else if (view === "playlist-info") renderPlaylistInfo();
  // Workflow editor screens (workflow-editor spec §5) live in
  // workflow-editor.js, loaded after this file.
  else if (view === "workflows") renderWorkflowsScreen();
  else if (view === "workflow-editor") renderWorkflowEditor();
  else if (view === "prompt-editor") renderPromptEditor();
}

// --------------------------------------------------------------------------
// Transport
// --------------------------------------------------------------------------
function getMode() {
  const active = document.querySelector("#mode .mode-opt.active");
  return active ? active.dataset.mode : "auto";
}
function setMode(mode) {
  const group = $("mode");
  if (!group) return;
  for (const b of group.querySelectorAll(".mode-opt")) {
    const on = b.dataset.mode === mode;
    b.classList.toggle("active", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  }
}

async function transport(action, extra = {}, { follow = true } = {}) {
  // Drive the *focused* queue's runner by default (null → server falls back to
  // the focused queue); callers may target another queue via `extra.queue`.
  const body = { action, mode: getMode(), queue: state.activePlaylist, ...extra };
  const { data } = await sendJSON("/api/transport", "POST", body);
  if (data && data.state) ingestState(data);
  if (data && data.error) alert(data.error);
  // Run now on a brief that something still holds back: say so, or the click
  // looks like it did nothing.
  if (data && data.waiting_on) {
    alert(`It will run first once it can. Waiting: ${data.waiting_on.join("; ")}.`);
  }
  // Hitting play follows the run to the Now view, wherever it was triggered
  // from (bottom-bar, idle hero, a queue-row double-click). A selected task has
  // already moved the server cursor, so the run starts from there; this just
  // brings the focus to what's now playing. Pause/select/stop/skip stay put.
  // `follow: false` opts out, for controls whose whole point is to toggle in
  // place (the queue chrome's play/pause).
  if (follow && action === "play" && data && data.state === "playing") setView("now");
}

// The single play/pause control: pause while playing, otherwise play/resume.
function togglePlayPause() {
  transport(state.player.state === "playing" ? "pause" : "play");
}

// The same toggle, from the queue chrome's control. It drives the queue whose
// UP NEXT list is on screen (the focused queue, which is what `transport`
// targets by default) and deliberately does not follow the run to Now: the
// point of a control in this chrome is that Pause flips to Resume under your
// cursor while you keep watching the list.
function toggleQueuePlayPause() {
  transport(state.player.state === "playing" ? "pause" : "play", {}, { follow: false });
}

// The map key for a queue: "main" for the main `.tasks` queue, else its name.
// Mirrors the server's queue keying so SSE frames and the per-queue map align.
function focusedQueueKey() {
  return state.activePlaylist || "main";
}

// Fold one queue's runner state into the per-queue map (used for the Playlists
// "running" badges and the multi-queue running indicator).
function ingestQueueState(key, st) {
  if (!key) return;
  state.players[key] = { ...(state.players[key] || {}), ...st };
}

// Ingest a state payload from either /api/state (aggregate, carries a `queues`
// map) or a multiplexed SSE frame (single queue, carries a `queue` key). The
// focused queue's state drives the single-context view (Now/transport); other
// queues only update their per-queue card/badge.
function ingestState(data) {
  if (!data) return;
  if (data.queues && typeof data.queues === "object") {
    for (const [key, st] of Object.entries(data.queues)) ingestQueueState(key, st);
  }
  if (data.queue) {
    // A multiplexed SSE frame for one queue.
    ingestQueueState(data.queue, data);
    if (data.queue === focusedQueueKey()) updatePlayerState(data);
    else if (state.view === "playlists") renderPlaylists();
  } else if (data.queues && state.players[focusedQueueKey()]) {
    // An aggregate payload (/api/state, transport response): its flat fields
    // follow whichever queue is running, so drive the focused view from the
    // per-queue map instead (seeded just above) to stay queue-correct.
    applyFocusedState();
  } else {
    updatePlayerState(data);
  }
  renderRunningIndicator();
}

// Keys of every queue currently running (playing or paused).
function runningQueueKeys() {
  return Object.entries(state.players)
    .filter(([, p]) => p && (p.state === "playing" || p.state === "paused"))
    .map(([key]) => key);
}

// The "Now" nav button doubles as a cycler across the running queues' Now
// Playing pages. Off the Now screen it just lands there for the queue in focus.
// On the Now screen it advances to the next queue with a live run (wrapping);
// with no other running queue to move to, it stays put.
function cycleNow() {
  if (state.view !== "now") {
    setView("now");
    return;
  }
  const keys = runningQueueKeys();
  if (keys.length === 0) return;
  const current = focusedQueueKey();
  const idx = keys.indexOf(current);
  // Focused queue isn't running: step into the first running queue. Otherwise
  // advance to the next running queue, wrapping — but if it's the only one
  // running, there's nowhere else to go.
  let next;
  if (idx === -1) {
    next = keys[0];
  } else {
    next = keys[(idx + 1) % keys.length];
    if (next === current) return;
  }
  // Map the queue key back to the activate-by-name form (main → null).
  activatePlaylist(next === "main" ? null : next, "now");
}

// Surface concurrent runs in the brand sub-line: when more than one queue is
// running, append a "· N running" hint so it's clear work is happening on
// queues other than the one in focus.
function renderRunningIndicator() {
  const tag = $("brand-tag");
  if (!tag) return;
  const n = runningQueueKeys().length;
  let hint = tag.querySelector(".brand-running");
  if (n > 1) {
    if (!hint) {
      hint = document.createElement("span");
      hint.className = "brand-running";
      tag.append(hint);
    }
    hint.textContent = ` \u00b7 ${n} running`;
  } else if (hint) {
    hint.remove();
  }
}

// The open detail pane's task has just stopped running. If it is held now (Abort
// and Skip do that), say so in the pane's draft, which was filled in before: its
// Status control would show Ready, and saving would not lift the hold.
async function holdDetailDraft(task) {
  await loadBlocked();
  const hold = state.blockedTasks[task];
  if (!hold || hold.state !== "blocked") return;
  if (state.detailScreenTask !== task || !state.detailDraft) return;
  state.detailDraft.blocked = state.detailDraft.blockedInitial = true;
  if (state.view === "detail") renderDetailScreen();
}

function updatePlayerState(player, { detail = true } = {}) {
  const open = state.detailScreenTask;
  const wasRunning = open && isRunning(open);
  state.player = { ...state.player, ...player };
  if (player.run_id) state.currentRunId = player.run_id;
  // Seed the per-queue map from an aggregate payload so badges/indicator are
  // correct even before the next SSE frame for each queue arrives.
  if (player.queues && typeof player.queues === "object") {
    for (const [key, st] of Object.entries(player.queues)) ingestQueueState(key, st);
  }
  // Keep the active-playlist view in sync with authoritative server state.
  if ("active_playlist" in player) syncActivePlaylist(player.active_playlist);
  if (player.mode && !$("mode").contains(document.activeElement)) setMode(player.mode);
  // One play/pause toggle: shows pause while playing, play otherwise. Always
  // actionable (play starts/resumes; pause pauses).
  const playing = player.state === "playing";
  const playBtn = $("btn-play");
  playBtn.innerHTML = playing ? PAUSE_SVG : PLAY_SVG;
  playBtn.title = playing ? "Pause" : (player.state === "paused" ? "Resume" : "Play");
  playBtn.disabled = false;
  // Stop is honoured whenever something is running or paused — never gated.
  $("btn-stop").disabled = player.state === "idle";
  $("btn-skip").disabled = player.state === "idle";
  renderNow();
  renderQueue();
  // Keep the playlists screen's per-queue "running" badges live as runs start
  // and stop on queues other than the focused one.
  if (state.view === "playlists") renderPlaylists();
  if (detail && state.detailScreenTask && state.view === "detail") renderDetailScreen();
  if (wasRunning && !isRunning(open)) holdDetailDraft(open);
  // syncActivePlaylist may have reset the brand-tag text; re-apply the hint.
  renderRunningIndicator();
}

// Reflect the active queue in the brand sub-line so it's always clear which
// playlist the controls/queue/history operate on.
function syncActivePlaylist(name) {
  const changed = state.activePlaylist !== (name ?? null);
  state.activePlaylist = name ?? null;
  const tag = $("brand-tag");
  if (tag) {
    if (state.activePlaylist) {
      tag.textContent = `Playlist \u00b7 ${state.activePlaylist}`;
      tag.classList.add("playlist");
    } else {
      tag.textContent = "agent task runner";
      tag.classList.remove("playlist");
    }
  }
  if (changed && state.view === "playlists") renderPlaylists();
}

// Refresh the per-queue state map from the aggregate /api/state `queues` map,
// without disturbing the focused single-context view.
async function refreshQueues() {
  try {
    const agg = await getJSON("/api/state");
    if (agg && agg.queues) {
      for (const [k, st] of Object.entries(agg.queues)) ingestQueueState(k, st);
    }
  } catch { /* keep the last known per-queue states on a transient error */ }
}

// Drive the single-context view (Now/transport) from the *focused* queue's own
// runner state — not the aggregate flat state, which follows whichever queue is
// running. Falls back to idle when the focused queue has no state yet.
function applyFocusedState() {
  const st = state.players[focusedQueueKey()] || {
    state: "idle", now_playing: null, running: [], cursor: null, run_id: null,
    active_playlist: state.activePlaylist, running_playlist: null,
  };
  updatePlayerState(st);
}

// Catch up with runs that started or ended by themselves, so that a task a worker
// has just picked up reads as running (and can be aborted). An open detail pane
// is rebuilt only when its own task started or stopped running: a rebuild takes
// the cursor out of the field being typed in.
async function refreshPlayer() {
  await refreshQueues();
  const next = state.players[focusedQueueKey()];
  const key = (p) => JSON.stringify([
    p.state, p.now_playing, p.running_playlist, (p.running || []).map((r) => r.run_id),
  ]);
  if (!next || key(next) === key(state.player)) return;
  const task = state.detailScreenTask;
  const was = task && isRunning(task);
  updatePlayerState(next, { detail: false });
  if (task && state.view === "detail" && isRunning(task) !== was) renderDetailScreen();
}

// Sequence counter for activatePlaylist: only the most-recently-started call
// mutates state or applies setView. A rapid click→dblclick sequence, or a
// quick library-click then playlist-dblclick, can produce overlapping POSTs;
// the guard ensures the stale one is abandoned before it can overwrite the
// winning activation's state.
let _activationSeq = 0;

// Switch the active queue server-side, then refresh everything and land on a
// target view (Now by default; selecting a playlist row lands on the Queue).
async function activatePlaylist(name, targetView = "now") {
  const seq = ++_activationSeq;
  const { ok, data } = await sendJSON("/api/active", "POST", { playlist: name });
  if (!ok) {
    alert((data && data.error) || "could not switch queue");
    return;
  }
  // Abandon early if a newer activation started while the POST was in-flight,
  // BEFORE mutating any client state — a late-returning stale POST must not
  // overwrite the queue/activePlaylist that the winning activation already set.
  if (seq !== _activationSeq) return;
  syncActivePlaylist(name);
  state.selectedTask = null;
  state.selectedTasks = new Set();
  state.selectedFindings = new Set();
  document.body.classList.remove("has-detail");
  await Promise.all([loadQueue(), loadRuns(), refreshQueues()]);
  if (seq !== _activationSeq) return;
  applyFocusedState();
  setView(targetView);
}

// --------------------------------------------------------------------------
// Data loading
// --------------------------------------------------------------------------
async function loadQueue() {
  const qp = queueParam();
  const q = await getJSON(`/api/queue${qp}`);
  state.queue = Array.isArray(q) ? q : [];
  // The sort mode is per-queue (persisted in config.json) and drives both this
  // display and the engine's play order, so load it alongside the queue.
  try {
    const sort = await getJSON(`/api/queue/sort${qp}`);
    state.sortMode = (sort && sort.sort) || "manual";
  } catch { state.sortMode = "manual"; }
  // The play-priority filter is also per-queue (persisted in config.json) and
  // restricts which tasks play, so load it alongside the queue.
  try {
    const pp = await getJSON(`/api/queue/play-priorities${qp}`);
    state.playPriorities = (pp && Array.isArray(pp.priorities)) ? pp.priorities : [];
  } catch { state.playPriorities = []; }
  // Blocked-task state is needed to display correct status for dispatched tasks.
  await loadBlocked();
  await loadExpired();
  await loadSchedules();
  await loadFindings();
  refreshJanitor();
  renderPlayFilter();
  // When the main queue is active it *is* the library, so keep that row's count
  // in step with the queue we just loaded.
  if (state.activePlaylist === null) {
    state.libraryCount = state.queue.length;
    if (state.view === "playlists") renderPlaylists();
  }
  renderQueue();
  renderNow();
}

// Load blocked/quarantined task state from the manager so queue rows and the
// detail pane can distinguish "Blocked" vs "Quarantined" for tasks the manager
// can't dispatch.
async function loadBlocked() {
  try {
    const list = await getJSON("/api/blocked");
    const map = {};
    for (const b of (list || [])) {
      if (b.task) map[b.task] = {
        reason: b.blocked_reason || "",
        state: b.state || "blocked",
        failure_kind: b.failure_kind || "",
      };
    }
    state.blockedTasks = map;
  } catch {
    state.blockedTasks = {};
  }
}
// Briefs in the focused queue whose last run expired: why, and what the retry
// is waiting for. Setting the task to Ready, or a new run, takes it off the list.
async function loadExpired() {
  try {
    const list = await getJSON(`/api/expired${queueParam()}`);
    state.expiredTasks = Object.fromEntries((list || []).map((e) => [e.task, e]));
  } catch {
    state.expiredTasks = {};
  }
}

// The status a brief takes from its latest run. An expired run stays in History
// for good, but its brief is simply queued again once the operator sets Ready.
function statusFromRun(task, rec) {
  if (!rec) return "pending";
  if (rec.status === "expired" && !(task in state.expiredTasks)) return "pending";
  return rec.status;
}

// "Worker restarted…" plus what the retry is waiting for, as plain sentences.
function expiredLines(info) {
  const waits = info.waiting_on || [];
  return [
    `Last run expired: ${info.reason}.`,
    waits.length
      ? `Waiting to retry: ${waits.join("; ")}.`
      : "It will run again when a worker is free.",
  ];
}
// Workers page dismiss calls this after clearing a hold so queue-row badges
// drop without a full reload.
window.loadBlocked = loadBlocked;

// Toggle the active queue between manual (drag) order and priority sort,
// persist it, and reload so the display and the engine's play order agree.
async function toggleSortMode() {
  const next = state.sortMode === "priority" ? "manual" : "priority";
  const { ok, data } = await sendJSON(`/api/queue/sort${queueParam()}`, "PUT", { sort: next });
  if (!ok) {
    alert((data && data.error) || "could not change sort mode");
    return;
  }
  state.sortMode = (data && data.sort) || next;
  await loadQueue();
}

// Persist the play-priority filter for the active queue, then reload so the Now
// list/count and the engine's play set agree. ``next`` is an array of 0-5
// levels; [] clears the filter (play all priorities).
async function setPlayPriorities(next) {
  const { ok, data } = await sendJSON(
    `/api/queue/play-priorities${queueParam()}`, "PUT", { priorities: next });
  if (!ok) {
    alert((data && data.error) || "could not change play filter");
    return;
  }
  state.playPriorities =
    data && Array.isArray(data.priorities) ? data.priorities : [];
  renderPlayFilter();
  await loadQueue();
}

// Multi-select toggle for one priority level. Adding/removing a level from the
// current set; emptying the set falls back to "all".
function togglePlayPriority(level) {
  const set = new Set(state.playPriorities || []);
  if (set.has(level)) set.delete(level);
  else set.add(level);
  setPlayPriorities([...set].sort((a, b) => a - b));
}

// Render the header's [ALL|P0..P5] segmented multi-select to match the active
// filter. ALL is "on" only when no specific levels are selected.
function renderPlayFilter() {
  const wrap = $("play-filter");
  if (!wrap) return;
  const selected = new Set(state.playPriorities || []);
  const all = selected.size === 0;
  for (const opt of wrap.querySelectorAll(".pf-opt")) {
    const raw = opt.dataset.priority;
    const on = raw === "all" ? all : selected.has(Number(raw));
    opt.classList.toggle("on", on);
    opt.setAttribute("aria-pressed", on ? "true" : "false");
  }
}

async function loadRuns() {
  try {
    const raw = await getJSON("/api/runs");
    // The API returns one flat record per task-run. Normalise to the nested
    // { id, playlist, tasks:[] } shape the rest of the UI expects so that
    // renderHistory, latestRecordFor, and currentTaskRecord all work.
    state.runs = Array.isArray(raw) ? raw.map((r) => ({
      id: r.id,
      playlist: r.queue || "main",
      repo: r.repo,
      started_at: r.started_at,
      finished_at: r.finished_at,
      tasks: [r],
    })) : [];
  } catch { /* keep last known runs on transient error */ }
  renderHistory();
  if (state.view === "stats") renderStats();
  renderNow();
}

async function loadPlaylists() {
  state.playlists = await getJSON("/api/playlists");
  // The main `.tasks/` queue shows up as the "library" row on this screen. When
  // it's the active queue its tasks are already in `state.queue`; otherwise ask
  // the server for its count so the row stays accurate from any playlist.
  if (state.activePlaylist === null) {
    state.libraryCount = state.queue.length;
  } else {
    try {
      const m = await getJSON("/api/main/tasks");
      state.libraryCount = Array.isArray(m) ? m.length : 0;
    } catch { /* keep the last known count on a transient error */ }
  }
  // The row spinners and pause icons read the per-queue runner map, which is
  // otherwise only refreshed by this browser's own transport responses. Re-seed
  // it while this screen is up so a queue paused elsewhere — another browser,
  // or the failure policy quarantining a run — shows its pause icon here.
  if (state.view === "playlists") await refreshQueues();
  renderPlaylists();
  // The queue chrome's auto-import badge reads the row this call just
  // refreshed, so repaint it too -- otherwise toggling the switch on Repos
  // leaves the header stale until something else happens to re-render it.
  if (state.view === "queue") renderQueue();
}

// --------------------------------------------------------------------------
// Repos screen (multi-repo workspace)
// --------------------------------------------------------------------------
// The Repos page is a thin view over `GET /api/repos`: the read-only workspace
// path, the known-repos set (workspace children with a `.git`), and each
// queue's default-repo binding + availability. A Rescan button re-scans the
// workspace and auto-resumes any task paused because its repo was absent.

// Pull the repos payload into state, then refresh the Repos screen if it's the
// one on display. Kept resilient: a transient error leaves the last snapshot.
async function loadRepos() {
  try {
    state.repos = await getJSON("/api/repos");
  } catch { /* keep the last known repos on a transient error */ }
  if (state.view === "repos") renderRepos();
}

// The loaded workflow definitions, {name: {steps, source, shadows_shipped}}
// (workflow-editor spec §3), for the create pane's Workflow picker, the
// queue-row step badge (workflows spec §9), and the editor's list view.
async function loadWorkflows() {
  try {
    state.workflows = await getJSON("/api/workflows");
  } catch { /* workflows optional (older manager): keep the last known */ }
}

// The ordered step ids for one definition (tolerant of a missing name).
function workflowSteps(name) {
  const def = (state.workflows || {})[name];
  return (def && def.steps) || [];
}

// Read-only workflow artifacts viewer (spec §9): an expando that lazily fetches
// GET /api/tasks/<id>/artifacts on first open and renders each committed
// document as its own markdown sub-panel.
function artifactsPanel(task) {
  const { panel, body } = expando("Artifacts", { open: false });
  const head = panel.querySelector(".xpanel-head");
  let loaded = false;
  const load = async () => {
    if (loaded) return;
    loaded = true;
    body.textContent = "Loading\u2026";
    let data;
    try {
      data = await getJSON(`/api/tasks/${encodeURIComponent(task)}/artifacts${queueParam()}`);
    } catch {
      body.textContent = "Could not load artifacts.";
      loaded = false; // allow a retry on the next open
      return;
    }
    body.innerHTML = "";
    const arts = (data && data.artifacts) || {};
    const names = Object.keys(arts).sort();
    if (!names.length) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = "No artifacts yet.";
      body.append(empty);
      return;
    }
    for (const name of names) {
      const sub = expando(name, { open: false });
      const doc = document.createElement("div");
      doc.className = "detail-brief markdown-body";
      doc.innerHTML = renderMarkdown(arts[name] || "");
      sub.body.append(doc);
      body.append(sub.panel);
    }
  };
  if (head) head.addEventListener("click", () => {
    if (panel.classList.contains("open")) load();
  });
  return panel;
}

// Task documents — create/detail Documents panel.
// Paths (`docs:`) are primary; file attach (`attachments:`) is secondary.
// Draft carries paths; attachments load from `/api/tasks/<id>/documents`.
// Create buffers uploads in `draft.pendingAttachments` until after create.

const _docsPathsCache = new Map();

async function loadRepoPaths(repo, prefix = "") {
  if (!repo) return [];
  const key = `${repo}\u0000${prefix}`;
  if (_docsPathsCache.has(key)) return _docsPathsCache.get(key);
  try {
    const url = `/api/repos/${encodeURIComponent(repo)}/paths`
      + (prefix ? `?prefix=${encodeURIComponent(prefix)}` : "");
    const data = await getJSON(url);
    const rows = (data && data.paths) || [];
    _docsPathsCache.set(key, rows);
    return rows;
  } catch { return []; }
}

function _fmtShortSha(sha) {
  return sha ? String(sha).slice(0, 7) : "";
}

// Guess a chip's media type from its extension without touching the network.
// Only affects UI affordances (thumbnails, range field visibility); the
// backend re-sniffs on dispatch.
function _guessMediaFromPath(path) {
  const ext = String(path || "").toLowerCase().split(".").pop();
  return {
    md: "text/markdown", markdown: "text/markdown",
    txt: "text/plain", py: "text/x-python", js: "text/plain",
    ts: "text/plain", rs: "text/plain", go: "text/plain",
    json: "application/json", yaml: "application/yaml", yml: "application/yaml",
    png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg",
    gif: "image/gif", webp: "image/webp", pdf: "application/pdf",
  }[ext] || "text/plain";
}

function _mediaIsBinaryUi(media) {
  if (!media) return false;
  if (media.startsWith("text/")) return false;
  if (media === "application/json" || media === "application/yaml") return false;
  return true;
}

// The Documents section builder. `brief` gives us `frontmatter_raw` / task id;
// `draft` is the editable state; `opts.creating` toggles the "buffer uploads"
// flow. `opts.rerender` is the pane's re-render hook so a chip removal / new
// upload repaints without a full server round-trip.
function documentsPanel(brief, draft, opts = {}) {
  const { creating = false, rerender = () => {}, locked = false } = opts;
  const task = brief.task;
  const repo = (draft.repo || (brief.frontmatter && brief.frontmatter.repo)
    || (brief.effective_repo) || "");
  // Resolve the queue's repo from `state.repos` so a "no per-task override"
  // draft still lists the right autocomplete corpus.
  const queueRepo = (() => {
    const q = state.activePlaylist;
    const qe = (state.repos && state.repos.queues) || [];
    const row = qe.find((r) => r.queue === (q || "main"));
    return (row && row.repo) || null;
  })();
  const effectiveRepo = repo || queueRepo || "";

  const { panel, body } = expando("Documents", { open: false });
  body.classList.add("documents-panel");

  const chipList = document.createElement("div");
  chipList.className = "docs-chips";
  const drawChips = () => {
    chipList.innerHTML = "";
    draft.docs.forEach((doc, idx) => {
      chipList.append(_docsChip(doc, idx, draft, effectiveRepo, {
        locked,
        drift: (opts.summary && (opts.summary.docs || []).find(
          (d) => d.path === doc.path)),
        onChange: () => { drawChips(); },
        onRemove: () => { draft.docs.splice(idx, 1); drawChips(); },
      }));
    });
  };
  body.append(chipList);
  if (!locked) {
    body.append(_docsPathAdder(draft, effectiveRepo, () => drawChips()));
  }

  const attList = document.createElement("div");
  attList.className = "docs-attachments-list";
  const drawAttachments = () => {
    attList.innerHTML = "";
    const serverAtt = (opts.summary && opts.summary.attachments) || [];
    for (const row of serverAtt) {
      attList.append(_attachmentChip(row, task, {
        locked,
        onRemove: async () => {
          if (locked) return;
          if (!confirm(`Remove attachment "${row.name}"?`)) return;
          await sendJSON(
            `/api/tasks/${encodeURIComponent(task)}/attachments/${encodeURIComponent(row.name)}${queueParam()}`,
            "DELETE",
          );
          rerender();
        },
      }));
    }
    for (const pending of (draft.pendingAttachments || [])) {
      attList.append(_pendingAttachmentChip(pending, {
        onRemove: () => {
          draft.pendingAttachments = draft.pendingAttachments.filter(
            (p) => p !== pending);
          drawAttachments();
        },
      }));
    }
  };
  body.append(attList);
  if (!locked) {
    body.append(_attachmentAdder(task, draft, creating, {
      onAttached: () => { rerender(); },
      onBuffered: () => { drawAttachments(); },
    }));
  }

  drawChips();
  drawAttachments();
  return panel;
}

// One chip for a `docs:` path entry — path + short sha, drift badge, remove.
// Images show a thumbnail (`/api/repos/<repo>/blob?sha=`) fetched inline.
function _docsChip(doc, idx, draft, repo, opts = {}) {
  const chip = document.createElement("div");
  chip.className = "docs-chip docs-chip-path";
  const media = (opts.drift && opts.drift.media) || _guessMediaFromPath(doc.path);
  const sha = opts.drift && opts.drift.sha;
  const drifted = opts.drift && opts.drift.drifted === true;

  if (media.startsWith("image/") && sha && repo) {
    const img = document.createElement("img");
    img.className = "docs-chip-thumb";
    img.alt = "";
    img.src = `/api/repos/${encodeURIComponent(repo)}/blob?sha=${encodeURIComponent(sha)}`;
    img.addEventListener("click", () => _openLightbox(img.src, doc.path));
    chip.append(img);
  } else {
    const icon = document.createElement("span");
    icon.className = "docs-chip-icon";
    icon.textContent = _mediaIsBinaryUi(media) ? "📎" : "🔗";
    chip.append(icon);
  }

  const label = document.createElement("div");
  label.className = "docs-chip-label";
  label.innerHTML = `<span class="docs-chip-path">${escapeHtml(doc.path)}</span>`
    + (sha ? ` <span class="docs-chip-sha">@ ${_fmtShortSha(sha)}</span>` : "");
  chip.append(label);

  if (drifted) {
    const badge = document.createElement("span");
    badge.className = "docs-drift-badge";
    badge.textContent = "drifted";
    chip.append(badge);
    const repinBtn = document.createElement("button");
    repinBtn.type = "button";
    repinBtn.className = "btn docs-repin-btn";
    repinBtn.textContent = "Re-pin";
    repinBtn.addEventListener("click", async () => {
      const task = (state.detailScreenTask || null);
      if (!task) return;
      const { ok, data } = await sendJSON(
        `/api/tasks/${encodeURIComponent(task)}/docs/repin${queueParam()}`,
        "POST", { paths: [doc.path] },
      );
      if (!ok) { alert((data && data.detail) || "re-pin failed"); return; }
      opts.onChange();
      // Force a full re-render so the freshest drift state paints.
      if (state.detailScreenTask) renderDetailScreen();
    });
    chip.append(repinBtn);
  }

  // Range editor for text chips only.
  if (!_mediaIsBinaryUi(media) && !opts.locked) {
    const rangeInput = document.createElement("input");
    rangeInput.type = "text";
    rangeInput.className = "docs-chip-range";
    rangeInput.placeholder = "A-B";
    rangeInput.value = doc.range || "";
    rangeInput.addEventListener("input", () => {
      doc.range = rangeInput.value.trim() || undefined;
    });
    chip.append(rangeInput);
  }

  if (!opts.locked) {
    const rm = document.createElement("button");
    rm.type = "button";
    rm.className = "docs-chip-remove";
    rm.textContent = "×";
    rm.title = "Remove reference";
    rm.addEventListener("click", opts.onRemove);
    chip.append(rm);
  }
  return chip;
}

function _docsPathAdder(draft, repo, redraw) {
  const wrap = document.createElement("div");
  wrap.className = "docs-path-adder";
  const input = document.createElement("input");
  input.type = "text";
  input.className = "docs-path-input";
  input.placeholder = "repo path — @docs/a.md, @docs/b.md";
  input.setAttribute("list", "docs-path-suggestions");

  const list = document.createElement("datalist");
  list.id = "docs-path-suggestions";
  wrap.append(list);

  const stripAt = (s) => s.replace(/^@/, "");

  let timer = null;
  const refresh = () => {
    if (!repo) return;
    if (timer) clearTimeout(timer);
    timer = setTimeout(async () => {
      const last = input.value.split(",").pop().trim();
      const prefix = stripAt(last);
      const rows = await loadRepoPaths(repo, prefix);
      list.innerHTML = "";
      for (const row of rows.slice(0, 100)) {
        const opt = document.createElement("option");
        opt.value = row.path;
        list.append(opt);
      }
    }, 150);
  };
  input.addEventListener("input", refresh);
  input.addEventListener("focus", refresh);

  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "btn";
  btn.textContent = "Add";
  const commit = () => {
    const raw = input.value;
    const paths = raw.split(",").map((s) => stripAt(s.trim())).filter(Boolean);
    if (!paths.length) return;
    for (const path of paths) draft.docs.push({ path });
    input.value = "";
    redraw();
  };
  btn.addEventListener("click", commit);
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); commit(); }
  });

  wrap.append(input, btn);
  return wrap;
}

function _attachmentChip(row, task, opts = {}) {
  const chip = document.createElement("div");
  chip.className = "docs-chip docs-chip-attach";
  const media = row.media || _guessMediaFromPath(row.name);

  if (media.startsWith("image/") && row.present) {
    const img = document.createElement("img");
    img.className = "docs-chip-thumb";
    img.alt = "";
    img.src = `/api/tasks/${encodeURIComponent(task)}/docs/${encodeURIComponent(row.name)}${queueParam()}`;
    img.addEventListener("click", () => _openLightbox(img.src, row.name));
    chip.append(img);
  } else {
    const icon = document.createElement("span");
    icon.className = "docs-chip-icon";
    icon.textContent = "📎";
    chip.append(icon);
  }
  const label = document.createElement("div");
  label.className = "docs-chip-label";
  label.innerHTML = `<span class="docs-chip-path">${escapeHtml(row.name)}</span>`
    + (row.bytes ? ` <span class="docs-chip-sha">${_fmtBytes(row.bytes)}</span>` : "");
  chip.append(label);
  if (row.orphan) {
    const badge = document.createElement("span");
    badge.className = "docs-drift-badge";
    badge.textContent = "orphan";
    chip.append(badge);
  }
  if (!opts.locked) {
    const rm = document.createElement("button");
    rm.type = "button";
    rm.className = "docs-chip-remove";
    rm.textContent = "×";
    rm.title = "Remove attachment";
    rm.addEventListener("click", opts.onRemove);
    chip.append(rm);
  }
  return chip;
}

function _pendingAttachmentChip(pending, opts = {}) {
  const chip = document.createElement("div");
  chip.className = "docs-chip docs-chip-attach docs-chip-pending";
  const media = _guessMediaFromPath(pending.name);
  if (media.startsWith("image/")) {
    const img = document.createElement("img");
    img.className = "docs-chip-thumb";
    img.alt = "";
    img.src = pending.previewUrl || "";
    chip.append(img);
  } else {
    const icon = document.createElement("span");
    icon.className = "docs-chip-icon";
    icon.textContent = "📎";
    chip.append(icon);
  }
  const label = document.createElement("div");
  label.className = "docs-chip-label";
  label.innerHTML = `<span class="docs-chip-path">${escapeHtml(pending.name)}</span>`
    + ` <span class="docs-chip-sha">${_fmtBytes(pending.data.length)} · pending</span>`;
  chip.append(label);
  const rm = document.createElement("button");
  rm.type = "button";
  rm.className = "docs-chip-remove";
  rm.textContent = "×";
  rm.addEventListener("click", opts.onRemove);
  chip.append(rm);
  return chip;
}

function _attachmentAdder(task, draft, creating, opts = {}) {
  const wrap = document.createElement("div");
  wrap.className = "docs-attach-adder";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "btn";
  btn.textContent = "Choose file…";
  const input = document.createElement("input");
  input.type = "file";
  input.hidden = true;

  const handleFiles = async (fileList) => {
    for (const file of fileList) {
      const data = new Uint8Array(await file.arrayBuffer());
      if (creating) {
        // Buffer client-side; upload after task creation.
        const previewUrl = file.type.startsWith("image/")
          ? URL.createObjectURL(file) : null;
        draft.pendingAttachments = draft.pendingAttachments || [];
        draft.pendingAttachments.push({
          name: file.name, data, previewUrl,
        });
        opts.onBuffered && opts.onBuffered();
      } else {
        const url = `/api/tasks/${encodeURIComponent(task)}/attachments`
          + `?name=${encodeURIComponent(file.name)}`
          + (state.activePlaylist ? `&queue=${encodeURIComponent(state.activePlaylist)}` : "");
        const resp = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: data,
        });
        if (!resp.ok) {
          const j = await resp.json().catch(() => ({}));
          alert((j && j.detail) || `attach failed: ${resp.status}`);
          return;
        }
        opts.onAttached && opts.onAttached();
      }
    }
  };

  btn.addEventListener("click", () => input.click());
  input.addEventListener("change", () => {
    if (input.files && input.files.length) handleFiles(Array.from(input.files));
    input.value = "";
  });

  // Drag-and-drop + paste still work on the control (no hint text).
  wrap.addEventListener("dragover", (ev) => {
    ev.preventDefault();
    wrap.classList.add("docs-attach-drop");
  });
  wrap.addEventListener("dragleave", () => wrap.classList.remove("docs-attach-drop"));
  wrap.addEventListener("drop", (ev) => {
    ev.preventDefault();
    wrap.classList.remove("docs-attach-drop");
    const files = ev.dataTransfer && ev.dataTransfer.files;
    if (files && files.length) handleFiles(Array.from(files));
  });
  wrap.addEventListener("paste", (ev) => {
    const files = ev.clipboardData && ev.clipboardData.files;
    if (files && files.length) handleFiles(Array.from(files));
  });
  wrap.tabIndex = 0;

  const hint = document.createElement("div");
  hint.className = "muted docs-attach-hint";
  hint.textContent = "…or drag a file here, or paste a screenshot with ⌘V.";
  wrap.append(btn, input, hint);
  return wrap;
}

function _fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

// Simple image lightbox using a native <dialog>. Falls back to a new tab
// when the browser lacks <dialog> support.
function _openLightbox(src, caption) {
  const dlg = document.createElement("dialog");
  dlg.className = "docs-lightbox";
  const close = () => { try { dlg.close(); } catch { /* already closed */ }
    dlg.remove(); };
  dlg.addEventListener("click", (ev) => { if (ev.target === dlg) close(); });
  const img = document.createElement("img");
  img.src = src;
  img.alt = caption || "";
  dlg.append(img);
  document.body.append(dlg);
  if (typeof dlg.showModal === "function") dlg.showModal();
  else window.open(src, "_blank", "noopener,noreferrer");
}

// Fetch the server-side documents summary (path pins, attachments, drift) for
// a task and cache it on `state.detailDocumentsSummary` so re-renders don't
// re-request.
async function loadDocumentsSummary(task) {
  if (!task) return null;
  try {
    return await getJSON(
      `/api/tasks/${encodeURIComponent(task)}/documents${queueParam()}`,
    );
  } catch { return null; }
}

// Parse the engine's "step:1,step2:2" visit map into {step: count}.
function parseWorkflowVisits(raw) {
  const out = {};
  if (!raw) return out;
  for (const chunk of String(raw).split(",")) {
    const [k, v] = chunk.split(":");
    const key = (k || "").trim();
    const n = parseInt((v || "").trim(), 10);
    if (key && !Number.isNaN(n)) out[key] = n;
  }
  return out;
}

// A <select> of known workspace repos for binding a queue/task to a target
// repo. `current` is the bound value ("" / null = the empty option, named by
// `emptyLabel`: "— none —" clears a queue default; "Inherit" for a per-task
// override). A `current` value that isn't among the known repos (an absent
// repo a binding still points at) is preserved as an extra option so the
// selector round-trips it instead of silently dropping it.
function repoSelect(current, emptyLabel) {
  const select = document.createElement("select");
  select.className = "ctl-select repo-select";
  const cur = current || "";
  const known = (state.repos && Array.isArray(state.repos.repos))
    ? state.repos.repos.map((r) => r.name)
    : [];
  const values = [""];
  for (const name of known) values.push(name);
  if (cur && !values.includes(cur)) values.push(cur);
  for (const v of values) {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = v === ""
      ? emptyLabel
      : (known.includes(v) ? v : `${v} (absent)`);
    select.append(opt);
  }
  select.value = cur;
  return select;
}

// A repo-availability pill, reusing the shared status vocabulary: present repos
// read as the green "completed" treatment; absent ones reuse the warn
// `.status.paused` look (matching the paused tasks they cause).
function availabilityBadge(available) {
  const span = document.createElement("span");
  span.className = "status " + (available ? "completed" : "paused");
  span.textContent = available ? "Available" : "Absent";
  return span;
}

// A neutral outlined tag (reusing `.repo-tag`, the same look as the "tasks
// store" tag) marking that some queue bound to this repo watches its CI.
function monitoringBadge() {
  const span = document.createElement("span");
  span.className = "repo-tag";
  span.textContent = "Monitoring";
  span.title = "A queue bound to this repo is watching its CI on main";
  return span;
}

// Only a red repo gets a badge here -- green/pending/unknown are unremarkable
// and a badge per state would be noise on this screen. Reuses the shared warn
// treatment (`.status.paused`), matching `ci_red`'s pill elsewhere.
function ciBadge(ci) {
  if (!ci || ci.state !== "red") return null;
  const span = document.createElement("span");
  span.className = "status paused";
  span.textContent = "Hold";
  span.title = ci.detail
    ? `CI red: ${ci.detail} — dispatch held for this repo`
    : "CI red — dispatch held for this repo";
  return span;
}

// The auto-import badge: this queue is draining its repo's `.tasks/` inbox.
// Returns null when it isn't, so both call sites can append unconditionally.
//
// Worth a badge of its own because auto-import is the one dispatch input with
// no other trace on these screens -- a queue whose switch is off looks exactly
// like one that has simply run dry, and the switch itself lives on Repos. It
// carries a letter rather than a dot for the same reason `ciDot` carries a
// title: green is the accent here, never the whole message, so the `title` and
// `aria-label` name the inbox being drained.
// The `/api/playlists` row for the queue in focus, or null for the main queue
// (which the playlists list doesn't carry -- it is the "library" row, and has
// no repo binding to auto-import from).
function activePlaylistRow() {
  if (!state.activePlaylist) return null;
  return (state.playlists || []).find((p) => p.name === state.activePlaylist) || null;
}

function autoImportBadge(pl) {
  if (!pl || !pl.auto_import) return null;
  const badge = document.createElement("span");
  badge.className = "badge auto-import";
  badge.textContent = "A";
  const source = pl.repo && pl.host_queue
    ? `${pl.repo}/.tasks/${pl.host_queue}`
    : "this queue’s repository inbox";
  const label = `Auto-import on — draining ${source}`;
  badge.title = label + ". Briefs arrive one at a time as runs complete.";
  badge.setAttribute("aria-label", label);
  return badge;
}

function renderRepos() {
  const wsEl = $("repos-workspace");
  if (!wsEl) return;  // screen markup not present in this build
  const data = state.repos || {};

  wsEl.textContent = data.workspace || "—";

  // Warnings — one per queue whose bound repo is absent (deduped server-side).
  const warn = $("repos-warnings");
  if (warn) {
    warn.innerHTML = "";
    const warnings = data.warnings || [];
    warn.hidden = warnings.length === 0;
    for (const w of warnings) {
      const row = document.createElement("div");
      row.className = "repos-warning";
      row.textContent =
        `Queue \u201c${w.queue}\u201d is bound to \u201c${w.repo}\u201d, which `
        + "isn\u2019t present in the workspace \u2014 its tasks are paused until "
        + "you clone it and rescan.";
      warn.append(row);
    }
  }

  // Known repos (workspace children with a `.git`); the tasks store is tagged.
  const list = $("repos-list");
  if (list) {
    list.innerHTML = "";
    const repos = data.repos || [];
    const count = $("repos-count");
    if (count) count.textContent = repos.length ? `(${repos.length})` : "";
    const empty = $("repos-empty");
    if (empty) empty.hidden = repos.length > 0;
    for (const r of repos) list.append(repoRow(r, data.tasks_repo));
  }

  // Per-queue default-repo bindings + selectors.
  const queues = $("repos-queues");
  if (queues) {
    queues.innerHTML = "";
    for (const q of data.queues || []) queues.append(repoQueueRow(q));
  }
}

function repoRow(r, tasksRepo) {
  const li = document.createElement("li");
  li.className = "repo-item";
  const main = document.createElement("div");
  main.className = "repo-main";
  const name = document.createElement("span");
  name.className = "repo-name";
  name.textContent = r.name;
  main.append(name);
  if (tasksRepo && r.name === tasksRepo) {
    const tag = document.createElement("span");
    tag.className = "repo-tag";
    tag.textContent = "tasks store";
    main.append(tag);
  }
  if (r.monitored) main.append(monitoringBadge());
  // `.repo-item` is a two-child `justify-between` flex row (name block, then
  // this one) -- the hold badge joins the trailing badge inside this wrapper
  // rather than as a third `li` child, so it doesn't get shoved to the far
  // edge by the flex layout instead of sitting beside availability.
  const trailing = document.createElement("div");
  trailing.style.display = "flex";
  trailing.style.alignItems = "center";
  trailing.style.gap = "8px";
  trailing.append(autoImportControl(r.name, r.auto_import));
  trailing.append(availabilityBadge(r.available));
  const hold = ciBadge(r.ci);
  if (hold) trailing.append(hold);
  li.append(main, trailing);
  return li;
}

// The per-repo `.tasks/` auto-import switch. Repo-level (not per queue): the
// inbox belongs to the repo, and turning it on is what makes its host queues
// selectable in the queue-binding rows below -- so a flip re-renders the whole
// page, not just this row.
function autoImportControl(repo, enabled) {
  const wrap = document.createElement("div");
  wrap.className = "repo-auto-import";
  const label = document.createElement("span");
  label.className = "repo-queue-ctl-label";
  label.textContent = "Auto-import .tasks";
  wrap.append(label, yesNoSegment({
    ariaLabel: `Auto-import .tasks for ${repo}`,
    enabled,
    url: "/api/repos/auto-import",
    body: (value) => ({ repo, enabled: value }),
    failure: "could not change auto-import",
    onChanged: () => loadRepos(),
  }));
  return wrap;
}

// One per-queue binding row: the queue label + its bound repo's availability,
// and a default-repo selector that persists via PUT /api/queue/repo. The 400
// (malformed name) is surfaced inline without tearing down the row.
function repoQueueRow(q) {
  const li = document.createElement("li");
  li.className = "repo-queue-item";

  const head = document.createElement("div");
  head.className = "repo-queue-head";
  const label = document.createElement("span");
  label.className = "repo-queue-name";
  label.textContent = q.queue;
  head.append(label);
  if (q.repo) head.append(availabilityBadge(q.available));
  li.append(head);

  const ctl = document.createElement("label");
  ctl.className = "repo-queue-ctl";
  const span = document.createElement("span");
  span.className = "repo-queue-ctl-label";
  span.textContent = "Default repo";
  const select = repoSelect(q.repo, "\u2014 none \u2014");
  const err = document.createElement("p");
  err.className = "error repo-queue-error";
  err.hidden = true;
  select.addEventListener("change", () => setQueueRepo(q.queue, select.value, err));
  ctl.append(span, select);
  li.append(ctl, err);

  // Host task queue: only offered once the bound repo's auto-import switch is
  // on -- without it there is nothing to bind to, and an inert dropdown on
  // every row would read as a feature that silently does nothing.
  if (q.auto_import) {
    const hostCtl = document.createElement("label");
    hostCtl.className = "repo-queue-ctl";
    const hostSpan = document.createElement("span");
    hostSpan.className = "repo-queue-ctl-label";
    hostSpan.textContent = "Host task queue";
    const hostErr = document.createElement("p");
    hostErr.className = "error repo-queue-error";
    hostErr.hidden = true;
    const hostSelect = hostQueueSelect(q.host_queue, q.host_queues || []);
    hostSelect.addEventListener(
      "change", () => setQueueHostQueue(q.queue, hostSelect.value, hostErr),
    );
    hostCtl.append(hostSpan, hostSelect);
    li.append(hostCtl, hostErr);
  }

  const ciCtl = document.createElement("div");
  ciCtl.className = "repo-queue-ctl";
  const ciSpan = document.createElement("span");
  ciSpan.className = "repo-queue-ctl-label";
  ciSpan.textContent = "CI monitoring";
  ciCtl.append(ciSpan, ciMonitoringControl(q.queue, q.ci_monitoring, () => loadRepos()));
  li.append(ciCtl);
  return li;
}

// A YES/NO segmented control that persists immediately, matching this page's
// other live-persisting controls (Default repo, sort mode) -- there's no draft
// state to lose here, unlike the playlist-info page's Name/Repository/
// Validate/Description/Notes fields, which stage until the operator hits Save.
// `body(value)` builds the PUT payload, `onChanged(value, data)` runs after a
// successful write so each call site can refresh its own view, and a failure
// is surfaced inline (the paint doesn't move) rather than tearing down the row.
function yesNoSegment({ ariaLabel, enabled, url, body, failure, onChanged }) {
  const wrap = document.createElement("div");
  const seg = document.createElement("div");
  seg.className = "segmented";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", ariaLabel);
  const err = document.createElement("p");
  err.className = "error repo-queue-error";
  err.hidden = true;

  const buttons = [["Yes", true], ["No", false]].map(([text, value]) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "seg-opt";
    btn.textContent = text;
    btn.dataset.segValue = String(value);
    seg.append(btn);
    return btn;
  });
  const paint = (on) => {
    for (const btn of buttons) {
      const active = (btn.dataset.segValue === "true") === on;
      btn.classList.toggle("on", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
  };
  paint(Boolean(enabled));
  for (const btn of buttons) {
    btn.addEventListener("click", async () => {
      const value = btn.dataset.segValue === "true";
      if (btn.classList.contains("on")) return;
      const { ok, data } = await sendJSON(url, "PUT", body(value));
      if (!ok) {
        err.textContent = (data && data.error) || failure;
        err.hidden = false;
        return;
      }
      err.hidden = true;
      paint(value);
      if (typeof onChanged === "function") onChanged(value, data);
    });
  }
  wrap.append(seg, err);
  return wrap;
}

// The queue's `ci_monitoring` switch (persisted in config.json beside
// `repo`/`validate`), shared by the Repos page's queue-binding row (above) and
// the playlist detail page (below). `queueLabel` is "main" for the default
// queue; `onChanged(enabled)` runs after a successful PUT.
function ciMonitoringControl(queueLabel, enabled, onChanged) {
  return yesNoSegment({
    ariaLabel: "CI monitoring",
    enabled,
    url: "/api/queue/ci-monitoring",
    body: (value) => ({
      queue: queueLabel === "main" ? null : queueLabel, enabled: value,
    }),
    failure: "could not change CI monitoring",
    onChanged,
  });
}

// A <select> of the `.tasks/<name>` host queues the bound repo publishes.
// `current` is the *resolved* binding the importer will act on, so the default
// (the subdir named after this queue) shows up pre-selected without the
// operator having saved anything. A `current` the repo doesn't publish -- a
// deliberate binding made before the subdir exists -- is preserved as an extra
// option, the same round-tripping `repoSelect` does for an absent repo.
function hostQueueSelect(current, offered) {
  const select = document.createElement("select");
  select.className = "ctl-select repo-select";
  const cur = current || "";
  const values = [""];
  for (const name of offered) values.push(name);
  if (cur && !values.includes(cur)) values.push(cur);
  for (const v of values) {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = v === ""
      ? "— none —"
      : (offered.includes(v) ? `.tasks/${v}` : `.tasks/${v} (absent)`);
    select.append(opt);
  }
  select.value = cur;
  return select;
}

// Persist a queue's host task queue. An empty selection stores the explicit
// "none" that keeps this queue out of auto-import while its repo's switch
// stays on for other queues.
async function setQueueHostQueue(label, value, errEl) {
  const body = { queue: label === "main" ? null : label, host_queue: value || "" };
  const { ok, data } = await sendJSON("/api/queue/host-queue", "PUT", body);
  if (!ok) {
    if (errEl) {
      errEl.textContent = (data && data.error) || "could not set host task queue";
      errEl.hidden = false;
    }
    return;
  }
  if (errEl) errEl.hidden = true;
  state.repos = data;
  renderRepos();
}

// Persist a queue's default target repo. The default queue's label is "main";
// an empty selection clears the binding (the queue then has no default and
// tasks must set their own). Threads the queue label explicitly so any queue
// is editable from this page, not just the focused one.
async function setQueueRepo(label, value, errEl) {
  const repo = value ? value : null;
  const url = `/api/queue/repo?queue=${encodeURIComponent(label)}`;
  const { ok, data } = await sendJSON(url, "PUT", { repo });
  if (!ok) {
    if (errEl) {
      errEl.textContent = (data && data.error) || "could not set queue repo";
      errEl.hidden = false;
    }
    return;
  }
  if (errEl) errEl.hidden = true;
  // The binding (and thus availability/warnings) changed; re-pull repos and
  // refresh the queue/run views so resumed/paused tasks reflect the new repo.
  await loadRepos();
  await Promise.all([loadQueue(), loadRuns()]);
}

// Re-scan the workspace for repos (auto-resuming any task paused on a now
// present repo), then refresh this page and the queue/history views.
async function rescanRepos(btn) {
  if (btn) btn.disabled = true;
  try {
    const { ok, data } = await sendJSON("/api/repos/rescan", "POST", {});
    if (ok && data) state.repos = data;
    renderRepos();
    await Promise.all([loadQueue(), loadRuns(), loadPlaylists()]);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --------------------------------------------------------------------------
// Now screen
// --------------------------------------------------------------------------
// Execution phases reported by the engine, in order. `commit` is implicit on a
// successful finish (the worktree squash/land step).
const PHASES = [
  { key: "worker", label: "Worker" },
  { key: "validate", label: "Validate" },
  { key: "commit", label: "Commit" },
];

// True when the focused queue is the one a run is actively draining. Live-run
// affordances (the "now playing" marker, the detail-pane edit lock, the Now
// stepper) only apply when you're viewing the running queue; focus another
// queue and they fall away so it stays fully browsable and editable.
function runningHere() {
  return (state.player.running_playlist ?? null) === (state.activePlaylist ?? null);
}

// Every run live in the focused queue. There can be several: a worker runs a
// scheduled task beside an ordinary one. `now_playing` is the first of them.
function runningTasks() {
  if (!runningHere()) return [];
  const { running, now_playing: now, run_id: runId } = state.player;
  if (running && running.length) return running;
  return now ? [{ task: now, run_id: runId || state.currentRunId }] : [];
}

function isRunning(task) {
  return runningTasks().some((r) => r.task === task);
}

function runIdFor(task) {
  const run = runningTasks().find((r) => r.task === task);
  return run ? run.run_id : null;
}

// Abort the runs of these tasks: the manager closes each run, and its worker
// kills the agent and discards the work on its next heartbeat. The tasks stay in
// the queue, held as Blocked, or a free worker would start them again at once.
async function abortTasks(tasks) {
  const runs = runningTasks().filter((r) => tasks.includes(r.task) && r.run_id);
  if (!runs.length) return;
  const what = runs.length > 1 ? `${runs.length} running tasks` : `"${runs[0].task}"`;
  if (!confirm(
    `Abort ${what}? The worker stops and the work of this run is discarded. `
    + "The task stays in the queue, blocked until you set it to Ready."
  )) return;
  for (const run of runs) {
    const { ok, data } = await sendJSON(
      `/api/runs/${encodeURIComponent(run.run_id)}/abort`, "POST");
    if (!ok) alert(`${run.task}: ${(data && data.error) || "could not abort the run"}`);
  }
  await loadBlocked();
  await refreshQueues();
  applyFocusedState();
  await Promise.all([loadRuns(), loadQueue()]);
  if (state.detailScreenTask && state.view === "detail") renderDetailScreen();
}

// True when `name` (null = main) is a queue with a live run. Reads the
// per-queue map (fed by multiplexed SSE) so *every* running queue lights up,
// not just the focused/primary one — two queues can run at once.
function isQueueRunning(name) {
  const p = state.players[name || "main"];
  if (p) return p.state === "playing" || p.state === "paused";
  // Fall back to the single-context fields for the focused queue before its
  // first per-queue frame lands.
  const live = state.player.state === "playing" || state.player.state === "paused";
  return live && (state.player.running_playlist ?? null) === (name ?? null);
}

// True when `name` (null = main) has a paused runner — an operator pause or a
// failure-policy pause, both of which the server reports as state "paused".
// Reads the per-queue map so a queue paused while another one is focused still
// reports paused on the Playlists screen.
function isQueuePaused(name) {
  const p = state.players[name || "main"];
  if (p) return p.state === "paused";
  return state.player.state === "paused"
    && (state.player.active_playlist ?? null) === (name ?? null);
}

function currentTaskRecord() {
  const rid = state.player.run_id || state.currentRunId;
  if (!rid || !state.player.now_playing || !runningHere()) return null;
  const run = state.runs.find((r) => r.id === rid);
  if (!run) return null;
  return run.tasks.find((t) => t.task === state.player.now_playing) || null;
}

function phaseIndex(record) {
  if (!record) return 0;
  if (record.status === "completed") return PHASES.length;     // all done
  if (record.phase === "commit") return 2;
  if (record.phase === "validate") return 1;
  return 0;                                              // worker / resolve / unknown
}

// A resolve job runs resolve → validate → commit; relabel the first step so the
// stepper and clock read "Resolve" instead of "Worker" for that flow.
function phaseLabels(rec) {
  if (rec && rec.phase === "resolve") {
    return [{ key: "resolve", label: "Resolve" }, PHASES[1], PHASES[2]];
  }
  return PHASES;
}

// True when the active play-priority filter allows a task of this priority to
// play. An empty filter ([]) means "all priorities".
function playPriorityAllows(priority) {
  if (!state.playPriorities || state.playPriorities.length === 0) return true;
  const p = typeof priority === "number" ? priority : 5;
  return state.playPriorities.includes(p);
}

// "Up next" = enabled tasks that are not running or blocked and that the
// play-priority filter lets through. This mirrors the engine's play set so the count and Now list reflect
// exactly what will run.
function upNextItems() {
  return state.queue.filter(
    (i) =>
      !i.disabled &&
      !isRunning(i.task) &&
      ((state.blockedTasks || {})[i.task] || {}).state !== "blocked" &&
      playPriorityAllows(i.priority)
  );
}

// The queue rows the UP NEXT list is currently showing. Disabled tasks stay in
// the list by default — they are still editable there, and hiding them by fiat
// would strand them somewhere the operator can't see. The header's eye toggle
// filters them out when a long queue's held rows are just noise; everything
// that acts on rows (keyboard nav, Delete, the row menu) reads this same set,
// so a filtered-out task is never the silent target of a visible action.
function visibleQueueItems() {
  return state.hideDisabled ? state.queue.filter((i) => !i.disabled) : state.queue;
}

function renderNow() {
  renderList("now-body", renderNowInner);
}
function renderNowInner() {
  const wrap = $("now-body");
  if (!wrap) return;
  wrap.innerHTML = "";

  const st = state.players[focusedQueueKey()];
  if (st && PAUSE_REASON_COPY[st.pause_reason]) {
    const banner = document.createElement("div");
    banner.id = "now-pause-banner";
    banner.className = "pause-banner";
    wrap.append(banner);
  }

  // Column 1, ordered: Now executing (or idle hero) → spacer → Up Next. The
  // full queue lives on its own page; the Now screen stays focused on what's
  // playing and what's next.
  // A paused queue with nothing running (after Stop) has nothing to show there.
  const active = state.player.state === "playing"
    || (state.player.state === "paused" && !!state.player.now_playing);
  wrap.append(active ? executionCard() : idleHero());
  for (const run of runningTasks()) {
    if (run.task !== state.player.now_playing) wrap.append(alsoRunningCard(run));
  }
  wrap.append(spacer());
  // Concurrent runs on *other* queues get an "up next"-sized slice each, so the
  // hero stays dedicated to the selected queue while it's still clear that work
  // is running elsewhere. Clicking a slice focuses that queue's Now page.
  for (const slice of otherRunningQueueSlices()) wrap.append(slice);
  wrap.append(upNextCard());
  renderPauseBanner("now-pause-banner");

  renderNowDetail();
}

function spacer() {
  const s = document.createElement("div");
  s.className = "now-spacer";
  return s;
}

// The task detail is now a full-area editable pane (opened from a queue/Now
// selection), so the Now screen no longer grows an inline detail column. This
// keeps the legacy slot empty at every width.
function renderNowDetail() {
  const detail = $("now-detail");
  if (!detail) return;
  document.body.classList.remove("has-detail");
  detail.innerHTML = "";
}

function executionCard() {
  const card = document.createElement("div");
  card.className = "exec-card";

  const rec = currentTaskRecord();
  const now = state.player.now_playing;
  // Click the card (but not the play/pause toggle) to open the full-area detail.
  if (now) {
    card.classList.add("exec-clickable");
    card.addEventListener("click", () => openDetailScreen(now));
  }
  const queueItem = state.queue.find((i) => i.task === now);
  const title = (rec && rec.title) || (queueItem && queueItem.title) || now || "Starting\u2026";
  const status = state.player.state === "paused" ? "paused" : (rec ? rec.status : "running");

  const head = document.createElement("div");
  head.className = "exec-head";
  const eyebrow = document.createElement("div");
  eyebrow.className = "exec-eyebrow";
  eyebrow.textContent = "Now executing";
  const h = document.createElement("div");
  h.className = "exec-title";
  h.textContent = title;
  const file = document.createElement("div");
  file.className = "exec-file";
  const model = rec && rec.frontmatter && rec.frontmatter.model;
  file.textContent = now ? `${now}.md` + (model ? ` \u00b7 ${model}` : "") : "";
  head.append(eyebrow, h, file);

  // Play/pause the now-executing item directly from the Now box. The transport
  // state already conveys running vs paused, so no status pill is shown here.
  const playing = state.player.state === "playing";
  const toggle = document.createElement("button");
  toggle.className = "exec-toggle";
  toggle.innerHTML = playing ? PAUSE_GLYPH : PLAY_GLYPH;
  toggle.title = playing ? "Pause" : "Resume";
  toggle.addEventListener("click", (e) => { e.stopPropagation(); togglePlayPause(); });
  const actions = document.createElement("div");
  actions.className = "exec-actions";
  if (now) {
    const abort = document.createElement("button");
    abort.className = "ghost-btn danger";
    abort.textContent = "Abort";
    abort.title = "Abort this task: the worker stops and discards the work";
    abort.addEventListener("click", (e) => { e.stopPropagation(); abortTasks([now]); });
    actions.append(abort);
  }
  actions.append(toggle);
  head.append(actions);

  // Live "<phase> · 14m 03s" clock, driven by a 1s ticker (tickElapsed).
  // `phase_started_at` is emitted by nothing server-side (no column, no
  // projection) — it was only ever aspirational, so this clock never rendered
  // and a running task showed no elapsed time at all. Fall back to the
  // attempt's own start, which every record carries: the label still names the
  // current phase, the clock just measures from the top of the attempt.
  const since = rec && (rec.phase_started_at || rec.started_at);
  if (since && status === "running" && state.player.state !== "paused") {
    const labels = phaseLabels(rec);
    const phaseLabel = (labels[phaseIndex(rec)] || labels[0]).label;
    const el = document.createElement("div");
    el.className = "exec-elapsed";
    el.id = "now-elapsed";
    el.dataset.since = since;
    el.dataset.phase = phaseLabel;
    el.textContent = `${phaseLabel} \u00b7 ${formatElapsed(serverNow() - Date.parse(since))}`;
    head.append(el);
  }
  card.append(head);

  card.append(phaseStepper(rec, status));

  // Live log tail for the current task (once one is actually executing).
  const log = document.createElement("pre");
  log.className = "exec-log";
  log.id = "now-log";
  if (!now) {
    log.textContent = "starting\u2026";
  } else {
    const rid = state.player.run_id || state.currentRunId;
    const key = `${rid}/${now}`;
    const text = state.logCache[key];
    if (text === undefined) {
      log.textContent = "waiting for output\u2026";
      if (rid) fetchLog(rid, now, key, renderNow);
    } else {
      log.textContent = logTail(text, 12);
    }
  }
  const { panel: logPanel, body: logBody } = expando("Log", { open: false });
  logBody.append(log);
  logPanel.addEventListener("click", (e) => e.stopPropagation());
  card.append(logPanel);
  return card;
}

function phaseStepper(rec, status) {
  const failed = status === "error" || status === "aborted" || status === "stopped";
  const current = phaseIndex(rec);
  const row = document.createElement("div");
  row.className = "stepper";
  const phases = phaseLabels(rec);
  phases.forEach((p, i) => {
    const step = document.createElement("div");
    step.className = "step";
    if (i < current) step.classList.add("done");
    else if (i === current && !failed) step.classList.add("active");
    else if (i === current && failed) step.classList.add("failed");
    const dot = document.createElement("span");
    dot.className = "step-dot";
    const label = document.createElement("span");
    label.className = "step-label";
    label.textContent = p.label;
    step.append(dot, label);
    row.append(step);
    if (i < phases.length - 1) {
      const bar = document.createElement("span");
      bar.className = "step-bar" + (i < current ? " done" : "");
      row.append(bar);
    }
  });
  return row;
}

function idleHero() {
  const hero = document.createElement("div");
  hero.className = "idle-hero";
  const next = upNextItems()[0];
  const btn = document.createElement("button");
  btn.className = "idle-play";
  btn.innerHTML = PLAY_GLYPH;
  btn.title = next ? `Play \u201c${next.title || next.task}\u201d` : "Play";
  btn.disabled = !next;
  btn.addEventListener("click", () => transport("play"));
  const big = document.createElement("div");
  big.className = "idle-big";
  big.textContent = "Idle";
  const sub = document.createElement("div");
  sub.className = "idle-sub";
  sub.textContent = next ? `Press play to start \u201c${next.title || next.task}\u201d` : "Add a task to get started";
  hero.append(btn, big, sub);
  return hero;
}

// Slices for the *other* running queues (every playing queue that isn't the one
// in focus). Each renders as an "up next"-sized card so a concurrent run stays
// visible on the Now page without stealing the hero. Only "playing" queues
// count — a paused queue isn't actively running a task.
function otherRunningQueueSlices() {
  const current = focusedQueueKey();
  return runningQueueKeys()
    .filter((key) => key !== current && (state.players[key] || {}).state === "playing")
    .map((key) => runningQueueSlice(key, state.players[key]));
}

function queueLabel(key) {
  return key === "main" ? "Main queue" : key;
}

function runningQueueSlice(key, st) {
  const card = document.createElement("button");
  card.className = "upnext running-slice";
  card.type = "button";
  card.addEventListener("click", () => activatePlaylist(key === "main" ? null : key, "now"));
  const left = document.createElement("div");
  left.className = "upnext-left";
  const label = document.createElement("div");
  label.className = "upnext-label";
  label.textContent = `Running · ${queueLabel(key)}`;
  const next = document.createElement("div");
  next.className = "upnext-next";
  const task = st && st.now_playing;
  next.textContent = task || "Starting…";
  left.append(label, next);
  const chev = document.createElement("span");
  chev.className = "upnext-chev";
  chev.innerHTML = "&#8250;";
  card.append(left, chev);
  return card;
}

// A run beside the one the execution card shows, in the same queue.
function alsoRunningCard(run) {
  const card = document.createElement("button");
  card.className = "upnext running-slice";
  card.type = "button";
  card.addEventListener("click", () => openDetailScreen(run.task));
  const left = document.createElement("div");
  left.className = "upnext-left";
  const label = document.createElement("div");
  label.className = "upnext-label";
  label.textContent = "Also running";
  const next = document.createElement("div");
  next.className = "upnext-next";
  const item = state.queue.find((i) => i.task === run.task);
  next.textContent = (item && item.title) || run.task;
  left.append(label, next);
  const chev = document.createElement("span");
  chev.className = "upnext-chev";
  chev.innerHTML = "&#8250;";
  card.append(left, chev);
  return card;
}

function upNextCard() {
  const items = upNextItems();
  const card = document.createElement("button");
  card.className = "upnext";
  card.type = "button";
  card.addEventListener("click", () => setView("queue"));
  const left = document.createElement("div");
  left.className = "upnext-left";
  const label = document.createElement("div");
  label.className = "upnext-label";
  label.textContent = `Up next \u00b7 ${items.length} queued`;
  const next = document.createElement("div");
  next.className = "upnext-next";
  next.textContent = items.length ? (items[0].title || items[0].task) : "Queue is empty";
  left.append(label, next);
  const chev = document.createElement("span");
  chev.className = "upnext-chev";
  chev.innerHTML = "&#8250;";
  card.append(left, chev);
  return card;
}

function logTail(text, n) {
  const lines = text.split("\n").filter((l, i, arr) => l.length || i >= arr.length - 1);
  return lines.slice(-n).join("\n");
}

// --------------------------------------------------------------------------
// Failure-pause banner (amber, mirrors .repos-warning styling)
const PAUSE_REASON_COPY = {
  consecutive_failures: "Paused: two unrelated tasks failed in a row. Fix the issue, then press Play to retry the failed tasks.",
  retry_failed: "Paused: a retried task failed again and was quarantined. Fix the issue, then press Play to continue.",
};
function renderPauseBanner(containerId) {
  const el = document.getElementById(containerId);
  if (!el) return;
  const st = state.players[focusedQueueKey()];
  const reason = st && st.pause_reason;
  const copy = PAUSE_REASON_COPY[reason];
  if (!copy) {
    el.hidden = true;
    el.innerHTML = "";
    return;
  }
  el.hidden = false;
  el.innerHTML = "";
  const text = document.createElement("span");
  text.textContent = copy;
  const actions = document.createElement("div");
  actions.className = "pause-banner-actions";
  const playBtn = document.createElement("button");
  playBtn.type = "button";
  playBtn.className = "ghost-btn";
  playBtn.textContent = "Play";
  playBtn.addEventListener("click", () => transport("play"));
  actions.append(playBtn);
  el.append(text, actions);
}

// Queue screen
// --------------------------------------------------------------------------

// The queue chrome's play/pause control, sat immediately left of "+ Add". It
// speaks the same one-button vocabulary as the bottom transport, for the queue
// in focus: Pause while that queue is playing, Resume once it is paused, Play
// when it is idle. Pressing it therefore turns Pause into Resume in place —
// no separate button, and no ambiguity about which queue is being held, since
// the queue's name sits at the other end of the same row.
function syncQueuePlayButton() {
  const btn = $("queue-play");
  if (!btn) return;
  const playing = state.player.state === "playing";
  const paused = state.player.state === "paused";
  const label = playing ? "Pause" : paused ? "Resume" : "Play";
  const glyph = btn.querySelector(".queue-play-glyph");
  if (glyph) glyph.innerHTML = playing ? PAUSE_SVG : PLAY_SVG;
  const text = btn.querySelector(".queue-play-label");
  if (text) text.textContent = label;
  const title = `${label} this queue`;
  btn.title = title;
  btn.setAttribute("aria-label", title);
  // Amber while held, so the chrome carries the paused state and not just the
  // action available on it.
  btn.classList.toggle("paused", paused);
}

function renderQueue() {
  renderList("queue", renderQueueNow);
  syncFold("next");
  renderFindings();
}
function renderQueueNow() {
  const ul = $("queue");
  if (!ul) return;
  // Opening the menu selects its row, which re-renders this list, and so does
  // every live update. The menu acts on task names, not on the replaced rows, so
  // it stays open until what it offers is no longer true.
  if (!rowMenuFor || rowMenuState(rowMenuFor.targets) !== rowMenuFor.state) closeRowMenu();
  ul.innerHTML = "";
  // Chrome: the active queue's name (playlist or main) above the list.
  const plLabel = $("queue-playlist");
  // `textContent` clears the element, so the badge is re-appended every render
  // rather than created once. The playlist row it reads from can be a poll
  // behind on first paint; `loadPlaylists` re-renders this screen to catch up.
  if (plLabel) {
    plLabel.textContent = state.activePlaylist || "Main queue";
    const badge = autoImportBadge(activePlaylistRow());
    if (badge) plLabel.append(badge);
  }
  // Count the same "up next" set the Now screen shows (pending = not the live
  // track, not disabled) so the two queue counts always agree.
  const pending = upNextItems().length;
  $("queue-count").textContent = pending ? `(${pending})` : "";
  renderQueueTabs(pending);
  // Reflect the active sort mode on the header toggle.
  const sortBtn = $("queue-sort");
  if (sortBtn) {
    const byPriority = state.sortMode === "priority";
    sortBtn.classList.toggle("active", byPriority);
    sortBtn.setAttribute("aria-pressed", byPriority ? "true" : "false");
    sortBtn.title = byPriority
      ? "Sorted by priority — click for manual (drag) order"
      : "Manual order — click to sort by priority";
  }
  syncHideDisabledButton();
  syncQueuePlayButton();
  const items = visibleQueueItems();
  // The empty line has to explain itself when the filter is what emptied the
  // list — "No pending tasks." would otherwise read as an empty queue while
  // disabled rows sit hidden behind the toggle.
  const empty = $("queue-empty");
  empty.hidden = items.length > 0;
  empty.textContent = state.hideDisabled && state.queue.length
    ? "All tasks are disabled — click the eye to show them."
    : "No pending tasks.";
  for (const item of items) ul.append(queueItemRow(item));
  renderPauseBanner("queue-pause-banner");
}

// The UP NEXT header's hide-disabled toggle: an open eye while disabled rows are
// showing (click to hide them), a crossed-out eye, lit, while they are filtered
// out — so the button states what the list is doing, not just what it offers.
function syncHideDisabledButton() {
  const btn = $("queue-hide-disabled");
  if (!btn) return;
  const hiding = state.hideDisabled;
  btn.innerHTML = hiding ? EYE_OFF_ICON : EYE_ICON;
  btn.classList.toggle("active", hiding);
  btn.setAttribute("aria-pressed", hiding ? "true" : "false");
  const title = hiding
    ? "Disabled tasks hidden — click to show them"
    : "Hide disabled tasks";
  btn.title = title;
  btn.setAttribute("aria-label", title);
}

// Flip the filter. The cursor may be sat on a row that just disappeared, so drop
// any selection the filter no longer shows before re-rendering — otherwise a
// following Delete or "…" action would fire at an invisible row.
function toggleHideDisabled() {
  state.hideDisabled = !state.hideDisabled;
  const visible = new Set(visibleQueueItems().map((i) => i.task));
  for (const task of [...state.selectedTasks]) {
    if (!visible.has(task)) state.selectedTasks.delete(task);
  }
  if (state.selectedTask && !visible.has(state.selectedTask)) state.selectedTask = null;
  renderQueue();
}

// The right-hand block of a queue row: a status display sat just left of the
// timing. Both columns are fixed-width (see .q-status / .q-timing in the CSS)
// so that across every row the status displays share a right edge and the
// timings share a left edge, while the titles keep their shared left edge.
//   [ ……… status ][ timing ]
// The status mirrors the shared player vocabulary: the now-playing row reflects
// the live transport (running/paused); other rows show their latest run's
// outcome, or "Queued" when they've never run. The timing is the live phase
// clock while running, the last run's duration once finished, else blank.
function queueRowAside(item, isNow) {
  const aside = document.createElement("div");
  aside.className = "q-aside";

  const found = latestRecordFor(item.task);
  const rec = found ? found.rec : null;
  let status;
  if (isNow) status = state.player.state === "paused" ? "paused" : "running";
  else if (item.completed) status = "completed";
  else if (item.quarantined) status = "quarantined";
  else if (item.failed) status = "failed";
  // Disabled is the operator's own hold — mutually exclusive with the flags
  // above (the status segmented control enforces that), and it outranks any
  // prior run record because the row's one status display is now the only
  // place the row says the task won't run.
  else if (item.disabled) status = "disabled";
  // A blocked overlay is the task's current, actionable state — it must win
  // over a stale prior run record (an earlier attempt that got the task
  // blocked would otherwise mask the "Blocked" badge behind its "Error").
  else if (state.blockedTasks && item.task in state.blockedTasks) {
    const overlay = state.blockedTasks[item.task];
    status = (overlay && overlay.state) || "blocked";
  }
  else status = statusFromRun(item.task, rec);

  const status_box = document.createElement("div");
  status_box.className = "q-status";
  const pill = statusPill(status);
  if (status === "expired") pill.title = expiredLines(state.expiredTasks[item.task]).join("\n");
  status_box.append(pill);
  aside.append(status_box);

  const timing = document.createElement("div");
  timing.className = "q-timing";
  if (isNow) {
    timing.textContent = formatWhen(found ? found.run.started_at : null) || "now";
  } else if (rec) {
    timing.textContent = taskDuration(rec) || formatWhen(rec.finished_at || rec.started_at);
  }
  aside.append(timing);
  return aside;
}

// One queue row, shared by the Queue screen and the Now screen's embedded list.
function queueItemRow(item) {
  const li = document.createElement("li");
  li.className = "q-item";
  li.dataset.task = item.task;
  li.title = "Click to select · shift-click to multi-select · double-click to play/pause · Delete to remove";
  const isNow = isRunning(item.task);
  if (isNow) li.classList.add("now-playing");
  else if (item.task === state.selectedTask || item.task === state.player.cursor) li.classList.add("cursor");
  if (state.selectedTasks.has(item.task)) li.classList.add("selected");
  // Dim rows the active play-priority filter excludes: they stay visible (and
  // editable) but won't run until ALL or their level is reselected.
  if (!item.disabled && !item.completed && !isNow && !playPriorityAllows(item.priority)) {
    li.classList.add("out-of-scope");
  }

  // Drag handle — grab to reorder the execution queue. Dragging is meaningless
  // while the queue is sorted by priority (the order is computed), so the grip
  // is inert in that mode; the manual order is preserved underneath as the
  // tiebreak for equal priorities and is restored when priority sort is off.
  const byPriority = state.sortMode === "priority";
  const handle = document.createElement("span");
  handle.className = byPriority ? "q-grip disabled" : "q-grip";
  handle.title = byPriority ? "Manual reorder is off while sorting by priority" : "Drag to reorder";
  handle.setAttribute("aria-hidden", "true");
  handle.innerHTML = "&#8942;&#8942;";
  handle.draggable = !byPriority;
  handle.addEventListener("click", (e) => e.stopPropagation());
  if (!byPriority) wireDragHandlers(li, handle, item.task);

  // Spinner slot — every row reserves this space so titles never shift; only the
  // now-playing row animates it (the style-guide "refreshing" spin-ring).
  const spinner = document.createElement("span");
  spinner.className = isNow ? "q-spinner spinning" : "q-spinner";
  spinner.setAttribute("aria-hidden", "true");
  if (isNow) spinner.title = "Running";

  const main = document.createElement("div");
  main.className = "q-main";
  const title = document.createElement("div");
  title.className = "q-title";
  title.textContent = item.title || item.task;
  const file = document.createElement("div");
  file.className = "q-file";
  file.textContent = `${item.task}.md`;
  main.append(title, file);

  li.append(handle, spinner, main, queueRowAside(item, isNow));
  // Thumbs glyph: the operator's verdict on the task's latest run (read-only
  // here; rate from the task/history detail panes).
  const ratedRec = latestRecordFor(item.task);
  const rating = ratedRec && ratedRec.rec ? ratedRec.rec.rating : null;
  if (rating === "up" || rating === "down") {
    const badge = document.createElement("span");
    badge.className = "badge rating";
    badge.textContent = rating === "up" ? "\u{1F44D}" : "\u{1F44E}";
    badge.title = rating === "up" ? "Rated: good result" : "Rated: poor result";
    li.append(badge);
  }
  if (typeof item.priority === "number") {
    const chip = document.createElement("span");
    chip.className = "badge priority p" + item.priority;
    chip.textContent = "P" + item.priority;
    chip.title = `Priority ${item.priority} (0 = highest, 5 = lowest)`;
    li.append(chip);
  }
  if (item.evergreen) {
    const badge = document.createElement("span");
    badge.className = "badge evergreen";
    badge.textContent = "evergreen";
    li.append(badge);
  }
  // Workflow step badge (spec §9): the full step path with the current cursor
  // highlighted (from workflow_step) and a visit count where the map has one.
  if (item.workflow) {
    const badge = document.createElement("span");
    badge.className = "badge workflow";
    const steps = workflowSteps(item.workflow);
    const visits = parseWorkflowVisits(item.workflow_visits);
    if (steps.length) {
      for (let i = 0; i < steps.length; i++) {
        if (i > 0) badge.append(document.createTextNode(" → "));
        const s = document.createElement("span");
        s.className = "wf-step" + (steps[i] === item.workflow_step ? " wf-cursor" : "");
        const n = visits[steps[i]];
        s.textContent = n ? `${steps[i]}·${n}` : steps[i];
        badge.append(s);
      }
    } else {
      badge.textContent = item.workflow;
    }
    badge.title = `Workflow: ${item.workflow}`;
    li.append(badge);
  }
  if (item.schedule) {
    const badge = document.createElement("button");
    badge.type = "button";
    badge.className = "badge scheduled";
    const reviewer = REVIEWERS[item.schedule];
    badge.textContent = reviewer ? reviewer.title : "scheduled";
    badge.title = reviewer ? `Open the settings of ${reviewer.name}` : `Open the schedule: ${item.schedule}`;
    badge.addEventListener("click", (e) => { e.stopPropagation(); openScheduleDetail(item.schedule); });
    li.append(badge);
  }
  // The Quant review's own badge says who found it.
  if (item.found_by && item.review !== "quant") li.append(smallBadge("found by Janitor", `Found by the run ${item.found_by}`));
  if (item.review) li.append(reviewBadge(item.review));
  if (item.needs_decision) li.append(decisionBadge());
  // No "disabled" badge here: the status display carries that state (see
  // `queueRowAside`), and one row shouldn't say it twice.
  if (item.quarantined) {
    const badge = document.createElement("span");
    badge.className = "badge quarantined";
    badge.textContent = "quarantined";
    li.append(badge);
  }
  if (item.completed) {
    const badge = document.createElement("span");
    badge.className = "badge completed";
    badge.textContent = "completed";
    li.append(badge);
  }
  const info = document.createElement("button");
  info.className = "q-info";
  info.title = "Get info";
  info.innerHTML = "&#9432;";
  info.addEventListener("click", (e) => {
    e.stopPropagation();
    openTaskDetail(item.task);
  });
  li.append(info);

  li.append(queueRowMenuButton(item));

  // Queue-row gestures, per the media-player model:
  //   click                 → select only (move the cursor); never opens a pane
  //   shift-click           → extend the multi-selection
  //   option-click / Enter  → "get info": open the editable detail pane
  //   double-click          → invoke the transport play/pause toggle (play when
  //                           paused or stopped, pause when playing)
  li.addEventListener("click", (e) => {
    if (e.altKey) {
      openTaskDetail(item.task);
      return;
    }
    selectQueueTask(item.task, { extend: e.shiftKey });
  });
  li.addEventListener("dblclick", (e) => {
    if (e.altKey) return; // alt double-click is just two detail opens
    togglePlayPause();
  });
  return li;
}

// Select a queue task: move the server-side play cursor and update the
// multi-selection. A plain click selects just this task; a shift-click toggles
// it into (or out of) the existing selection so several tasks can be acted on
// at once from the "…" menu. Selecting never opens the detail pane — that's the
// menu's "Get info" (or option-click / Enter).
function selectQueueTask(task, { extend = false } = {}) {
  state.selectedFindings.clear();
  if (extend) {
    if (state.selectedTasks.has(task)) state.selectedTasks.delete(task);
    else state.selectedTasks.add(task);
  } else {
    state.selectedTasks = new Set([task]);
  }
  state.selectedTask = task;
  transport("select", { task });
  renderQueue();
  renderNow();
}

// The tasks the Delete key acts on: the whole multi-selection in queue order,
// falling back to the single cursor row. Empty when nothing is selected.
function deleteTargets() {
  if (state.selectedTasks.size) {
    return visibleQueueItems().map((i) => i.task).filter((t) => state.selectedTasks.has(t));
  }
  return state.selectedTask ? [state.selectedTask] : [];
}

// The tasks the "…" menu acts on: the whole multi-selection when the clicked
// row is part of it, otherwise just the clicked row (so the menu always has a
// sensible target even when nothing was pre-selected).
function menuTargets(task) {
  if (state.selectedTasks.has(task) && state.selectedTasks.size > 1) {
    // Preserve queue order so reorders (play next/last) are deterministic.
    return visibleQueueItems().map((i) => i.task).filter((t) => state.selectedTasks.has(t));
  }
  return [task];
}

// Glyph for the per-row actions menu trigger (three vertical dots).
const ELLIPSIS_GLYPH = "\u22EF"; // ⋯

// Build a row's "…" trigger. Clicking it selects the row (without extending an
// existing multi-selection unless the row is already in it) and pops the menu.
function queueRowMenuButton(item) {
  const btn = document.createElement("button");
  btn.className = "q-menu-btn";
  btn.title = "Actions";
  btn.setAttribute("aria-haspopup", "true");
  btn.setAttribute("aria-label", "Task actions");
  btn.textContent = ELLIPSIS_GLYPH;
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    // Capture the trigger's screen position before any re-render detaches it,
    // so the floating menu anchors to where the button actually is.
    const anchor = btn.getBoundingClientRect();
    // Acting on a row that isn't part of the current selection selects just it,
    // so the menu's target is unambiguous; a row already in the selection keeps
    // the whole set (the menu then acts on all of them).
    if (!state.selectedTasks.has(item.task)) {
      selectQueueTask(item.task);
    }
    openRowMenu(anchor, item);
  });
  return btn;
}

// The single floating row-actions menu. One element is reused across rows; it
// closes on outside click, Escape, scroll, or resize.
let rowMenuEl = null;
// The single nested flyout (e.g. "Priority ›"). Tracked separately so it can be
// opened/closed independently of its parent menu.
let rowSubmenuEl = null;
// { targets, state } while the open menu is a queue row's; null for other lists.
let rowMenuFor = null;

// What a queue row's menu depends on: which targets exist, are disabled, or run.
function rowMenuState(targets) {
  return JSON.stringify(targets.map((t) => {
    const item = state.queue.find((i) => i.task === t);
    return [!!item, !!(item && item.disabled), isRunning(t)];
  }));
}

function closeRowSubmenu() {
  if (rowSubmenuEl) {
    rowSubmenuEl.remove();
    rowSubmenuEl = null;
  }
}

function closeRowMenu() {
  rowMenuFor = null;
  closeRowSubmenu();
  if (rowMenuEl) {
    rowMenuEl.remove();
    rowMenuEl = null;
  }
}

// Build the priority flyout's leaf items: P0..P5. When every target already
// shares a priority that level is marked current (a check). Choosing a level
// PATCHes each target (skipping the running task) and closes the menu.
function buildPrioritySubmenu(targets) {
  const current = sharedPriority(targets);
  const items = [];
  for (let level = 0; level <= 5; level++) {
    const tag = level === 0 ? " — highest" : level === 5 ? " — lowest" : "";
    items.push({
      label: `P${level}${tag}`,
      current: current === level,
      act: () => rowSetPriority(targets, level),
    });
  }
  return items;
}

// The shared priority across targets, or null when they differ / are unknown.
function sharedPriority(targets) {
  let seen = null;
  for (const t of targets) {
    const found = state.queue.find((i) => i.task === t);
    const p = found && typeof found.priority === "number" ? found.priority : null;
    if (p === null) return null;
    if (seen === null) seen = p;
    else if (seen !== p) return null;
  }
  return seen;
}

// Open the nested flyout to the right of its parent item (flipping left when it
// would overflow). Reuses the `.row-menu` look with a `.row-submenu` modifier.
function openRowSubmenu(anchorBtn, items) {
  closeRowSubmenu();
  const menu = document.createElement("div");
  menu.className = "row-menu row-submenu";
  menu.setAttribute("role", "menu");
  for (const spec of items) {
    const b = document.createElement("button");
    b.className = "row-menu-item";
    b.setAttribute("role", "menuitemradio");
    b.setAttribute("aria-checked", spec.current ? "true" : "false");
    if (spec.current) b.classList.add("checked");
    const lab = document.createElement("span");
    lab.textContent = spec.label;
    const mark = document.createElement("span");
    mark.className = "row-menu-check";
    mark.textContent = spec.current ? "\u2713" : "";
    b.append(mark, lab);
    b.addEventListener("click", (e) => {
      e.stopPropagation();
      closeRowMenu();
      spec.act();
    });
    menu.append(b);
  }
  document.body.append(menu);
  rowSubmenuEl = menu;
  const r = anchorBtn.getBoundingClientRect();
  const mw = menu.offsetWidth || 180;
  let left = r.right - 2;
  if (left + mw > window.innerWidth - 8) left = Math.max(8, r.left - mw + 2);
  let top = r.top;
  const mh = menu.offsetHeight || 0;
  if (top + mh > window.innerHeight - 8) top = Math.max(8, window.innerHeight - mh - 8);
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;
}

// Open the row-actions menu anchored to a screen rect (the trigger's position,
// captured before any re-render detaches the button). `item` is the row the
// menu was opened from; the actions apply to `menuTargets(item.task)` (the
// multi-selection when the row is part of it, else just the row).
function openRowMenu(anchor, item) {
  closeRowMenu();
  const targets = menuTargets(item.task);
  const many = targets.length > 1;
  const suffix = many ? ` (${targets.length})` : "";

  const menu = document.createElement("div");
  menu.className = "row-menu";
  menu.setAttribute("role", "menu");

  // Toggle wording follows the selection: when every target is already
  // disabled the action enables; otherwise it disables.
  const allDisabled = targets.every((t) => {
    const found = state.queue.find((i) => i.task === t);
    return found && found.disabled;
  });

  const running = targets.filter(isRunning);

  const items = [
    { label: "Add to playlist" + suffix, act: () => rowAddToPlaylist(targets) },
    {
      // Opens one task's pane, so it's only offered for a single target.
      label: "Get info", act: () => openTaskDetail(item.task), disabled: many,
      hint: "Select a single task to view its info",
    },
    { divider: true },
    { label: "Play next" + suffix, act: () => rowPlayNext(targets) },
    { label: "Play last" + suffix, act: () => rowPlayLast(targets) },
    { label: "Priority", submenu: () => buildPrioritySubmenu(targets) },
    { divider: true },
    {
      label: "Abort" + (running.length > 1 ? ` (${running.length})` : ""),
      act: () => abortTasks(running),
      disabled: !running.length,
      hint: "Only a running task can be aborted",
    },
    {
      label: (allDisabled ? "Enable" : "Disable") + suffix,
      act: () => rowSetDisabled(targets, !allDisabled),
    },
    { label: "Remove from playlist" + suffix, act: () => rowRemove(targets) },
  ];

  for (const spec of items) {
    if (spec.divider) {
      const hr = document.createElement("div");
      hr.className = "row-menu-sep";
      menu.append(hr);
      continue;
    }
    const b = document.createElement("button");
    b.className = "row-menu-item";
    b.setAttribute("role", "menuitem");
    if (spec.submenu) {
      // A drill-in item: a label plus a "›" chevron. Hover or click opens the
      // nested flyout; the submenu itself owns the leaf actions.
      b.classList.add("has-submenu");
      b.setAttribute("aria-haspopup", "true");
      const lab = document.createElement("span");
      lab.textContent = spec.label;
      const chev = document.createElement("span");
      chev.className = "row-menu-chevron";
      chev.textContent = "\u203a";
      b.append(lab, chev);
      const open = (e) => {
        e.stopPropagation();
        openRowSubmenu(b, spec.submenu());
      };
      b.addEventListener("click", open);
      b.addEventListener("mouseenter", open);
    } else if (spec.disabled) {
      b.textContent = spec.label;
      b.disabled = true;
      b.title = spec.hint;
    } else {
      b.textContent = spec.label;
      // Moving onto a non-submenu item dismisses any open flyout so two menus
      // are never visible at once.
      b.addEventListener("mouseenter", closeRowSubmenu);
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        closeRowMenu();
        spec.act();
      });
    }
    menu.append(b);
  }

  document.body.append(menu);
  rowMenuEl = menu;
  rowMenuFor = { targets, state: rowMenuState(targets) };
  positionRowMenu(menu, anchor);
}

// Position the floating menu under its anchor rect, nudged left so it stays
// within the viewport (the trigger sits at the right edge of a row).
function positionRowMenu(menu, r) {
  const mw = menu.offsetWidth || 200;
  let left = r.right - mw;
  if (left < 8) left = 8;
  let top = r.bottom + 6;
  const mh = menu.offsetHeight || 0;
  if (top + mh > window.innerHeight - 8) {
    top = Math.max(8, r.top - mh - 6); // flip above when it would overflow
  }
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;
}

// ----- row-menu actions --------------------------------------------------- #

// Add to playlist → open the destination picker so the selected task(s) are
// copied into another queue. (This is the inverse of the chrome's Add-from
// surface, which pulls tasks *into* the current queue.)
function rowAddToPlaylist(targets) {
  openAddTo(targets);
}

// Play next → move the target(s) to just after the now-playing track (or to the
// front when nothing is playing), preserving their relative order.
async function rowPlayNext(targets) {
  const order = state.queue.map((i) => i.task);
  const set = new Set(targets);
  const rest = order.filter((t) => !set.has(t));
  const now = state.player.now_playing;
  const at = now ? rest.indexOf(now) + 1 : 0;
  const next = [...rest.slice(0, at), ...targets, ...rest.slice(at)];
  await applyQueueOrder(next);
}

// Play last → move the target(s) to the end of the queue, preserving order.
async function rowPlayLast(targets) {
  const order = state.queue.map((i) => i.task);
  const set = new Set(targets);
  const next = [...order.filter((t) => !set.has(t)), ...targets];
  await applyQueueOrder(next);
}

// Persist a new queue order locally + server-side, reusing the drag-reorder
// path so the optimistic render and the PUT confirmation stay in one place.
async function applyQueueOrder(order) {
  const byTask = Object.fromEntries(state.queue.map((i) => [i.task, i]));
  state.queue = order.map((t) => byTask[t]).filter(Boolean);
  renderQueue();
  renderNow();
  await persistQueueOrder();
}

// Enable/disable → flip the `disabled` frontmatter for the target(s) via PATCH.
// The now-playing task can't be edited (its spec mustn't change under a live
// worker), so it's skipped with a note.
async function rowSetDisabled(targets, disabled) {
  let skipped = false;
  for (const task of targets) {
    if (isRunning(task)) { skipped = true; continue; }
    const { ok, data } = await sendJSON(
      `/api/tasks/${encodeURIComponent(task)}${queueParam()}`, "PATCH", { disabled });
    if (!ok) { alert((data && data.error) || "could not update task"); break; }
  }
  if (skipped) alert("The running task can't be changed — abort it first.");
  await loadQueue();
}

// Set priority → PATCH the `priority` frontmatter (0-5) for the target(s). The
// now-playing task is skipped (its spec mustn't change under a live worker);
// priority only affects ordering, so skipping it is harmless.
async function rowSetPriority(targets, level) {
  let skipped = false;
  for (const task of targets) {
    if (isRunning(task)) { skipped = true; continue; }
    const { ok, data } = await sendJSON(
      `/api/tasks/${encodeURIComponent(task)}${queueParam()}`, "PATCH", { priority: level });
    if (!ok) { alert((data && data.error) || "could not update task"); break; }
  }
  if (skipped) alert("The running task can't be changed — abort it first.");
  await loadQueue();
}

// Remove from playlist → delete the task file from the active queue only. A
// copy living in another playlist is a separate file and is untouched.
async function rowRemove(targets) {
  const many = targets.length > 1;
  const where = state.activePlaylist || "the main queue";
  const msg = many
    ? `Remove ${targets.length} tasks from ${where}? This deletes their files from this queue.`
    : `Remove "${targets[0]}.md" from ${where}? This deletes the file from this queue.`;
  if (!confirm(msg)) return;
  for (const task of targets) {
    if (isRunning(task)) {
      alert("The running task can't be removed — abort it first.");
      continue;
    }
    const { ok, data } = await sendJSON(
      `/api/tasks/${encodeURIComponent(task)}${queueParam()}`, "DELETE");
    if (!ok) { alert((data && data.error) || "could not remove task"); break; }
    state.selectedTasks.delete(task);
  }
  await loadQueue();
}

function cssEscape(s) {
  return window.CSS && CSS.escape ? CSS.escape(s) : String(s).replace(/"/g, '\\"');
}

// Arrow-key navigation over the queue, shared by the Queue and Now screens. The
// queue list already contains the now-executing item and the up-next items, so
// stepping through it covers all three. Unlike a click this never opens the
// detail pane — it just moves the selection cursor and keeps it in view.
function moveQueueSelection(delta) {
  const tasks = visibleQueueItems().map((i) => i.task);
  if (!tasks.length) return;
  let idx = tasks.indexOf(state.selectedTask);
  if (idx === -1) idx = delta > 0 ? -1 : 0;
  const task = tasks[Math.max(0, Math.min(tasks.length - 1, idx + delta))];
  state.selectedFindings.clear();
  state.selectedTask = task;
  state.selectedTasks = new Set([task]);
  transport("select", { task });
  renderNow();
  renderQueue();
  const row = document.querySelector(`.q-item[data-task="${cssEscape(task)}"]`);
  if (row && row.scrollIntoView) row.scrollIntoView({ block: "nearest" });
}

function anyModalOpen() {
  return [...document.querySelectorAll(".modal")].some((m) => !m.hidden);
}

// Up/Down move the queue selection on the Now and Queue screens; Enter opens the
// selected task's detail. Ignored while typing or with a modal open.
function onGlobalKeydown(e) {
  // Escape first dismisses an open row-actions menu (before anything else); a
  // nested flyout closes one level at a time.
  if (e.key === "Escape" && rowSubmenuEl) {
    e.preventDefault();
    closeRowSubmenu();
    return;
  }
  if (e.key === "Escape" && rowMenuEl) {
    e.preventDefault();
    closeRowMenu();
    return;
  }
  // Escape exits the detail pane back to where it was opened from (discards
  // unsaved edits / the new-task draft).
  if (e.key === "Escape" && state.view === "detail" && !anyModalOpen()) {
    e.preventDefault();
    closeDetailScreen();
    return;
  }
  const isDelete = e.key === "Delete" || e.key === "Backspace";
  if (e.key !== "ArrowUp" && e.key !== "ArrowDown" && e.key !== "Enter" && !isDelete) return;
  const tag = ((e.target && e.target.tagName) || "").toLowerCase();
  if (tag === "input" || tag === "textarea" || tag === "select" ||
      (e.target && e.target.isContentEditable)) return;
  if (anyModalOpen()) return;
  // Playlists view: arrow keys navigate, Delete removes, Enter opens info.
  if (state.view === "playlists") {
    if (isDelete) {
      const targets = playlistDeleteTargets();
      if (!targets.length) return;
      e.preventDefault();
      bulkDeletePlaylists(targets);
      return;
    }
    if (e.key === "Enter") {
      if (state.selectedPlaylist) { e.preventDefault(); openPlaylistInfo(state.selectedPlaylist); }
      return;
    }
    e.preventDefault();
    movePlaylistSelection(e.key === "ArrowDown" ? 1 : -1);
    return;
  }
  if (state.view !== "queue" && state.view !== "now") return;
  if (findingsKeydown(e)) return;
  if (isDelete) {
    const targets = deleteTargets();
    if (!targets.length) return;
    e.preventDefault();
    rowRemove(targets);
    return;
  }
  if (e.key === "Enter") {
    if (state.selectedTask) { e.preventDefault(); openTaskDetail(state.selectedTask); }
    return;
  }
  e.preventDefault();
  moveQueueSelection(e.key === "ArrowDown" ? 1 : -1);
}

// Drag-to-reorder: the grip starts the drag; the <li> is the drop target. We
// reorder state.queue locally for instant feedback, re-render, then persist the
// new order to .tasks/config.json via PUT /api/queue/order.
let dragTask = null;

function wireDragHandlers(li, handle, task) {
  handle.addEventListener("dragstart", (e) => {
    dragTask = task;
    li.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", task); } catch { /* ignore */ }
  });
  handle.addEventListener("dragend", () => {
    li.classList.remove("dragging");
    for (const el of document.querySelectorAll(".q-item.drop-target")) {
      el.classList.remove("drop-target");
    }
    dragTask = null;
  });
  li.addEventListener("dragover", (e) => {
    if (dragTask === null || dragTask === task) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    li.classList.add("drop-target");
  });
  li.addEventListener("dragleave", () => li.classList.remove("drop-target"));
  li.addEventListener("drop", (e) => {
    e.preventDefault();
    li.classList.remove("drop-target");
    if (dragTask === null || dragTask === task) return;
    moveQueueItem(dragTask, task);
  });
}

function moveQueueItem(fromTask, toTask) {
  const items = state.queue.slice();
  const from = items.findIndex((i) => i.task === fromTask);
  const to = items.findIndex((i) => i.task === toTask);
  if (from === -1 || to === -1) return;
  const [moved] = items.splice(from, 1);
  items.splice(to, 0, moved);
  state.queue = items;
  renderQueue();
  renderNow();
  persistQueueOrder();
}

async function persistQueueOrder() {
  const order = state.queue.map((i) => i.task);
  const { ok, data } = await sendJSON(`/api/queue/order${queueParam()}`, "PUT", { order });
  if (!ok) {
    alert((data && data.error) || "could not save queue order");
    loadQueue();
    return;
  }
  // The server echoes the persisted order as { order: [...stems] }; re-sort the
  // local queue to match so the rendered order is authoritative.
  if (data && Array.isArray(data.order)) {
    const byTask = Object.fromEntries(state.queue.map((i) => [i.task, i]));
    state.queue = data.order.map((t) => byTask[t]).filter(Boolean);
    renderQueue();
    renderNow();
  }
}

// --------------------------------------------------------------------------
// History screen ("recently played")
// --------------------------------------------------------------------------
function renderHistory() {
  const wrap = $("history");
  if (!wrap) return;
  wrap.innerHTML = "";
  const rows = [];
  for (const run of state.runs) {
    for (const task of run.tasks) rows.push({ run, task });
  }
  $("history-empty").hidden = rows.length > 0;
  for (const { run, task } of rows.slice(0, 200)) {
    wrap.append(historyRow(run, task));
  }
}

// Open / close the Statistics sub-view (a takeover of the History tab).
function openStats() {
  setView("stats");
}
function closeStats() {
  setView("history");
}

// --------------------------------------------------------------------------
// Statistics screen — graphical summary of the active queue's run history.
// --------------------------------------------------------------------------
// Aggregate the loaded run records into the headline figures the Stats page
// graphs: total tasks, average duration, success rate, and a per-failure-mode
// breakdown. Terminal (finished) tasks only — a still-running task has no
// outcome or duration to summarise.
function computeStats() {
  const tasks = [];
  for (const run of state.runs) {
    for (const task of run.tasks) tasks.push(task);
  }
  const terminal = tasks.filter((t) => t.status && t.status !== "running");
  const completed = terminal.filter((t) => t.status === "completed");

  const durations = [];
  for (const t of terminal) {
    const secs = taskDurationSecs(t);
    if (secs !== null) durations.push(secs);
  }
  const avgSecs = durations.length
    ? durations.reduce((a, b) => a + b, 0) / durations.length
    : null;

  // Failure modes: classified `failure_kind` for every non-completed terminal
  // task, falling back to a generic bucket when the engine left it unset.
  const failures = {};
  for (const t of terminal) {
    if (t.status === "completed") continue;
    const kind = t.failure_kind || (t.status === "stopped" ? "stopped" : "unknown");
    failures[kind] = (failures[kind] || 0) + 1;
  }
  const failureRows = Object.entries(failures)
    .map(([kind, count]) => ({ kind, count }))
    .sort((a, b) => b.count - a.count);

  // A completed task lands at least one squash commit (its `commit_sha`); a task
  // that landed more than once (an initial run plus a later resolve/recovery)
  // carries a comma-separated list of shas, so count each one. Lines of code is
  // the churn those commits recorded (`loc`), already excluding comments, build
  // files, and docs at the engine. Tasks that landed nothing (no changes,
  // failures) carry no sha and don't count.
  let commits = 0;
  let loc = 0;
  for (const t of completed) {
    commits += commitShaList(t.commit_sha).length;
    if (typeof t.loc === "number" && Number.isFinite(t.loc)) loc += t.loc;
  }

  // Token and cost aggregation across all terminal tasks (including failures).
  let totalInputTokens = 0;
  let totalOutputTokens = 0;
  let totalCacheReadTokens = 0;
  let totalCost = 0;
  let hasUsage = false;
  const byModel = {};
  // Turns are averaged only over tasks that report them, so backends that
  // report no telemetry (e.g. an older CLI build) don't dilute the average.
  let turnsSum = 0;
  let turnsCount = 0;
  for (const t of terminal) {
    const inTok = typeof t.input_tokens === "number" ? t.input_tokens : 0;
    const outTok = typeof t.output_tokens === "number" ? t.output_tokens : 0;
    const cacheRead = typeof t.cache_read_input_tokens === "number" ? t.cache_read_input_tokens : 0;
    const cost = typeof t.cost_usd === "number" ? t.cost_usd : 0;
    if (t.input_tokens !== undefined || t.output_tokens !== undefined || t.cost_usd !== undefined) {
      hasUsage = true;
    }
    totalInputTokens += inTok;
    totalOutputTokens += outTok;
    totalCacheReadTokens += cacheRead;
    totalCost += cost;
    if (typeof t.turns === "number") {
      turnsSum += t.turns;
      turnsCount++;
    }
    const model = t.model || "unknown";
    if (!byModel[model]) byModel[model] = { input: 0, output: 0, cost: 0, runs: 0 };
    byModel[model].input += inTok;
    byModel[model].output += outTok;
    byModel[model].cost += cost;
    byModel[model].runs++;
  }

  return {
    total: terminal.length,
    completed: completed.length,
    avgSecs,
    successRate: terminal.length ? completed.length / terminal.length : null,
    failureRows,
    failureTotal: terminal.length - completed.length,
    commits,
    loc,
    totalInputTokens,
    totalOutputTokens,
    totalCacheReadTokens,
    totalCost,
    avgTurns: turnsCount ? turnsSum / turnsCount : null,
    byModel: hasUsage ? Object.entries(byModel).sort((a, b) => b[1].cost - a[1].cost) : null,
  };
}

// A task's duration in seconds (engine-recorded total preferred), or null when
// it can't be determined — mirrors taskDuration() but returns a number to average.
function taskDurationSecs(task) {
  if (!task) return null;
  const total = task.timings && task.timings.total;
  if (total !== null && total !== undefined && !Number.isNaN(Number(total))) {
    return Number(total);
  }
  if (task.started_at && task.finished_at) {
    const ms = Date.parse(task.finished_at) - Date.parse(task.started_at);
    if (ms >= 0) return ms / 1000;
  }
  return null;
}

// The stats page is now the shared analytics module (analytics.js), fed by
// /api/analytics/runs. It owns its own view state (time window, dimension
// filter), so we mount it once and let it manage itself rather than re-rendering
// on every SSE refresh (which would reset the operator's selections). The
// legacy client-side computeStats()/ring-chart renderer below is retained as
// renderStatsLegacy() but unused, in case a lightweight inline fallback is
// ever wanted. Mount state lives at the top of the file (_analyticsMounted).
function renderStats() {
  const titleEl = $("stats-title");
  if (titleEl) {
    titleEl.textContent = state.activePlaylist
      ? `Analytics \u00b7 ${state.activePlaylist}`
      : "Analytics \u00b7 main queue";
  }
  const body = $("stats-body");
  if (!body) return;
  const empty = $("stats-empty");
  if (empty) empty.hidden = true;

  if (typeof Analytics === "undefined" || !Analytics.render) {
    body.textContent = "Analytics module unavailable.";
    return;
  }
  if (_analyticsMounted && body.firstChild) return; // already mounted; leave it

  _analyticsMounted = true;
  Analytics.render(body, {
    title: "Analytics",
    // Fetch FLEET-WIDE (no queue param): the module scopes client-side via its
    // queue dropdown, seeded to the focused queue. Server-side scoping here
    // once hid other queues' failures entirely, skewing land rate and cost.
    defaultQueue: state.activePlaylist || "",
    fetchRuns: async (sinceIso) => {
      const params = new URLSearchParams();
      if (sinceIso) params.set("since", sinceIso);
      const qs = params.toString();
      return getJSON("/api/analytics/runs" + (qs ? "?" + qs : ""));
    },
  });
}

function renderStatsLegacy() {
  const body = $("stats-body");
  if (!body) return;
  body.innerHTML = "";

  const s = computeStats();
  const empty = $("stats-empty");
  if (empty) empty.hidden = s.total > 0;
  if (!s.total) return;

  // Headline figures as a stat-card row.
  const cards = document.createElement("div");
  cards.className = "stat-cards";
  cards.append(
    statCard("Tasks", String(s.total), "completed runs in history"),
    statCard("Avg time", s.avgSecs !== null ? (formatSecs(s.avgSecs) || "—") : "—", "per task"),
    statCard("Commits", String(s.commits), "landed on main"),
    statCard("Lines of code", formatCount(s.loc), "code churned (ex. comments, build, docs)"),
  );
  if (s.avgTurns !== null) {
    cards.append(statCard("Avg turns", s.avgTurns.toFixed(1), "per task"));
  }
  if (s.byModel) {
    const totalTok = s.totalInputTokens + s.totalOutputTokens;
    const cacheRate = s.totalInputTokens > 0 ? s.totalCacheReadTokens / s.totalInputTokens : 0;
    const tokensSub = s.totalCacheReadTokens > 0
      ? `${compactTokens(s.totalInputTokens)} in (${(cacheRate * 100).toFixed(0)}% cached) · ${compactTokens(s.totalOutputTokens)} out`
      : `${compactTokens(s.totalInputTokens)} in · ${compactTokens(s.totalOutputTokens)} out`;
    cards.append(
      statCard("Tokens", compactTokens(totalTok), tokensSub),
      statCard("Cost", `$${s.totalCost.toFixed(2)}`, "USD across all runs"),
    );
  }
  body.append(cards);

  // Ring charts row: outcomes, failure modes, model usage, model cost.
  const chartsRow = document.createElement("div");
  chartsRow.className = "stat-charts-row";

  const failed = s.total - s.completed;
  chartsRow.append(ringChart("Outcomes", proportionDonut([
    { label: "Completed", count: s.completed, cls: "stat-fill-ok" },
    { label: "Failed", count: failed, cls: "stat-fill-err" },
  ], s.total)));

  if (s.failureRows.length) {
    chartsRow.append(ringChart("Failure modes", failureModesDonut(s.failureRows)));
  }

  if (s.byModel && s.byModel.length) {
    chartsRow.append(
      ringChart("Model usage", modelCallsDonut(s.byModel)),
      ringChart("Model cost", modelCostDonut(s.byModel)),
    );
  }

  if (s.byModel && s.total) {
    chartsRow.append(ringChart("Average tokens", avgTokensDonut(s)));
  }

  body.append(chartsRow);
}

function statCard(label, value, sub) {
  const card = document.createElement("div");
  card.className = "stat-card";
  const v = document.createElement("div");
  v.className = "stat-card-value";
  v.textContent = value;
  const l = document.createElement("div");
  l.className = "stat-card-label";
  l.textContent = label;
  card.append(v, l);
  if (sub) {
    const s = document.createElement("div");
    s.className = "stat-card-sub";
    s.textContent = sub;
    card.append(s);
  }
  return card;
}

function statSection(title) {
  const sec = document.createElement("div");
  sec.className = "stat-section";
  const h = document.createElement("h3");
  h.className = "stat-section-title";
  h.textContent = title;
  sec.append(h);
  return sec;
}

function ringChart(title, content) {
  const wrap = document.createElement("div");
  wrap.className = "stat-chart";
  const h = document.createElement("div");
  h.className = "stat-chart-title";
  h.textContent = title;
  wrap.append(h, content);
  return wrap;
}

function failureModesDonut(failureRows) {
  const total = failureRows.reduce((s, r) => s + r.count, 0);
  const segments = failureRows.map((r, i) => ({
    label: FAILURE_LABELS[r.kind] || r.kind,
    count: r.count,
    cls: CHART_PALETTE[i % CHART_PALETTE.length],
  }));
  return proportionDonut(segments, total);
}

function modelCallsDonut(byModel) {
  const total = byModel.reduce((s, [, u]) => s + u.runs, 0);
  const segments = byModel.map(([model, u], i) => ({
    label: model,
    count: u.runs,
    cls: CHART_PALETTE[i % CHART_PALETTE.length],
  }));
  return proportionDonut(segments, total);
}

function modelCostDonut(byModel) {
  const total = byModel.reduce((s, [, u]) => s + u.cost, 0);
  const segments = byModel.map(([model, u], i) => ({
    label: model,
    count: u.cost,
    display: `$${u.cost.toFixed(2)}`,
    cls: CHART_PALETTE[i % CHART_PALETTE.length],
  }));
  return proportionDonut(segments, total, `$${total.toFixed(2)}`);
}

function avgTokensDonut(s) {
  const totalTok = s.totalInputTokens + s.totalOutputTokens;
  const avg = Math.round(totalTok / s.total);
  const avgIn = Math.round(s.totalInputTokens / s.total);
  const avgOut = Math.round(s.totalOutputTokens / s.total);
  return proportionDonut([
    { label: "Input", count: avgIn, display: compactTokens(avgIn), cls: CHART_PALETTE[0] },
    { label: "Output", count: avgOut, display: compactTokens(avgOut), cls: CHART_PALETTE[1] },
  ], avgIn + avgOut, compactTokens(avg));
}

// A donut circle chart split into proportional segments.
function proportionDonut(segments, total, centerText) {
  const R = 76;
  const STROKE = 10.8;
  const C = 2 * Math.PI * R;

  const wrap = document.createElement("div");
  wrap.className = "stat-proportion";

  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 200 200");
  svg.setAttribute("width", "200");
  svg.setAttribute("height", "200");
  svg.classList.add("stat-donut");

  const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
  g.setAttribute("transform", "rotate(-90 100 100)");

  const track = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  track.setAttribute("cx", "100");
  track.setAttribute("cy", "100");
  track.setAttribute("r", String(R));
  track.setAttribute("fill", "none");
  track.setAttribute("stroke-width", String(STROKE));
  track.classList.add("stat-donut-track");
  g.append(track);

  let offset = 0;
  for (const seg of segments) {
    if (!seg.count) continue;
    const dash = (seg.count / total) * C;
    const arc = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    arc.setAttribute("cx", "100");
    arc.setAttribute("cy", "100");
    arc.setAttribute("r", String(R));
    arc.setAttribute("fill", "none");
    arc.setAttribute("stroke-width", String(STROKE));
    arc.setAttribute("stroke-dasharray", `${dash} ${C - dash}`);
    arc.setAttribute("stroke-dashoffset", String(-offset));
    arc.classList.add("stat-donut-seg", seg.cls);
    const ttl = document.createElementNS("http://www.w3.org/2000/svg", "title");
    ttl.textContent = `${seg.label}: ${seg.count}`;
    arc.append(ttl);
    g.append(arc);
    offset += dash;
  }
  svg.append(g);

  const pct = total ? Math.round((segments[0].count / total) * 100) : 0;
  const txt = document.createElementNS("http://www.w3.org/2000/svg", "text");
  txt.setAttribute("x", "100");
  txt.setAttribute("y", "112");
  txt.setAttribute("text-anchor", "middle");
  txt.classList.add("stat-donut-pct");
  txt.textContent = centerText !== undefined ? centerText : `${pct}%`;
  svg.append(txt);

  wrap.append(svg);

  const legend = document.createElement("div");
  legend.className = "stat-legend";
  for (const seg of segments) {
    const item = document.createElement("span");
    item.className = "stat-legend-item";
    const dot = document.createElement("span");
    dot.className = `stat-dot ${seg.cls}`;
    const segPct = total ? Math.round((seg.count / total) * 100) : 0;
    const displayVal = seg.display !== undefined ? seg.display : String(seg.count);
    item.append(dot, document.createTextNode(`${seg.label} ${displayVal} (${segPct}%)`));
    legend.append(item);
  }
  wrap.append(legend);

  return wrap;
}

// One labelled horizontal bar for a failure mode, scaled against the busiest.
function failureBar(kind, count, max) {
  const row = document.createElement("div");
  row.className = "stat-bar-row";
  const label = document.createElement("span");
  label.className = "stat-bar-label";
  label.textContent = FAILURE_LABELS[kind] || kind;
  const track = document.createElement("div");
  track.className = "stat-bar-track";
  const fill = document.createElement("div");
  fill.className = `stat-bar-fill fail-${kind}`;
  fill.style.width = `${max ? (count / max) * 100 : 0}%`;
  track.append(fill);
  const value = document.createElement("span");
  value.className = "stat-bar-value";
  value.textContent = String(count);
  row.append(label, track, value);
  return row;
}

// Concentric ring chart for model usage breakdown — one ring per model, arc
// length proportional to cost relative to the highest-cost model. Outermost
// ring = most expensive, innermost = least.
function modelRingsChart(byModel) {
  const STROKE = 10.8;
  const GAP = 10;
  const STEP = STROKE + GAP;
  const R0 = 44;
  const N = byModel.length;
  const R_max = R0 + (N - 1) * STEP;
  const PAD = 16;
  const HALF = R_max + STROKE / 2 + PAD;
  const SIZE = Math.ceil(HALF * 2);
  const cx = HALF;
  const cy = HALF;
  const maxCost = byModel[0][1].cost;

  const wrap = document.createElement("div");
  wrap.className = "stat-proportion";

  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${SIZE} ${SIZE}`);
  svg.setAttribute("width", String(SIZE));
  svg.setAttribute("height", String(SIZE));
  svg.classList.add("stat-donut");

  const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
  g.setAttribute("transform", `rotate(-90 ${cx} ${cy})`);

  for (let i = 0; i < N; i++) {
    const [model, u] = byModel[i];
    const R = R0 + (N - 1 - i) * STEP;
    const C = 2 * Math.PI * R;
    const frac = maxCost > 0 ? u.cost / maxCost : 0;

    const track = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    track.setAttribute("cx", String(cx));
    track.setAttribute("cy", String(cy));
    track.setAttribute("r", String(R));
    track.setAttribute("fill", "none");
    track.setAttribute("stroke-width", String(STROKE));
    track.classList.add("stat-donut-track");
    g.append(track);

    if (frac > 0) {
      const dash = frac * C;
      const arc = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      arc.setAttribute("cx", String(cx));
      arc.setAttribute("cy", String(cy));
      arc.setAttribute("r", String(R));
      arc.setAttribute("fill", "none");
      arc.setAttribute("stroke-width", String(STROKE));
      arc.setAttribute("stroke-dasharray", `${dash} ${C - dash}`);
      arc.classList.add("stat-rings-arc");
      const ttl = document.createElementNS("http://www.w3.org/2000/svg", "title");
      ttl.textContent = `${model}: $${u.cost.toFixed(2)}`;
      arc.append(ttl);
      g.append(arc);
    }
  }

  svg.append(g);
  wrap.append(svg);

  const legend = document.createElement("div");
  legend.className = "stat-legend";
  for (const [model, u] of byModel) {
    const item = document.createElement("span");
    item.className = "stat-legend-item";
    const dot = document.createElement("span");
    dot.className = "stat-dot stat-rings-dot";
    const totalTok = u.input + u.output;
    item.title = `${compactTokens(u.input)} in · ${compactTokens(u.output)} out · ${u.runs} run${u.runs === 1 ? "" : "s"}`;
    item.append(dot, document.createTextNode(`${model}  ${compactTokens(totalTok)} tok · $${u.cost.toFixed(2)}`));
    legend.append(item);
  }
  wrap.append(legend);

  return wrap;
}

// Compact a recorded model id for a history tag: keep the last "/"-delimited
// segment so a long "nightshift/anthropic/claude-sonnet-4-6" shows as
// "claude-sonnet-4-6". Keywords ("auto", "max") have no slash and pass through
// unchanged. The full id rides along in the tag's title attribute.
function shortModel(model) {
  const s = String(model).trim();
  return s.slice(s.lastIndexOf("/") + 1) || s;
}

function historyRow(run, task) {
  const row = document.createElement("button");
  row.className = "hrow";
  row.type = "button";
  row.addEventListener("click", () => openHistoryDetail(run, task));

  const pill = statusPill(task.status || "running");
  pill.classList.add("hrow-pill");

  const main = document.createElement("div");
  main.className = "hrow-main";
  const title = document.createElement("div");
  title.className = "hrow-title";
  title.textContent = task.title || task.task;
  if (run.playlist) {
    const tag = document.createElement("span");
    tag.className = "hrow-tag";
    tag.textContent = run.playlist;
    title.append(tag);
  }
  const wf = task.workflow;
  if (wf && wf.step) {
    const wtag = document.createElement("span");
    wtag.className = "hrow-tag hrow-workflow";
    wtag.textContent = `workflow:${wf.step}`;
    wtag.title = `Workflow: ${wf.name || ""}`;
    title.append(wtag);
  }
  // The target repo this run ran against (workspace-relative child name), shown
  // as a neutral tag beside the title; absent on runs that predate the column.
  const repo = task.repo || run.repo;
  if (repo) {
    const rtag = document.createElement("span");
    rtag.className = "hrow-tag hrow-repo";
    rtag.textContent = repo;
    rtag.title = `Target repo: ${repo}`;
    title.append(rtag);
  }
  // The model that executed the run, as a neutral tag beside the title so the
  // History list shows *which* model produced each result without opening the
  // detail pane. Absent on runs that predate the recorded-model column.
  if (task.model) {
    const mtag = document.createElement("span");
    mtag.className = "hrow-tag hrow-model";
    mtag.textContent = shortModel(task.model);
    mtag.title = `Model: ${task.model}`;
    title.append(mtag);
  }
  // The auto-spawned CI-resolution run gets its own tag beside the title, same
  // idiom as the workflow/repo/model tags above. Absent on ordinary runs and
  // on every run that predates the `kind` column.
  if (task.kind === "ci_resolution") {
    const ktag = document.createElement("span");
    ktag.className = "hrow-tag hrow-ci";
    ktag.textContent = "CI fix";
    ktag.title = "Auto-spawned to resolve a failing CI run on main";
    title.append(ktag);
  }
  if (task.schedule) {
    const stag = document.createElement("span");
    stag.className = "hrow-tag";
    const reviewer = REVIEWERS[task.schedule];
    stag.textContent = reviewer ? reviewer.title : "scheduled";
    stag.title = reviewer ? `A ${reviewer.title} run` : `Created by the schedule ${task.schedule}`;
    title.append(stag);
  }
  const meta = document.createElement("div");
  meta.className = "hrow-meta";
  const badge = task.status === "error" ? failureBadge(task.failure_kind) : null;
  if (badge) meta.append(badge);
  const metaText = document.createElement("span");
  metaText.className = "hrow-meta-text";
  metaText.textContent = task.result_line || `${task.task}.md`;
  meta.append(metaText);
  main.append(title, meta);

  const aside = document.createElement("div");
  aside.className = "hrow-aside";
  const dur = document.createElement("div");
  dur.className = "hrow-dur";
  // Per-task duration/"when" — not the whole run's window (a 9-task run would
  // otherwise show the same 1h+ duration and finish time on every row).
  dur.textContent = taskDuration(task) || formatDuration(run.started_at, run.finished_at);
  const when = document.createElement("div");
  when.className = "hrow-when";
  when.textContent = formatWhen(task.finished_at || task.started_at || run.finished_at || run.started_at);
  aside.append(dur, when);

  row.append(pill, main, aside);
  return row;
}

function formatDuration(start, end) {
  if (!start || !end) return "";
  const ms = Date.parse(end) - Date.parse(start);
  if (!(ms >= 0)) return "";
  return formatElapsed(ms);
}

// The history commit field is a comma-separated list of every sha a task landed
// (one for a single land, more when a resolve/recovery landed it again). Split it
// into individual shas, tolerating null/empty.
function commitShaList(commitSha) {
  if (!commitSha) return [];
  return String(commitSha)
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

// A single task's wall-clock duration: prefer the engine-recorded total
// (worker + validate + commit + overhead), else its own start→finish span.
function taskDuration(task) {
  if (!task) return "";
  const total = task.timings && task.timings.total;
  if (total !== null && total !== undefined && !Number.isNaN(Number(total))) {
    return formatSecs(total) || "";
  }
  return formatDuration(task.started_at, task.finished_at);
}

// Human-readable elapsed from milliseconds: "12s" / "14m 03s" / "1h 04m".
function formatElapsed(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${String(m % 60).padStart(2, "0")}m`;
}

// Format a per-phase timing (seconds, possibly fractional) for the detail sheet.
function formatSecs(value) {
  if (value === null || value === undefined) return null;
  const n = Number(value);
  if (Number.isNaN(n)) return null;
  if (n < 60) return `${n.toFixed(n < 10 ? 1 : 0)}s`;
  return formatElapsed(n * 1000);
}

// A whole-number count with thousands separators (e.g. 12345 → "12,345").
function formatCount(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "0";
  return Math.round(n).toLocaleString("en-US");
}

function compactTokens(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "0";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(Math.round(n));
}

// Update the live "<phase> · elapsed" clock in place without re-rendering.
function tickElapsed() {
  const el = document.getElementById("now-elapsed");
  if (!el || !el.dataset.since) return;
  const ms = serverNow() - Date.parse(el.dataset.since);
  if (ms >= 0) el.textContent = `${el.dataset.phase} \u00b7 ${formatElapsed(ms)}`;
}

// ---- server clock anchor ------------------------------------------------ //
// Every timestamp the UI renders an age for (started_at, finished_at, phase
// clocks) is stamped by the *manager host's* clock. Subtracting the browser's
// Date.now() from one is therefore only correct while the two clocks agree —
// and they can silently disagree by hours: a suspended VM comes back slow, and
// chrony slews rather than steps, so nothing ever catches up. That drift went
// straight into the display, ageing a task that started 20 minutes ago to
// "10h ago". Anchor the arithmetic to the server's clock instead, and surface
// the gap when it is big enough to also be skewing scheduled work.
let clockOffsetMs = 0;                    // serverNow - browserNow
const CLOCK_SKEW_WARN_MS = 120000;        // 2 minutes

function serverNow() {
  return Date.now() + clockOffsetMs;
}

// Re-sampled on every /api/info poll, not just at boot: the operator fixing the
// host clock mid-session steps it by the whole drift, and the UI must follow.
function applyServerClock(info) {
  if (!info || !info.server_now) return;
  const t = Date.parse(info.server_now);
  if (Number.isNaN(t)) return;
  clockOffsetMs = t - Date.now();
  renderClockSkewBanner();
}

function renderClockSkewBanner() {
  const el = $("clock-skew-banner");
  if (!el) return;
  const off = Math.abs(clockOffsetMs);
  if (off < CLOCK_SKEW_WARN_MS) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  const behind = clockOffsetMs < 0;
  el.textContent =
    `Manager host clock is ${formatElapsed(off)} ${behind ? "behind" : "ahead of"} this browser. `
    + "Times shown are corrected, but scheduled work on the host fires against its own "
    + "clock — resync it (chrony/NTP) on the manager host.";
  el.hidden = false;
}

function formatWhen(iso) {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const diff = serverNow() - t;
  const min = Math.round(diff / 60000);
  if (min < 1) return "just now";
  if (min < 60) return `${min}m ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}h ago`;
  return new Date(t).toLocaleDateString();
}

async function clearCompleted() {
  if (!state.runs.length) return;
  if (!confirm(
    "Clear all run records? This deletes their logs from disk, and each task's "
    + "preserved branch/worktree when no surviving run still needs it."
  )) return;
  const { ok, data } = await sendJSON("/api/runs", "DELETE");
  if (!ok) {
    alert(data.error || "could not clear runs");
    return;
  }
  state.logCache = {};
  loadRuns();
}

async function resolveTask(runId, task, btn) {
  const busy = btn && btn.textContent === resolveButtonLabel({ failure_kind: "validation_error" })
    ? "Revalidating\u2026"
    : "Resolving\u2026";
  if (btn) { btn.disabled = true; btn.textContent = busy; }
  const { ok, data } = await sendJSON(
    `/api/runs/${encodeURIComponent(runId)}/${encodeURIComponent(task)}/resolve`,
    "POST",
  );
  if (!ok) {
    alert((data && data.error) || "could not resolve task");
    if (btn) {
      btn.disabled = false;
      const rec = latestRecordFor(task);
      if (rec && rec.rec.failure_kind === "validation_error") {
        btn.textContent = resolveButtonLabel(rec.rec);
      } else {
        btn.innerHTML = resolveButtonInner();
      }
    }
    return;
  }
  // The resolve runs as a tracked job — jump to Now to watch it land.
  clearDetailState();
  loadRuns();
  setView("now");
}

// Inline bot glyph + label for the Resolve button (shared by the markup and the
// re-enable-on-error path).
function resolveButtonInner() {
  return (
    '<svg class="bot-icon" viewBox="0 0 24 24" width="15" height="15" ' +
    'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
    'stroke-linejoin="round" aria-hidden="true">' +
    '<rect x="4" y="8" width="16" height="11" rx="2"></rect>' +
    '<path d="M12 8V4"></path><circle cx="12" cy="3" r="1"></circle>' +
    '<path d="M2 13v3"></path><path d="M22 13v3"></path>' +
    '<circle cx="9" cy="13" r="1"></circle><circle cx="15" cy="13" r="1"></circle>' +
    '</svg><span>Resolve</span>'
  );
}

async function deleteRun(runId) {
  const { ok, data } = await sendJSON(`/api/runs/${encodeURIComponent(runId)}`, "DELETE");
  if (!ok) {
    alert(data.error || "could not delete run");
    return false;
  }
  for (const k of Object.keys(state.logCache)) {
    if (k.startsWith(runId + "/")) delete state.logCache[k];
  }
  loadRuns();
  return true;
}

// --------------------------------------------------------------------------
// Playlists screen (alternate, self-contained queues)
// --------------------------------------------------------------------------
// A playlist is a directory-backed queue under .tasks/<name>. Selecting one
// makes it the active queue: all controls, the Queue, and History operate on
// it. The main `.tasks/` queue is shown first as the "library" row and is
// selectable exactly like any other playlist (it just can't be deleted). The
// "Home" bottom tab is a shortcut to the same thing.
// The play-state spinner for a playlist row. Mirrors the queue view's
// now-playing spinner exactly (same .q-spinner style, same leading slot): every
// row reserves the space so names never shift, and the slot only animates when
// that queue has a live run — so you can see which playlists are playing from
// the Playlists screen. A paused queue counts as running (it holds its place in
// the run) but its ring freezes and goes amber, so a held queue never reads as
// one that's making progress.
function playlistSpinner(running, paused) {
  const spinner = document.createElement("span");
  spinner.className = running ? "q-spinner spinning" : "q-spinner";
  if (running && paused) spinner.className += " paused";
  spinner.setAttribute("aria-hidden", "true");
  if (running) spinner.title = paused ? "Paused" : "Running";
  return spinner;
}

// The paused indicator for a playlist row: shown only while that queue's runner
// is paused, and unlike the row's other buttons it stays visible without hover
// — it is queue *state* first, control second. Clicking it resumes the queue
// (the same "play" the row menu sends), which clears the pause and so removes
// this icon on the next render.
function playlistPauseButton(name) {
  const btn = document.createElement("button");
  btn.className = "pl-paused";
  const reason = (state.players[name || "main"] || {}).pause_reason;
  btn.title = PAUSE_REASON_COPY[reason] || "Queue paused — click to resume";
  btn.setAttribute("aria-label", "Queue paused — resume");
  btn.innerHTML = PAUSE_SVG;
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    playlistTransport("play", name);
  });
  return btn;
}

function renderPlaylists() {
  renderList("playlists", renderPlaylistsNow);
}
function renderPlaylistsNow() {
  const ul = $("playlists");
  if (!ul) return;
  if (!rowMenuFor) closeRowMenu();  // a queue row's menu is not this list's
  ul.innerHTML = "";
  // Disabled playlists are hidden from the default view; the "Hidden" toggle
  // reveals them (rendered muted, with their hide button flipped to "unhide").
  const items = state.showHidden
    ? state.playlists
    : state.playlists.filter((pl) => !pl.disabled);
  // The library always counts as one selectable queue alongside the playlists.
  const total = items.length + 1;
  $("playlists-count").textContent = `(${total})`;
  // The library row is always present, so the list is never empty.
  $("playlists-empty").hidden = true;
  // Reflect the toggle's pressed state (the click handler flips state.showHidden).
  const hiddenBtn = $("btn-show-hidden");
  if (hiddenBtn) {
    hiddenBtn.setAttribute("aria-pressed", state.showHidden ? "true" : "false");
    hiddenBtn.classList.toggle("on", state.showHidden);
  }
  // A check next to "Hidden" flags that hidden playlists exist but aren't shown
  // — so it appears only while the toggle is off and disappears once revealed.
  const indicator = $("hidden-indicator");
  if (indicator) {
    const hasHidden = state.playlists.some((pl) => pl.disabled);
    indicator.hidden = !(hasHidden && !state.showHidden);
  }

  ul.append(libraryRow());
  for (const pl of items) ul.append(playlistRow(pl));
}

// Select a playlist row: move the cursor and update the multi-selection.
// Plain click selects just this playlist; shift-click toggles it into/out of
// the existing selection. The library row (name === null) is excluded from
// selection — it can only be activated (click/dblclick).
function selectPlaylist(name, { extend = false } = {}) {
  if (extend) {
    if (state.selectedPlaylists.has(name)) state.selectedPlaylists.delete(name);
    else state.selectedPlaylists.add(name);
  } else {
    state.selectedPlaylists = new Set([name]);
  }
  state.selectedPlaylist = name;
  renderPlaylists();
}

// The playlists the Delete key acts on: the whole multi-selection in display
// order, falling back to the single cursor row.
function playlistDeleteTargets() {
  if (state.selectedPlaylists.size) {
    const visible = visiblePlaylists();
    return visible.map((pl) => pl.name).filter((n) => state.selectedPlaylists.has(n));
  }
  return state.selectedPlaylist ? [state.selectedPlaylist] : [];
}

// The playlists the "…" menu acts on: the whole multi-selection when the
// clicked row is part of it, otherwise just the clicked row.
function playlistMenuTargets(name) {
  if (state.selectedPlaylists.has(name) && state.selectedPlaylists.size > 1) {
    const visible = visiblePlaylists();
    return visible.map((pl) => pl.name).filter((n) => state.selectedPlaylists.has(n));
  }
  return [name];
}

// The filtered list of playlists currently shown (respecting showHidden).
function visiblePlaylists() {
  return state.showHidden
    ? state.playlists
    : state.playlists.filter((pl) => !pl.disabled);
}

// Arrow-key navigation over the playlist list.
function movePlaylistSelection(delta) {
  const names = visiblePlaylists().map((pl) => pl.name);
  if (!names.length) return;
  let idx = names.indexOf(state.selectedPlaylist);
  if (idx === -1) idx = delta > 0 ? -1 : 0;
  const name = names[Math.max(0, Math.min(names.length - 1, idx + delta))];
  state.selectedPlaylist = name;
  state.selectedPlaylists = new Set([name]);
  renderPlaylists();
  const row = document.querySelector(`.pl-item[data-playlist="${cssEscape(name)}"]`);
  if (row && row.scrollIntoView) row.scrollIntoView({ block: "nearest" });
}

// Build a playlist row's "…" trigger, mirroring the queue row pattern.
function playlistMenuButton(pl) {
  const btn = document.createElement("button");
  btn.className = "pl-menu-btn";
  btn.title = "Actions";
  btn.setAttribute("aria-haspopup", "true");
  btn.setAttribute("aria-label", "Playlist actions");
  btn.textContent = ELLIPSIS_GLYPH;
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    const anchor = btn.getBoundingClientRect();
    if (!state.selectedPlaylists.has(pl.name)) {
      selectPlaylist(pl.name);
    }
    openPlaylistMenu(anchor, pl);
  });
  return btn;
}

// Drive a single playlist queue's runner from its "…" menu. These controls act
// on only that queue (never the focused/main queue): the server's transport
// endpoint takes an explicit `queue`, so we target the row's own name and leave
// the current focus and view untouched — the per-queue running badges on this
// screen update from the returned/streamed state.
async function playlistTransport(action, name) {
  const { data } = await sendJSON("/api/transport", "POST",
    { action, mode: getMode(), queue: name });
  if (data && data.state) ingestState(data);
}

// Open the floating menu for a playlist row, reusing the shared rowMenuEl so
// outside-click/Escape/scroll dismiss works identically.
function openPlaylistMenu(anchor, pl) {
  closeRowMenu();
  const targets = playlistMenuTargets(pl.name);
  const many = targets.length > 1;
  const suffix = many ? ` (${targets.length})` : "";

  const allHidden = targets.every((n) => {
    const found = state.playlists.find((p) => p.name === n);
    return found && found.disabled;
  });

  const menu = document.createElement("div");
  menu.className = "row-menu";
  menu.setAttribute("role", "menu");

  const items = [
    // Basic player controls scoped to this one queue.
    { label: "Play", act: () => playlistTransport("play", pl.name) },
    { label: "Pause", act: () => playlistTransport("pause", pl.name) },
    { label: "Stop", act: () => playlistTransport("stop", pl.name) },
    { label: "Skip", act: () => playlistTransport("skip", pl.name) },
    { divider: true },
    { label: "Get info", act: () => openPlaylistInfo(pl.name), disabled: many },
    { divider: true },
    {
      label: (allHidden ? "Unhide" : "Hide") + suffix,
      act: () => bulkTogglePlaylistHidden(targets, !allHidden),
    },
    { label: "Delete" + suffix, act: () => bulkDeletePlaylists(targets) },
  ];

  for (const spec of items) {
    if (spec.divider) {
      const hr = document.createElement("div");
      hr.className = "row-menu-sep";
      menu.append(hr);
      continue;
    }
    const b = document.createElement("button");
    b.className = "row-menu-item";
    b.setAttribute("role", "menuitem");
    if (spec.disabled) {
      b.textContent = spec.label;
      b.disabled = true;
      b.title = "Select a single playlist to view its info";
    } else {
      b.textContent = spec.label;
      b.addEventListener("mouseenter", closeRowSubmenu);
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        closeRowMenu();
        spec.act();
      });
    }
    menu.append(b);
  }

  document.body.append(menu);
  rowMenuEl = menu;
  positionRowMenu(menu, anchor);
}

// Bulk hide/unhide playlists.
async function bulkTogglePlaylistHidden(names, disabled) {
  for (const name of names) {
    const { ok, data } = await sendJSON(
      `/api/playlists/${encodeURIComponent(name)}`, "PUT", { disabled });
    if (!ok) { alert((data && data.error) || "could not update playlist"); break; }
  }
  await loadPlaylists();
}

// Bulk delete playlists with a single confirmation.
async function bulkDeletePlaylists(names) {
  const many = names.length > 1;
  const msg = many
    ? `Delete ${names.length} playlists? This removes their .tasks/ directories and all tasks and runs.`
    : `Delete playlist "${names[0]}"? This removes .tasks/${names[0]}/ and all its tasks and runs.`;
  if (!confirm(msg)) return;
  for (const name of names) {
    const { ok, data } = await sendJSON(`/api/playlists/${encodeURIComponent(name)}`, "DELETE");
    if (!ok) { alert((data && data.error) || "could not delete playlist"); break; }
  }
  state.selectedPlaylist = null;
  state.selectedPlaylists = new Set();
  await loadPlaylists();
  try {
    const agg = await getJSON("/api/state");
    if (agg && agg.queues) {
      for (const [k, st] of Object.entries(agg.queues)) ingestQueueState(k, st);
    }
    syncActivePlaylist(agg && agg.active_playlist);
  } catch { /* keep current focus on a transient error */ }
  applyFocusedState();
  if (state.activePlaylist === null) await Promise.all([loadQueue(), loadRuns()]);
}

// The "library" row: the main `.tasks/` queue, rendered as a playlist. Selecting
// it activates the main queue (playlist = null), just like the Home tab.
function libraryRow() {
  const li = document.createElement("li");
  li.className = "pl-item pl-library";
  const active = state.activePlaylist === null;
  if (active) li.classList.add("active");
  li.addEventListener("click", () => activatePlaylist(null, "playlists"));
  li.addEventListener("dblclick", () => activatePlaylist(null, "queue"));

  li.append(playlistSpinner(isQueueRunning(null), isQueuePaused(null)));

  const main = document.createElement("div");
  main.className = "pl-main";
  const name = document.createElement("div");
  name.className = "pl-name";
  name.textContent = "library";
  const tag = document.createElement("span");
  tag.className = "pl-tag";
  tag.textContent = "main queue";
  name.append(tag);
  const meta = document.createElement("div");
  meta.className = "pl-meta";
  const n = state.libraryCount || 0;
  const count = `${n} ${n === 1 ? "task" : "tasks"}`;
  meta.textContent = active ? `${count} \u00b7 active queue` : count;
  main.append(name, meta);
  li.append(main);

  const info = document.createElement("button");
  info.className = "pl-info";
  info.title = "Get info";
  info.innerHTML = "&#9432;";
  info.addEventListener("click", (e) => {
    e.stopPropagation();
    openPlaylistInfo(LIBRARY_QUEUE);
  });
  li.append(info);

  const chev = document.createElement("button");
  chev.className = "upnext-chev pl-chev";
  chev.innerHTML = "&#8250;";
  chev.title = "Open the main queue";
  chev.addEventListener("click", (e) => {
    e.stopPropagation();
    activatePlaylist(null, "queue");
  });
  li.append(chev);
  return li;
}

function playlistRow(pl) {
  const li = document.createElement("li");
  li.className = "pl-item";
  li.dataset.playlist = pl.name;
  li.title = "Click to select · shift-click to multi-select · double-click to view playlist";
  const active = state.activePlaylist === pl.name;
  if (active) li.classList.add("active");
  if (pl.disabled) li.classList.add("pl-hidden");
  if (pl.name === state.selectedPlaylist) li.classList.add("cursor");
  if (state.selectedPlaylists.has(pl.name)) li.classList.add("selected");
  li.addEventListener("click", (e) => {
    selectPlaylist(pl.name, { extend: e.shiftKey });
  });
  li.addEventListener("dblclick", () => activatePlaylist(pl.name, "queue"));

  li.append(ciDot(pl.ci_state));
  li.append(playlistSpinner(isQueueRunning(pl.name), isQueuePaused(pl.name)));

  const main = document.createElement("div");
  main.className = "pl-main";
  const name = document.createElement("div");
  name.className = "pl-name";
  name.textContent = pl.name;
  const meta = document.createElement("div");
  meta.className = "pl-meta";
  const count = `${pl.task_count} ${pl.task_count === 1 ? "task" : "tasks"}`;
  meta.textContent = active ? `${count} \u00b7 active queue` : count;
  main.append(name, meta);
  const autoImport = autoImportBadge(pl);
  if (autoImport) main.append(autoImport);
  if (state.players[pl.name] && PAUSE_REASON_COPY[state.players[pl.name].pause_reason]) {
    const badge = document.createElement("span");
    badge.className = "badge paused-failures";
    badge.textContent = "paused";
    main.append(badge);
  }
  // A repo-level hold stops this playlist dispatching without changing
  // anything else on the row, so the queue would otherwise just look idle.
  // These holds never reach the Blocked page (it filters state = 'blocked'),
  // so this badge is the only place they surface.
  // Appended inside `pl-main`, not to the row: the row's own children are
  // positional (dot, spinner, main, pause, +, info).
  if (pl.hold && pl.hold.tasks > 0) {
    const badge = document.createElement("span");
    const ci = pl.hold.kind === "ci_red";
    badge.className = "badge " + (ci ? "hold-ci" : "hold-repo");
    const n = pl.hold.tasks;
    badge.textContent = `${ci ? "CI hold" : "repo missing"} \u00b7 ${n}`;
    badge.title = ci
      ? `${n} ${n === 1 ? "task is" : "tasks are"} held until this repo's main is green again.`
        + (pl.hold.detail ? `\n${pl.hold.detail}` : "")
        + (pl.hold.url ? `\n${pl.hold.url}` : "")
      : `${n} ${n === 1 ? "task is" : "tasks are"} held: the bound repo is not present in the workspace.`;
    main.append(badge);
  }
  li.append(main);

  if (pl.schedules_failed > 0) {
    const badge = document.createElement("span");
    badge.className = "badge schedule-attention";
    badge.textContent = `schedule paused \u00b7 ${pl.schedules_failed}`;
    badge.title = "A scheduled run failed. Open this playlist's Scheduled tab.";
    main.append(badge);
  }

  // Paused queues carry a persistent pause icon just left of the "+", so the
  // Playlists screen shows at a glance which queues are held. Clicking it (or
  // "Play" in the row menu) resumes and the icon goes away.
  if (isQueuePaused(pl.name)) li.append(playlistPauseButton(pl.name));

  // Add task: shortcut to create a new task directly in this queue.
  const addTask = document.createElement("button");
  addTask.className = "pl-add-task";
  addTask.title = "Add a task to this playlist";
  addTask.innerHTML = "&#43;";
  addTask.addEventListener("click", (e) => {
    e.stopPropagation();
    openCreateTaskForPlaylist(pl.name);
  });
  li.append(addTask);

  const info = document.createElement("button");
  info.className = "pl-info";
  info.title = "Get info";
  info.innerHTML = "&#9432;";
  info.addEventListener("click", (e) => {
    e.stopPropagation();
    openPlaylistInfo(pl.name);
  });
  li.append(info);

  li.append(playlistMenuButton(pl));

  // The chevron switches to this playlist and drops straight into its Queue.
  const chev = document.createElement("button");
  chev.className = "upnext-chev pl-chev";
  chev.innerHTML = "&#8250;";
  chev.title = "Open this playlist's queue";
  chev.addEventListener("click", (e) => {
    e.stopPropagation();
    activatePlaylist(pl.name, "queue");
  });
  li.append(chev);
  return li;
}

// Fill the add-queue repo dropdown from the known-repos snapshot, keeping the
// leading "inherit / none" option. Best-effort: an empty snapshot just leaves
// the single inherit option.
function fillPlaylistRepoOptions() {
  const select = $("playlist-repo");
  if (!select) return;
  const known = (state.repos && Array.isArray(state.repos.repos))
    ? state.repos.repos.map((r) => r.name)
    : [];
  select.innerHTML = "";
  const blank = document.createElement("option");
  blank.value = "";
  blank.textContent = "— inherit / none —";
  select.append(blank);
  for (const name of known) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    select.append(opt);
  }
  select.value = "";
}

function openPlaylistCreate() {
  $("playlist-name").value = "";
  if ($("playlist-validate")) $("playlist-validate").value = "";
  if ($("playlist-auto-resolve")) $("playlist-auto-resolve").value = "";
  fillPlaylistRepoOptions();
  $("playlist-error").hidden = true;
  $("playlist-modal").hidden = false;
  $("playlist-name").focus();
}

// Collect the queue-specific options from the add-queue form. Only fields the
// operator actually set are returned, so unset fields inherit the main queue's
// value rather than being written as blanks.
function collectPlaylistConfig() {
  const out = {};
  const repo = $("playlist-repo") ? $("playlist-repo").value : "";
  if (repo) out.repo = repo;
  // Validate is intentionally not trimmed away: a single space is the explicit
  // "disable validation" sentinel the backend understands.
  if ($("playlist-validate")) {
    const validate = $("playlist-validate").value;
    if (validate !== "") out.validate = validate;
  }
  const ar = $("playlist-auto-resolve") ? $("playlist-auto-resolve").value : "";
  if (ar) out.auto_resolve = ar;
  return out;
}

async function savePlaylist() {
  const name = $("playlist-name").value.trim();
  if (!name) {
    $("playlist-error").textContent = "name is required";
    $("playlist-error").hidden = false;
    return;
  }
  const { ok, data } = await sendJSON("/api/playlists", "POST", { name });
  if (!ok) {
    $("playlist-error").textContent = (data && data.error) || "could not create playlist";
    $("playlist-error").hidden = false;
    return;
  }
  // Persist the queue-specific options against the freshly-created queue. The
  // endpoint is server-only, so a manager backend (which lacks it) simply skips
  // this step — the queue is still created with its defaults.
  const config = collectPlaylistConfig();
  if (data && data.name && Object.keys(config).length) {
    const res = await sendJSON(
      `/api/queue/config?queue=${encodeURIComponent(data.name)}`, "PUT", config,
    );
    if (!res.ok && res.data && res.data.error) {
      $("playlist-error").textContent = res.data.error;
      $("playlist-error").hidden = false;
      return;
    }
  }
  $("playlist-modal").hidden = true;
  await loadPlaylists();
  // Activating a freshly-created playlist drops you straight into its queue.
  if (data && data.name) activatePlaylist(data.name, "queue");
}

// Toggle a playlist's hidden/disabled flag via the playlist PUT endpoint, then
// reload the list so the row re-renders (muted + "unhide" when revealed, gone
// when re-hidden with the toggle off). Disabling also parks it server-side.
async function togglePlaylistHidden(name, disabled) {
  const { ok, data } = await sendJSON(
    `/api/playlists/${encodeURIComponent(name)}`, "PUT", { disabled });
  if (!ok) {
    alert((data && data.error) || "could not update playlist");
    return;
  }
  await loadPlaylists();
}

async function deletePlaylist(name) {
  if (!confirm(`Delete playlist "${name}"? This removes .tasks/${name}/ and all its tasks and runs.`)) return;
  const { ok, data } = await sendJSON(`/api/playlists/${encodeURIComponent(name)}`, "DELETE");
  if (!ok) {
    alert((data && data.error) || "could not delete playlist");
    return;
  }
  await loadPlaylists();
  // Deleting the active playlist drops back to main; resync focus + per-queue
  // states from the server, then reflect the (now focused) queue.
  try {
    const agg = await getJSON("/api/state");
    if (agg && agg.queues) {
      for (const [k, st] of Object.entries(agg.queues)) ingestQueueState(k, st);
    }
    syncActivePlaylist(agg && agg.active_playlist);
  } catch { /* keep current focus on a transient error */ }
  applyFocusedState();
  if (state.activePlaylist === null) await Promise.all([loadQueue(), loadRuns()]);
}

// --------------------------------------------------------------------------
// Playlist-info pane (full-area takeover, task-detail style)
// --------------------------------------------------------------------------
// Exposes two editable string properties of a playlist — its name and its
// repository (the queue's default-repo binding) — with a bottom Save button.
// The `<` chevron at the top-left cancels (discards edits) and returns to the
// page that opened it: the ⓘ on a playlist row, or Up Next's own ⓘ.

function openPlaylistInfo(name) {
  if (!name) return;
  if (state.view !== "playlist-info") state.playlistInfoReturn = state.view;
  state.playlistInfoName = name;
  state.playlistInfoData = null;  // loaded in renderPlaylistInfo
  setView("playlist-info");
}

function closePlaylistInfo() {
  state.playlistInfoName = null;
  state.playlistInfoData = null;
  setView(state.playlistInfoReturn);
  // The repository or a reviewer may have changed there.
  if (state.view === "queue") loadQueue();
}

function renderPlaylistInfo() {
  const name = state.playlistInfoName;
  const body = $("playlist-info-body");
  if (!name || !body) return;
  // Back from a page opened here: the fields still hold any unsaved edits, so
  // only the reviewers' state is fetched again.
  if (state.playlistInfoData) { reloadJanitor(); return; }
  $("playlist-info-title").textContent = name === LIBRARY_QUEUE ? "Queue info" : "Playlist info";
  const url = name === LIBRARY_QUEUE
    ? "/api/main/info"
    : `/api/playlists/${encodeURIComponent(name)}`;
  getJSON(url)
    .then((info) => {
      if (state.playlistInfoName !== name) return;
      if (!info || info.error) {
        body.innerHTML = "";
        const p = document.createElement("p");
        p.className = "empty";
        p.textContent = (info && info.error) || "playlist not found";
        body.append(p);
        return;
      }
      state.playlistInfoData = info;
      buildPlaylistInfoContent(info);
    })
    .catch(() => { /* keep the current render on a transient error */ });
}

function buildPlaylistInfoContent(info) {
  const body = $("playlist-info-body");
  if (!body) return;
  body.innerHTML = "";
  const isLibrary = state.playlistInfoName === LIBRARY_QUEUE;
  $("playlist-info-title").textContent = isLibrary ? "library" : info.name;

  const nameField = playlistInfoField("Name", info.name, "playlist-info-name",
    isLibrary ? "the main queue (not renameable)" : "the playlist's name (also its on-disk queue)");
  if (isLibrary) {
    const input = nameField.querySelector("input");
    if (input) input.readOnly = true;
  }
  const repoField = playlistInfoField("Repository", info.repository || "",
    "playlist-info-repo", "the workspace repo this playlist's tasks target");
  const validateField = playlistInfoField("Validate command", info.validate || "",
    "playlist-info-validate", "e.g. just validate");
  body.append(nameField, repoField, validateField, ciMonitoringField(info));

  // Description + notes are playlist prose (persisted in the queue config); the
  // library (main queue) has no config path for them, so they show only for a
  // named playlist. Description is a one-line summary; Notes is free-form
  // markdown with a MARKDOWN | PREVIEW segmented control, like the task BRIEF.
  if (!isLibrary) {
    const descField = playlistInfoField("Description", info.description || "",
      "playlist-info-description", "one-sentence summary");
    body.append(descField, markdownField("Notes", info.notes || "", "playlist-info-notes",
      { rows: 6, placeholder: "free-form notes (markdown)" }));
  }

  body.append(...janitorSections(isLibrary ? null : info.name));

  const actions = document.createElement("div");
  actions.className = "detail-actions";
  const err = document.createElement("p");
  err.className = "error detail-save-error";
  err.hidden = true;
  const saveBtn = document.createElement("button");
  saveBtn.className = "btn primary";
  saveBtn.textContent = "Save";
  saveBtn.addEventListener("click", () => savePlaylistInfo(info, err));
  actions.append(err, saveBtn);
  body.append(actions);
}

function playlistInfoField(label, value, id, placeholder) {
  const field = document.createElement("label");
  field.className = "detail-field";
  const span = document.createElement("span");
  span.className = "detail-field-label";
  span.textContent = label;
  const input = document.createElement("input");
  input.type = "text";
  input.id = id;
  input.value = value || "";
  if (placeholder) input.placeholder = placeholder;
  field.append(span, input);
  return field;
}

// The playlist/library detail page's CI-monitoring field: the same shared
// control as the Repos page's queue-binding row (ciMonitoringControl, above),
// just below "Validate command" so both operator paths carry the switch. It
// persists on click, not on Save, so a successful toggle only updates the
// cached `state.playlistInfoData` -- rebuilding the whole panel from a
// refetch here would discard any unsaved edits sitting in the Name/
// Repository/Validate/Description/Notes fields above and below it.
function ciMonitoringField(info) {
  const field = document.createElement("div");
  field.className = "detail-field";
  const span = document.createElement("span");
  span.className = "detail-field-label";
  span.textContent = "CI monitoring";
  const isLibrary = state.playlistInfoName === LIBRARY_QUEUE;
  const queueLabel = isLibrary ? "main" : info.name;
  field.append(span, ciMonitoringControl(queueLabel, info.ci_monitoring, (value) => {
    if (state.playlistInfoData) state.playlistInfoData.ci_monitoring = value;
  }));
  return field;
}

// A markdown field: an editable textarea with a MARKDOWN | PREVIEW segmented
// control pinned to the label row, mirroring the task-detail BRIEF editor.
// MARKDOWN shows the textarea (`id`, read by whoever saves it); PREVIEW renders
// the buffered markdown read-only.
function markdownField(label, value, id, { rows, placeholder = "" }) {
  const field = document.createElement("div");
  field.className = "detail-field";

  const head = document.createElement("div");
  head.className = "detail-field-label-row";
  const span = document.createElement("span");
  span.className = "detail-field-label";
  span.textContent = label;

  const area = document.createElement("textarea");
  area.id = id;
  area.rows = rows;
  area.value = value || "";
  area.placeholder = placeholder;
  area.className = "detail-brief-edit";

  const preview = document.createElement("div");
  preview.className = "detail-brief markdown-body";

  const seg = document.createElement("div");
  seg.className = "segmented brief-view-seg";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", `${label} view`);
  const setView = (view) => {
    const previewing = view === "preview";
    area.hidden = previewing;
    preview.hidden = !previewing;
    if (previewing) preview.innerHTML = renderMarkdown(area.value);
    for (const b of seg.children) {
      const on = b.dataset.view === view;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    }
  };
  for (const [label, view] of [["Markdown", "markdown"], ["Preview", "preview"]]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "seg-opt";
    b.textContent = label;
    b.dataset.view = view;
    b.addEventListener("click", () => setView(view));
    seg.append(b);
  }

  head.append(span, seg);
  field.append(head, area, preview);
  setView("markdown");
  return field;
}

async function savePlaylistInfo(info, errEl) {
  const isLibrary = state.playlistInfoName === LIBRARY_QUEUE;
  const nameEl = $("playlist-info-name");
  const repoEl = $("playlist-info-repo");
  const validateEl = $("playlist-info-validate");
  const newName = (nameEl ? nameEl.value : info.name).trim();
  const newRepo = (repoEl ? repoEl.value : "").trim();
  const newValidate = validateEl ? validateEl.value : "";
  if (!newName) {
    if (errEl) { errEl.textContent = "name is required"; errEl.hidden = false; }
    return;
  }
  // First, because a rename moves the reviewers and a new repository turns them off.
  const janitorError = await saveJanitorDrafts();
  if (janitorError) {
    if (errEl) { errEl.textContent = janitorError; errEl.hidden = false; }
    return;
  }

  if (isLibrary) {
    const payload = {};
    if (newRepo !== (info.repository || "")) payload.repo = newRepo;
    if (newValidate !== (info.validate || "")) payload.validate_cmd = newValidate;
    if (!Object.keys(payload).length) { closePlaylistInfo(); return; }
    const { ok, data } = await sendJSON("/api/queue/config?queue=", "PUT", payload);
    if (!ok) {
      if (errEl) { errEl.textContent = (data && data.error) || "could not save queue config"; errEl.hidden = false; }
      return;
    }
    closePlaylistInfo();
    return;
  }

  // Send only the fields that changed: a rename is a separate, heavier op than
  // a repo edit, so leaving name untouched avoids a needless directory move.
  const descEl = $("playlist-info-description");
  const notesEl = $("playlist-info-notes");
  const newDesc = descEl ? descEl.value.trim() : "";
  const newNotes = notesEl ? notesEl.value : "";
  const payload = {};
  if (newName !== info.name) payload.name = newName;
  if (newRepo !== (info.repository || "")) payload.repository = newRepo;
  if (newValidate !== (info.validate || "")) payload.validate = newValidate;
  if (newDesc !== (info.description || "")) payload.description = newDesc;
  if (newNotes !== (info.notes || "")) payload.notes = newNotes;
  if (!Object.keys(payload).length) { closePlaylistInfo(); return; }
  const { ok, data } = await sendJSON(
    `/api/playlists/${encodeURIComponent(info.name)}`, "PUT", payload);
  if (!ok) {
    if (errEl) { errEl.textContent = (data && data.error) || "could not save playlist"; errEl.hidden = false; }
    return;
  }
  // A rename changes the active queue's identity; reload the list and, when the
  // renamed queue was the focused one, carry the focus label across locally
  // (the backend already migrated its own focus/state on rename).
  await loadPlaylists();
  const finalName = (data && data.name) || newName;
  if (state.activePlaylist === info.name && finalName !== info.name) {
    syncActivePlaylist(finalName);
  }
  closePlaylistInfo();
}

// Scan the workspace for git repos and create/refresh a playlist for each, then
// refresh the Playlists list. Disabled-on-click to avoid double submits.
async function rescanPlaylists(btn) {
  if (btn) btn.disabled = true;
  try {
    const { ok, data } = await sendJSON("/api/playlists/rescan", "POST", {});
    if (!ok) {
      alert((data && data.error) || "could not rescan workspace");
      return;
    }
    if (data && Array.isArray(data.playlists)) {
      state.playlists = data.playlists;
      renderPlaylists();
    } else {
      await loadPlaylists();
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// The editable settings inside the detail pane's SETTINGS panel: a single
// wrapping row holding the on/off switches (Enabled, Evergreen, Auto-merge,
// Draft) as one segmented control, the model dropdown, and the priority
// segmented control (P0–P5) — all in line. Toggling a switch or changing the
// model/priority buffers the change into `state.detailDraft` — nothing is
// persisted until Save. When the pane is too narrow for one line the controls
// wrap into a left-aligned two-column flow (switches / model / priority).
// Edits are blocked while the task is the live track (its spec mustn't change
// under a running worker).
function settingsControls(brief, draft, rerender, locked, creating) {
  const wrap = document.createElement("div");

  const row = document.createElement("div");
  row.className = "settings-row";

  // STATUS — mutually exclusive: Ready, Disabled, Quarantine, Completed
  const statusSeg = labeledSegment("Status", "Task status", locked, rerender,
    statusOptions(draft));

  // ATTRIBUTES — independent toggles: Evergreen, Loop, Split. Loop is disabled
  // while a Workflow is selected (mutually exclusive, spec §4); Split and
  // Evergreen compose with workflows.
  const attrSeg = labeledSegment("Attributes", "Task attributes", locked, rerender, [
    ["Evergreen", () => !!draft.evergreen, (on) => { draft.evergreen = on; },
      () => isRepeating(draft)],
    ["Loop", () => !!draft.loop, (on) => { if (!draft.workflow) draft.loop = on; },
      () => !!draft.workflow || isRepeating(draft)],
    ["Split", () => !!draft.split, (on) => { draft.split = on; },
      () => isRepeating(draft)],
  ]);

  // PR — independent toggles: Draft, Auto-merge
  const prSeg = labeledSegment("PR", "Pull request settings", locked, rerender, [
    ["Draft", () => !!draft.draft, (on) => { draft.draft = on; }],
    ["Auto-merge", () => !!draft.automerge, (on) => { draft.automerge = on; }],
  ]);

  row.append(
    statusSeg,
    attrSeg,
    prSeg,
    modelSelect(brief, draft, locked),
    prioritySegment(draft, rerender, locked),
    repoOverride(draft, locked),
  );
  // BRIEF MODE — Off | Enhance | Workflow. Enhance is create-only (it rewrites
  // the brief before the file is written); the Workflow selection applies on
  // both create and edit, so the segment is shown in both flavours.
  row.append(enhanceSegment(draft, rerender, locked, creating));
  wrap.append(row, repeatControl(brief, draft, rerender, locked));

  if (draft.loop) {
    wrap.append(loopSettings(draft, rerender, locked));
  }

  if (locked) {
    const note = document.createElement("div");
    note.className = "ctl-note";
    note.textContent = "Abort the run to edit this task.";
    wrap.append(note);
  }
  return wrap;
}

function statusOptions(draft) {
  // A schedule is only ever active or paused; `disabled` carries the choice so
  // that it survives turning Repeat on or off.
  if (isRepeating(draft)) {
    return [["Active", false], ["Paused", true]].map(([label, paused]) => [
      label, () => !!draft.disabled === paused, () => { draft.disabled = paused; },
    ]);
  }
  // "Ready" means no hold of any kind — neither a frontmatter flag nor the
  // manager's blocked overlay. "Blocked" is manager-owned (a DB hold): it can
  // only be *shown* selected, never set by hand, so its setter is a no-op.
  // Selecting Ready (or any other status) clears the blocked overlay locally;
  // Save then issues the release (see saveDetail).
  // "Expired" is manager-owned in the same way, and gives way to any other hold.
  const held = () => !!(draft.disabled || draft.quarantined || draft.failed
                        || draft.completed || draft.blocked);
  const statuses = [
    ["Ready",      () => !held() && !draft.expired],
    ["Expired",    () => !held() && !!draft.expired],
    ["Disabled",   () => !!draft.disabled],
    ["Failed",     () => !!draft.failed],
    ["Blocked",    () => !!draft.blocked],
    ["Quarantine", () => !!draft.quarantined],
    ["Completed",  () => !!draft.completed],
  ];
  return statuses.map(([label, isOn]) => [label, isOn, (on) => {
    if (!on) return;
    // Blocked is not hand-settable; clicking it is inert (it stays whatever the
    // manager overlay says). Any other selection moves off Blocked.
    if (label === "Blocked" || label === "Expired") return;
    draft.disabled = label === "Disabled";
    draft.quarantined = label === "Quarantine";
    draft.failed = label === "Failed";
    draft.completed = label === "Completed";
    draft.blocked = false;
    draft.expired = false;
  }]);
}

function labeledSegment(label, ariaLabel, locked, rerender, switches) {
  const group = document.createElement("div");
  group.className = "seg-group";
  const lbl = document.createElement("span");
  lbl.className = "seg-group-label";
  lbl.textContent = label;
  const seg = document.createElement("div");
  seg.className = "segmented";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", ariaLabel);
  for (const [text, getOn, setOn, isDisabled] of switches) {
    const seg_btn = document.createElement("button");
    seg_btn.type = "button";
    seg_btn.className = "seg-opt";
    seg_btn.textContent = text;
    const on = getOn();
    seg_btn.classList.toggle("on", on);
    seg_btn.setAttribute("aria-pressed", on ? "true" : "false");
    seg_btn.disabled = locked || (typeof isDisabled === "function" && isDisabled());
    seg_btn.addEventListener("click", () => {
      setOn(!getOn());
      if (typeof rerender === "function") rerender();
    });
    seg.append(seg_btn);
  }
  group.append(lbl, seg);
  return group;
}

// The create pane's brief-mode control: Off | Enhance | Workflow (spec §4).
// Off queues the brief verbatim; Enhance runs the AI rewrite on create;
// Workflow runs a declarative multi-step definition. Selecting Workflow reveals
// a definition picker + optional planner-model input, and disables the Loop
// toggle (mutually exclusive — enforced in the UI); an active Loop disables the
// Workflow option in turn. Split and Evergreen compose freely.
function enhanceSegment(draft, rerender, locked, creating) {
  const group = document.createElement("div");
  group.className = "seg-group";
  const lbl = document.createElement("span");
  lbl.className = "seg-group-label";
  lbl.textContent = "Brief mode";
  const seg = document.createElement("div");
  seg.className = "segmented";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", "Brief mode");

  const mode = draft.workflow ? "workflow" : (draft.enhance ? "enhance" : "off");
  const loopOn = !!draft.loop;
  const options = [
    ["Off", "off", false],
    // Enhance-on-create only exists on the create pane.
    ...(creating ? [["Enhance", "enhance", false]] : []),
    // Loop and Workflow are mutually exclusive (spec §4): the Loop toggle
    // disables the Workflow option here, and choosing Workflow clears Loop.
    ["Workflow", "workflow", loopOn || isRepeating(draft)],
  ];
  for (const [text, val, disabledExtra] of options) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "seg-opt";
    b.textContent = text;
    const on = val === mode;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
    b.disabled = locked || disabledExtra;
    if (val === "workflow" && loopOn) {
      b.title = "Disabled while Loop is on (mutually exclusive)";
    }
    b.addEventListener("click", () => {
      if (val === "off") { draft.enhance = false; draft.workflow = ""; }
      else if (val === "enhance") { draft.enhance = true; draft.workflow = ""; }
      else if (val === "workflow") {
        draft.enhance = false;
        draft.loop = false;  // mutually exclusive
        // Default to the first loaded definition if none chosen yet.
        const names = Object.keys(state.workflows || {});
        if (!draft.workflow) draft.workflow = names[0] || "";
      }
      if (typeof rerender === "function") rerender();
    });
    seg.append(b);
  }
  group.append(lbl, seg);

  // Workflow detail: definition picker + optional planner-model input.
  if (mode === "workflow") {
    const picker = document.createElement("select");
    picker.className = "wf-picker";
    picker.disabled = locked;
    const names = Object.keys(state.workflows || {});
    for (const name of names) {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      opt.selected = name === draft.workflow;
      picker.append(opt);
    }
    picker.addEventListener("change", () => {
      draft.workflow = picker.value;
      if (typeof rerender === "function") rerender();
    });

    const planner = document.createElement("input");
    planner.type = "text";
    planner.className = "wf-planner";
    planner.placeholder = "planner model (optional)";
    planner.value = draft.planner_model || "";
    planner.disabled = locked;
    planner.addEventListener("input", () => { draft.planner_model = planner.value.trim(); });

    // Edit/new affordance beside the picker (workflow-editor spec §5): opens
    // the visual editor on the chosen definition.
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "ghost-btn wf-edit-btn";
    editBtn.textContent = "Edit…";
    editBtn.title = "Open the workflow editor";
    editBtn.addEventListener("click", () => {
      if (typeof openWorkflowEditor === "function") {
        openWorkflowEditor(draft.workflow || null);
      }
    });

    // Step-path hint for the chosen definition.
    const steps = workflowSteps(draft.workflow);
    const hint = document.createElement("span");
    hint.className = "wf-steps-hint";
    hint.textContent = steps.join(" → ");

    group.append(picker, editBtn, planner, hint);
  }
  return group;
}

function loopSettings(draft, rerender, locked) {
  const row = document.createElement("div");
  row.className = "settings-row loop-settings";

  const label = document.createElement("span");
  label.className = "model-label";
  label.textContent = "Turns limit";

  const hasLimit = draft.loop_max_iterations > 0;

  const seg = document.createElement("div");
  seg.className = "segmented";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", "Turns limit");
  for (const [text, val] of [["Off", false], ["On", true]]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "seg-opt";
    b.textContent = text;
    const on = val === hasLimit;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
    b.disabled = locked;
    b.addEventListener("click", () => {
      if (val) {
        if (draft.loop_max_iterations <= 0) draft.loop_max_iterations = 10;
      } else {
        draft.loop_max_iterations = 0;
      }
      if (typeof rerender === "function") rerender();
    });
    seg.append(b);
  }

  row.append(label, seg);

  if (hasLimit) {
    const numLabel = document.createElement("span");
    numLabel.className = "model-label";
    numLabel.textContent = "Max iterations";
    const input = document.createElement("input");
    input.type = "number";
    input.className = "ctl-select loop-max-input";
    input.min = "1";
    input.max = "1000";
    input.value = String(draft.loop_max_iterations);
    input.disabled = locked;
    input.addEventListener("change", () => {
      const v = parseInt(input.value, 10);
      draft.loop_max_iterations = (isNaN(v) || v < 1) ? 1 : v;
      input.value = String(draft.loop_max_iterations);
    });
    row.append(numLabel, input);
  }

  return row;
}

function prioritySegment(draft, rerender, locked) {
  const group = document.createElement("div");
  group.className = "seg-group";
  const lbl = document.createElement("span");
  lbl.className = "seg-group-label";
  lbl.textContent = "Priority";
  const seg = document.createElement("div");
  seg.className = "segmented";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", "Task priority (P0 highest, P5 lowest)");
  const current = typeof draft.priority === "number" ? draft.priority : 5;
  for (let level = 0; level <= 5; level++) {
    const seg_btn = document.createElement("button");
    seg_btn.type = "button";
    seg_btn.className = "seg-opt";
    seg_btn.textContent = "P" + level;
    seg_btn.title = level === 0 ? "P0 — highest" : level === 5 ? "P5 — lowest" : "P" + level;
    const on = current === level;
    seg_btn.classList.toggle("on", on);
    seg_btn.setAttribute("aria-pressed", on ? "true" : "false");
    seg_btn.disabled = locked;
    seg_btn.addEventListener("click", () => {
      draft.priority = level;
      if (typeof rerender === "function") rerender();
    });
    seg.append(seg_btn);
  }
  group.append(lbl, seg);
  return group;
}

// The model dropdown, right-aligned in line with the segmented switches. Its
// value is buffered into the draft; "Default" clears the pinned model so the
// task inherits the config default.
function modelSelect(brief, draft, locked) {
  const options = brief.model_options || [];
  const effectiveModel = (brief.frontmatter && brief.frontmatter.model) || "";
  const wrap = document.createElement("label");
  wrap.className = "model-select";
  const span = document.createElement("span");
  span.className = "model-label";
  span.textContent = "Model";
  const select = document.createElement("select");
  select.className = "ctl-select";
  select.disabled = locked;
  const current = draft.model || "default";
  const values = ["default", ...options];
  if (current !== "default" && !values.includes(current)) values.push(current);
  for (const v of values) {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = v === "default"
      ? (current === "default" && effectiveModel ? `Default (${effectiveModel})` : "Default")
      : v;
    select.append(opt);
  }
  select.value = current;
  select.addEventListener("change", () => { draft.model = select.value; });
  wrap.append(span, select);
  return wrap;
}

// The optional per-task target-repo override, in line with the model dropdown
// and populated from `/api/repos`. The empty choice clears the override so the
// task uses its queue's default repo; a value pins this task to that repo
// regardless of the queue default. When the active queue has a configured repo
// we label the empty option with that name so the user sees what they'd inherit
// rather than the opaque "Inherit" label.
function repoOverride(draft, locked) {
  const wrap = document.createElement("label");
  wrap.className = "model-select repo-override";
  const span = document.createElement("span");
  span.className = "model-label";
  span.textContent = "Repo";
  const queueKey = focusedQueueKey();
  const queueEntry = (state.repos && Array.isArray(state.repos.queues))
    ? state.repos.queues.find((q) => q.queue === queueKey)
    : null;
  const inheritedRepo = (queueEntry && queueEntry.repo) || null;
  const emptyLabel = inheritedRepo ? `${inheritedRepo} (inherited)` : "Inherit";
  const select = repoSelect(draft.repo, emptyLabel);
  select.disabled = locked;
  select.addEventListener("change", () => { draft.repo = select.value; });
  wrap.append(span, select);
  return wrap;
}

// Seed a fresh edit buffer from a freshly-read brief. `model` carries the raw,
// file-only pin ("default" when the file inherits the config default) so the
// dropdown round-trips without forcing a model onto an inheriting task.
function draftFromBrief(brief) {
  const raw = brief.frontmatter_raw || {};
  return {
    // A new task has no file behind it (brief.task is null) and no title yet, so
    // its draft title must start as an empty string — never `undefined`/`null`,
    // which an <input>.value would render as the literal text "undefined".
    title: brief.title || brief.task || "",
    body: brief.body || "",
    notes: brief.notes || "",
    // The operator's pre-enhancement text, preserved in the file below the
    // original-brief marker. In the create pane this is the field being typed.
    original_brief: brief.original_brief || "",
    // Enhance-on-create: off by default for new tasks (ignored when editing).
    enhance: false,
    // Workflow selection (§3.2): the definition name (empty = no workflow) and
    // the optional planner-role model override.
    workflow: raw.workflow || "",
    planner_model: raw.planner_model || "",
    disabled: !!brief.disabled,
    quarantined: !!brief.quarantined,
    failed: !!brief.failed,
    completed: !!brief.completed,
    // The manager-owned blocked overlay (a DB hold, not frontmatter). Seeded
    // so the STATUS control can show "Blocked" as the selected status and a
    // Ready selection can release the hold on Save. `blockedInitial` records
    // the seed value so Save only issues a release when the operator actually
    // moved OFF Blocked (rather than on every save of a blocked task).
    blocked: !!(state.blockedTasks && brief.task && state.blockedTasks[brief.task]),
    blockedInitial: !!(state.blockedTasks && brief.task && state.blockedTasks[brief.task]),
    // The last run expired. Works like Blocked: shown by the manager, and
    // cleared on Save once the operator picks another status.
    expired: !!(brief.task && state.expiredTasks[brief.task]),
    expiredInitial: !!(brief.task && state.expiredTasks[brief.task]),
    evergreen: !!brief.evergreen,
    automerge: !!(brief.frontmatter && brief.frontmatter.automerge),
    draft: !!(brief.frontmatter && brief.frontmatter.draft),
    model: raw.model || "default",
    priority: (brief.frontmatter && typeof brief.frontmatter.priority === "number")
      ? brief.frontmatter.priority
      : 5,
    // The per-task target-repo override, file-only (empty = inherit the queue
    // default). Read from the raw frontmatter so an inheriting task stays empty.
    repo: raw.repo || "",
    // Ralph-loop mode: when on, the worker runs iterative self-referential
    // development instead of a single pass.
    loop: !!(raw.loop),
    loop_max_iterations: typeof raw.loop_max_iterations === "number" ? raw.loop_max_iterations : 0,
    // Split (decomposition) mode: worker writes subtask briefs instead of
    // implementing the spec directly.
    split: !!(brief.frontmatter && brief.frontmatter.split),
    // The Repeat control (schedules.js). A schedule's brief carries `timing`.
    repeat: repeatFromTiming(brief.timing),
    hasAttachments: !!raw.attachments,
    // Task documents (spec §6): a normalised list of `{path, range?, as?, steps?}`
    // objects derived from `docs:` frontmatter, so the UI edits chips and the
    // draft round-trips through PATCH. Missing / string form parses in
    // `docsFromRaw` below.
    docs: docsFromRaw(raw.docs),
    // Attachment names are surfaced from the server's Documents endpoint
    // (loaded lazily by the Documents panel — see `loadDocumentsSummary`).
    // A create pane buffers pending uploads here until the task exists.
    pendingAttachments: [],
  };
}

// Parse a `docs:` frontmatter value (single string, comma-separated, JSON list,
// or list of objects) into the UI's normalised chip list. Mirrors the Python
// `parse_docs_field` shape (bare string → `{path}`); block-list `docs:\n  - x`
// forms aren't visible in the raw frontmatter dict, so those come back as "".
function docsFromRaw(raw) {
  if (raw === null || raw === undefined) return [];
  if (Array.isArray(raw)) {
    return raw.map((v) => (typeof v === "string" ? { path: v } : { ...v }));
  }
  const text = String(raw).trim();
  if (!text) return [];
  if (text.startsWith("[") || text.startsWith("{")) {
    try {
      const parsed = JSON.parse(text);
      if (Array.isArray(parsed)) {
        return parsed.map((v) => (typeof v === "string" ? { path: v } : { ...v }));
      }
      if (parsed && typeof parsed === "object") return [{ ...parsed }];
    } catch { /* fall through to comma-split */ }
  }
  return text.split(",").map((s) => s.trim()).filter(Boolean)
    .map((path) => ({ path }));
}

// Serialise the draft's `docs` list into the compact JSON the API accepts.
// Returns `null` for an empty list (clears the frontmatter key).
function docsToPayload(docs) {
  if (!docs || !docs.length) return [];
  return docs.map((d) => {
    const bare = d.path && !d.range && !d.as && (!d.steps || !d.steps.length);
    return bare ? d.path : {
      path: d.path,
      ...(d.range ? { range: d.range } : {}),
      ...(d.as ? { as: d.as } : {}),
      ...(d.steps && d.steps.length ? { steps: d.steps } : {}),
    };
  });
}

// --------------------------------------------------------------------------
// Task-brief detail view (deep-linkable)
// --------------------------------------------------------------------------
// The brief detail reflects the *selected* task, falling back to the *running*
// task when nothing is selected. It shows the task file's brief (title, body,
// frontmatter) plus live status/log when that task is the one playing. Opened by
// option-clicking a queue row, and deep-linked via the `#task=<id>` URL hash.

// Resolve which task the brief should show, honouring the selected→running
// fallback. Returns a task id or null.
function detailTarget() {
  return state.player.cursor || state.player.now_playing || null;
}

// Latest run record for a task across history (most recent first), or null.
function latestRecordFor(task) {
  for (const run of state.runs) {
    const rec = run.tasks.find((t) => t.task === task);
    if (rec) return { run, rec };
  }
  return null;
}

// Open the task-detail pane for a task. Resolves the selected/running fallback
// when no task is given. A task that has left the queue (completed and removed)
// has no editable spec, so it falls back to the read-only history run sheet.
async function openTaskDetail(task) {
  const target = task || detailTarget();
  if (!target) {
    alert("Nothing selected. Click a queue item first, or start a task.");
    return;
  }
  let brief;
  try {
    brief = await getJSON(`/api/tasks/${encodeURIComponent(target)}${queueParam()}`);
  } catch {
    brief = null;
  }
  if (!brief || brief.error) {
    const found = latestRecordFor(target);
    if (found) { openHistoryDetail(found.run, found.rec); return; }
    alert((brief && brief.error) || "task not found");
    return;
  }
  openDetailScreen(target);
}

// ----- shared detail-pane building blocks (editable + history) -----------

// The FILE / STATUS header that opens both flavours of the detail pane.
// The blocked reason is no longer shown here: it lives in its own expandable
// BLOCKED section below the LOG panel (see taskDetailContent).
// `enhanced` marks briefs that went through the enhance-on-create rewrite.
function detailStatusHead(task, status, enhanced) {
  const pairs = [["File", `${task}.md`], ["Status", stateLabel(status)]];
  if (enhanced) pairs.push(["Brief", "AI-enhanced"]);
  return metaGrid(pairs);
}

// The BLOCKED expando for a blocked task: collapsed by default, it reveals the
// blocked reason. Rendered below LOG and only while the task is blocked.
// To clear blocked status, set STATUS to Ready and save.
function blockedSection(overlay) {
  const bl = expando("Blocked", { open: false });
  const reason = document.createElement("p");
  reason.className = "blocked-reason";
  reason.textContent = (overlay && overlay.reason) || "This task is blocked.";
  bl.body.append(reason);
  const reasonText = (overlay && overlay.reason) || "";
  if (reasonText.includes("validation failed")) {
    const hint = document.createElement("p");
    hint.className = "blocked-hint muted";
    hint.textContent = (
      "If main is fixed, use Revalidate & land (below) to rebase onto main, "
      + "re-run validate, and squash the preserved work — no full re-run needed."
    );
    bl.body.append(hint);
  }
  return bl.panel;
}

// The EXPIRED section: why the last run was lost and what the retry waits for.
function expiredSection(info) {
  const ex = expando("Expired", { open: true });
  for (const line of [...expiredLines(info), "To clear this, set Status to Ready and save."]) {
    const p = document.createElement("p");
    p.className = "blocked-reason";
    p.textContent = line;
    ex.body.append(p);
  }
  return ex.panel;
}

// Thumbs up/down rating for a run — the operator's manual quality verdict,
// stored on the run row (PATCH /api/runs/{id}/rating; clicking the active
// thumb clears it). `onSaved` lets the caller refresh its local copy.
function ratingControls(runId, current, { onSaved = () => {} } = {}) {
  const wrap = document.createElement("div");
  wrap.className = "rating-row";
  const label = document.createElement("span");
  label.className = "seg-group-label";
  label.textContent = "Result";
  wrap.append(label);
  for (const [value, glyph, title] of [
    ["up", "\u{1F44D}", "Good result"],
    ["down", "\u{1F44E}", "Poor result"],
  ]) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "rate-btn" + (current === value ? " on" : "");
    btn.textContent = glyph;
    btn.title = title;
    btn.setAttribute("aria-pressed", current === value ? "true" : "false");
    btn.addEventListener("click", async () => {
      const next = current === value ? null : value;
      const { ok, data } = await sendJSON(
        `/api/runs/${encodeURIComponent(runId)}/rating`, "PATCH", { rating: next });
      if (!ok) { alert((data && data.error) || "could not save rating"); return; }
      onSaved(next);
    });
    wrap.append(btn);
  }
  return wrap;
}

// Apply a saved rating to the local run history (so re-renders reflect it
// without waiting for the next /api/runs reload).
function applyLocalRating(runId, rating) {
  for (const run of state.runs) {
    if (run.id !== runId) continue;
    for (const t of run.tasks) t.rating = rating;
  }
}

// The RUN DETAILS metaGrid pairs for a run + its task record: per-task window,
// per-phase timings (when instrumented), commit landing, and the worker that
// ran it.
function runDetailPairs(run, rec) {
  const pairs = [
    ["Started", rec.started_at || run.started_at ? new Date(rec.started_at || run.started_at).toLocaleString() : "—"],
    ["Finished", rec.finished_at || run.finished_at ? new Date(rec.finished_at || run.finished_at).toLocaleString() : "—"],
    ["Duration", taskDuration(rec) || formatDuration(run.started_at, run.finished_at) || "—"],
  ];
  // The target repo the run ran against (workspace-relative child name). Carried
  // on the task record or the run; older runs that predate the column omit it.
  const repo = rec.repo || run.repo;
  if (repo) pairs.push(["Repo", repo]);
  const worktree = rec.worktree;
  if (worktree) pairs.push(["Worktree", worktree]);
  const validateCmd = rec.validate_cmd ?? run.validate_cmd;
  pairs.push(["Validate command", validateCmd || "—"]);
  const t = rec.timings;
  if (t && typeof t === "object") {
    for (const [key, label] of [["worker", "Worker"], ["validate", "Validate"], ["commit", "Commit"]]) {
      const v = formatSecs(t[key]);
      if (v !== null) pairs.push([label + " time", v]);
    }
  }
  const shas = commitShaList(rec.commit_sha);
  const commitLabel = shas.length
    ? `landed (${shas.join(", ")})`
    : (rec.status === "error" ? "not landed" : "—");
  pairs.push(
    [shas.length > 1 ? "Commits" : "Commit", commitLabel],
  );
  if (rec.remote === "push" || rec.remote === "pr") {
    let pushLabel = "—";
    if (rec.pushed === true) pushLabel = rec.remote === "pr" ? "PR branch pushed" : "pushed to origin/main";
    else if (rec.pushed === false) pushLabel = rec.remote === "pr" ? "PR branch push failed" : "push to origin/main failed";
    pairs.push(["Remote", pushLabel]);
  } else if (rec.remote === "none" || (rec.commit_sha && rec.pushed == null && rec.remote == null)) {
    pairs.push(["Remote", "local only"]);
  }
  // The worker that ran the attempt — essential for diagnosing failures on a
  // multi-worker fleet. (Replaces the dead "Launched by" row: that key came
  // from the retired local run.json shape and /api/runs never serves it.)
  pairs.push(["Worker", rec.worker_id || "—"]);
  // Token usage and cost — only shown when the run carries this data.
  if (rec.model) pairs.push(["Model", rec.model]);
  if (typeof rec.turns === "number") pairs.push(["Turns", String(rec.turns)]);
  const inTok = typeof rec.input_tokens === "number" ? rec.input_tokens : null;
  const outTok = typeof rec.output_tokens === "number" ? rec.output_tokens : null;
  const cacheRead = typeof rec.cache_read_input_tokens === "number" ? rec.cache_read_input_tokens : null;
  if (inTok !== null || outTok !== null) {
    const inPart = inTok !== null
      ? `${compactTokens(inTok)} in${cacheRead ? ` (${compactTokens(cacheRead)} cached)` : ""}`
      : null;
    const tok = [inPart, outTok !== null ? `${compactTokens(outTok)} out` : null]
      .filter(Boolean).join(" · ");
    pairs.push(["Tokens", tok]);
  }
  if (typeof rec.cost_usd === "number") {
    pairs.push(["Cost", `$${rec.cost_usd.toFixed(4)}`]);
  }
  return pairs;
}

// ----- token breakdown (harness runs only) --------------------------------
// Attributes input-token growth to specific tool calls with zero extra API
// calls: no vendor splits input composition, but the harness owns the
// transcript, so turn N's input minus turn (N-1)'s output is (approximately)
// the tokens turn (N-1)'s tool results added — split proportionally by
// result_chars when a turn ran more than one tool. Turn 1's own input is the
// static prompt/setup baseline (charter + tool defs + brief).
function computeTokenBreakdown(perTurn) {
  if (!Array.isArray(perTurn) || perTurn.length === 0) return null;
  const foldedInput = (u) => {
    if (!u) return null;
    const inp = u.input_tokens;
    if (typeof inp !== "number") return null;
    return inp + (u.cache_creation_input_tokens || 0) + (u.cache_read_input_tokens || 0);
  };
  const setup = foldedInput(perTurn[0].usage);
  if (setup === null) return null;
  // added: tokens newly attributed to this turn's context growth.
  // survives: how many later turns re-sent it (added is billed `survives` times).
  const byTool = new Map(); // name -> { added, cumulative }
  let selfFeed = 0;
  let selfFeedCumulative = 0;
  const totalTurns = perTurn.length;
  for (let i = 1; i < perTurn.length; i++) {
    const prev = perTurn[i - 1];
    const curInput = foldedInput(perTurn[i].usage);
    const prevOutput = prev.usage && typeof prev.usage.output_tokens === "number"
      ? prev.usage.output_tokens : 0;
    if (curInput === null) continue;
    const prevInput = foldedInput(prev.usage) || 0;
    const delta = Math.max(0, curInput - prevInput);
    const survives = totalTurns - i; // this turn's addition re-sent on every later turn
    const toolChars = (prev.tool_calls || []).reduce((s, t) => s + (t.result_chars || 0), 0);
    const toolShare = Math.max(0, delta - prevOutput);
    selfFeed += Math.min(delta, prevOutput);
    selfFeedCumulative += Math.min(delta, prevOutput) * survives;
    if (toolChars > 0 && toolShare > 0) {
      for (const call of prev.tool_calls) {
        const share = toolShare * (call.result_chars / toolChars);
        const entry = byTool.get(call.name) || { added: 0, cumulative: 0 };
        entry.added += share;
        entry.cumulative += share * survives;
        byTool.set(call.name, entry);
      }
    }
  }
  const tools = Array.from(byTool.entries())
    .map(([name, v]) => ({ name, added: Math.round(v.added), cumulative: Math.round(v.cumulative) }))
    .sort((a, b) => b.cumulative - a.cumulative);
  return {
    setup: Math.round(setup),
    setupCumulative: setup * totalTurns,
    selfFeed: Math.round(selfFeed),
    selfFeedCumulative: Math.round(selfFeedCumulative),
    tools,
  };
}

// The "Token breakdown" expando: attribution of input tokens to prompt/setup,
// per-tool context growth, and assistant self-feed — harness runs only
// (rec.usage.per_turn is populated by NightshiftAgentBackend alone).
function tokenBreakdownPanel(rec) {
  const usage = rec.usage;
  if (!usage || !Array.isArray(usage.per_turn)) return null;
  const breakdown = computeTokenBreakdown(usage.per_turn);
  if (!breakdown) return null;

  const rows = [
    { label: "Prompt & setup", added: breakdown.setup, cumulative: breakdown.setupCumulative },
    ...breakdown.tools.map((t) => ({ label: t.name, added: t.added, cumulative: t.cumulative })),
  ];
  if (breakdown.selfFeed > 0) {
    rows.push({ label: "Assistant self-feed", added: breakdown.selfFeed, cumulative: breakdown.selfFeedCumulative });
  }

  const panel = expando("Token breakdown", { open: false });
  const note = document.createElement("p");
  note.className = "token-breakdown-note";
  note.textContent = "Attribution derived from per-turn deltas (no vendor breakdown exists) \u2014 "
    + "\u201cadded\u201d is tokens appended to context; \u201ccumulative\u201d is how much that "
    + "addition cost across every later turn it was re-sent in.";
  panel.body.append(note);

  const pairs = rows
    .sort((a, b) => b.cumulative - a.cumulative)
    .map((row) => [row.label, `${compactTokens(row.added)} added \u00b7 ${compactTokens(row.cumulative)} cumulative`]);
  const grid = metaGrid(pairs);
  grid.classList.add("token-breakdown-grid");
  panel.body.append(grid);
  return panel.panel;
}

// A read-only <pre> that lazy-loads a run's captured log (live tail when the
// task is the playing track). `isActive` guards the async fill against a stale
// pane. Shares the `detail-screen-log` id so SSE tailing finds it.
function logPre(runId, task, { live = false, logId = "detail-screen-log", isActive = () => true } = {}) {
  const log = document.createElement("pre");
  log.className = "log full";
  log.id = logId;
  const key = `${runId}/${task}`;
  const text = state.logCache[key];
  if (text === undefined) {
    log.textContent = live ? "waiting for output\u2026" : "loading\u2026";
    if (runId) {
      fetchLog(runId, task, key, () => { if (isActive()) log.textContent = state.logCache[key] || "(no output)"; });
    }
  } else {
    log.textContent = text || "(no output)";
  }
  return log;
}

// Word-boundary helpers used by wireEditKeydown.
// "Word" here is a contiguous run of non-whitespace characters, matching the
// Mac convention for Option+Arrow cursor movement.
function _wordLeft(val, pos) {
  let i = pos;
  while (i > 0 && /\s/.test(val[i - 1])) i--;
  while (i > 0 && /\S/.test(val[i - 1])) i--;
  return i;
}

function _wordRight(val, pos) {
  let i = pos;
  while (i < val.length && /\s/.test(val[i])) i++;
  while (i < val.length && /\S/.test(val[i])) i++;
  return i;
}

// Attach a keydown listener that intercepts Alt+ArrowLeft/Right (Option+Arrow on
// Mac) in editable text elements. Without this, browsers treat those combos as
// history back/forward, navigating away from the editing pane and losing work.
// We call preventDefault() to block the navigation and manually move the cursor
// to the correct word boundary instead.
function wireEditKeydown(el) {
  el.addEventListener("keydown", (e) => {
    if (!e.altKey || (e.key !== "ArrowLeft" && e.key !== "ArrowRight")) return;
    e.preventDefault();
    const val = el.value;
    const { selectionStart, selectionEnd, selectionDirection } = el;
    const backward = selectionDirection === "backward";

    if (!e.shiftKey) {
      // Collapse any selection then jump to the word boundary.
      const from = e.key === "ArrowLeft" ? selectionStart : selectionEnd;
      const to = e.key === "ArrowLeft" ? _wordLeft(val, from) : _wordRight(val, from);
      el.setSelectionRange(to, to);
    } else {
      // Extend (or shrink) the selection using the focus/anchor model.
      const focusPos = backward ? selectionStart : selectionEnd;
      const anchorPos = backward ? selectionEnd : selectionStart;
      const newFocus = e.key === "ArrowLeft" ? _wordLeft(val, focusPos) : _wordRight(val, focusPos);
      const newStart = Math.min(anchorPos, newFocus);
      const newEnd = Math.max(anchorPos, newFocus);
      const dir = newFocus <= anchorPos ? "backward" : "forward";
      el.setSelectionRange(newStart, newEnd, dir);
    }
  });
}

// Build the editable task-detail content as a fragment of expando panels: BRIEF
// (title + spec prose) and SETTINGS (segmented switches + model) are always
// shown; RUN DETAILS / LOG appear only once the task has run (the now-playing
// task gets a live LOG, with RUN DETAILS held back until final timings exist).
// Edits write to `state.detailDraft`; nothing persists until Save. `opts.rerender`
// re-renders the host after a switch toggles; `opts.isActive` guards async fills.
function taskDetailContent(brief, draft, opts = {}) {
  const { rerender = () => {}, isActive = () => true, logId = "detail-screen-log" } = opts;
  // A create pane has no file yet (brief.task is null): it never locks, has no
  // run history or log, and its Save creates the task instead of patching it.
  const creating = !!opts.creating;
  const scheduleId = opts.scheduleId || null;
  const task = brief.task;
  const locked = !creating && !scheduleId && isRunning(task);
  const frag = document.createDocumentFragment();

  const found = creating || scheduleId ? null : latestRecordFor(task);
  const rec = found ? found.rec : null;
  const run = found ? found.run : null;
  const isNow = locked;
  let status;
  if (creating) status = "pending";
  else if (isNow) status = state.player.state === "paused" ? "paused" : "running";
  else if (brief.completed) status = "completed";
  else if (brief.quarantined) status = "quarantined";
  else if (brief.failed) status = "failed";
  // The blocked overlay is the current, actionable state — surfaced ahead of a
  // stale prior run record so the pane reflects "Blocked" (its reason lives in
  // the BLOCKED section below LOG) rather than the earlier attempt's outcome.
  else if (state.blockedTasks && task in state.blockedTasks) {
    const overlay = state.blockedTasks[task];
    status = (overlay && overlay.state) || "blocked";
  }
  else status = statusFromRun(task, rec);

  // The new-task pane leads with a "new task" line in place of the File/Status
  // grid (there is no file path or run status yet).
  if (scheduleId) {
    frag.append(scheduleHead(brief.timing));
  } else if (creating) {
    frag.append(metaGrid([["File", "new task"], ["Status", "Not yet created"]]));
  } else {
    const enhanced = !!(brief.frontmatter_raw && brief.frontmatter_raw.enhanced);
    frag.append(detailStatusHead(task, status, enhanced));
    // Thumbs verdict on the latest run — the task-level satisfaction signal
    // the enhanced-vs-raw stats aggregate.
    if (rec && run && run.id) {
      const runId = run.id;
      frag.append(ratingControls(runId, rec.rating || null, {
        onSaved: (next) => { applyLocalRating(runId, next); rerender(); },
      }));
    }
  }

  // TITLE — stands on its own (not inside an expando) and is always editable
  // except while the task is the running track (its spec mustn't change under a
  // live worker). Completed tasks have no editable spec, so they show the title
  // only as the pane headline (the read-only history flavour).
  const titleField = document.createElement("label");
  titleField.className = "detail-field detail-title-field";
  const titleLabel = document.createElement("span");
  titleLabel.className = "detail-field-label";
  titleLabel.textContent = "Title";
  const titleInput = document.createElement("input");
  titleInput.type = "text";
  // Guard against a nullish draft title: `input.value = undefined` renders the
  // literal text "undefined", so coerce to an empty string (placeholder shows).
  titleInput.value = draft.title || "";
  titleInput.disabled = locked;
  if (creating) titleInput.placeholder = "short descriptive title";
  titleInput.addEventListener("input", () => { draft.title = titleInput.value; });
  wireEditKeydown(titleInput);
  titleField.append(titleLabel, titleInput);
  frag.append(titleField);

  // BRIEF — the spec prose, with a MARKDOWN | PREVIEW segmented control pinned to
  // the right of the expando bar. MARKDOWN shows the editable textarea; PREVIEW
  // renders the buffered markdown read-only.
  //
  // In the CREATE flavour the pane leads with the ORIGINAL brief instead: the
  // operator types their raw request here and the effective "Brief" is written
  // by the server (verbatim, or the enhance-on-create rewrite) — so the Brief
  // panel is hidden entirely and this editor binds to draft.original_brief.
  const briefText = creating
    ? { get: () => draft.original_brief, set: (v) => { draft.original_brief = v; } }
    : { get: () => draft.body, set: (v) => { draft.body = v; } };
  const briefArea = document.createElement("textarea");
  briefArea.rows = 10;
  briefArea.value = briefText.get();
  briefArea.disabled = locked;
  if (creating) briefArea.placeholder = "what should the worker do? (your words — enhancement rewrites this for the worker)";
  briefArea.addEventListener("input", () => { briefText.set(briefArea.value); });
  wireEditKeydown(briefArea);
  briefArea.className = "detail-brief-edit";

  const preview = document.createElement("div");
  preview.className = "detail-brief markdown-body";

  // The view choice rides on the draft so it survives a settings-driven rerender;
  // it is never persisted (saveDetail/createDetail send an explicit field list).
  const seg = document.createElement("div");
  seg.className = "segmented brief-view-seg";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", "Brief view");
  const setView = (view) => {
    const previewing = view === "preview";
    draft.briefView = view;
    briefArea.hidden = previewing;
    preview.hidden = !previewing;
    if (previewing) preview.innerHTML = renderMarkdown(briefText.get());
    for (const b of seg.children) {
      const on = b.dataset.view === view;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    }
  };
  for (const [label, view] of [["Markdown", "markdown"], ["Preview", "preview"]]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "seg-opt";
    b.textContent = label;
    b.dataset.view = view;
    b.addEventListener("click", () => setView(view));
    seg.append(b);
  }
  const brf = expando(creating ? "Original brief" : "Brief", { open: true, accessory: seg });
  brf.body.append(briefArea, preview);
  setView(draft.briefView === "preview" ? "preview" : "markdown");
  frag.append(brf.panel);

  // ORIGINAL BRIEF — edit flavour only: the preserved pre-enhancement text,
  // collapsed by default (reference material, not the spec the worker runs).
  if (!creating && (draft.original_brief || "").length) {
    const origArea = document.createElement("textarea");
    origArea.rows = 8;
    origArea.value = draft.original_brief;
    origArea.disabled = locked;
    origArea.addEventListener("input", () => { draft.original_brief = origArea.value; });
    wireEditKeydown(origArea);
    origArea.className = "detail-brief-edit";
    const org = expando("Original brief", { open: false });
    org.body.append(origArea);
    frag.append(org.panel);
  }

  // RUN DETAILS / LOG — when the task has a run record (live or historical).
  // RUN DETAILS is shown even before final timings exist so fields like the
  // validate command are visible while a run is in progress.
  if (rec) {
    const rd = expando("Run details", { open: false });
    rd.body.append(metaGrid(runDetailPairs(run, rec)));
    frag.append(rd.panel);
    const tb = tokenBreakdownPanel(rec);
    if (tb) frag.append(tb);
  }

  // DOCUMENTS — operator-owned references (`docs:`) and attachments
  // (`attachments:`), spec §6. The create flavour has no `summary` (nothing on
  // disk yet); the edit flavour pulls one from the server on the first render
  // (see `renderDetailScreen`) and caches it on `state.detailDocumentsSummary`.
  // Positioned directly above NOTES; collapsed by default.
  frag.append(documentsPanel(brief, draft, {
    creating: creating || !!scheduleId,
    locked,
    summary: creating || scheduleId ? null : state.detailDocumentsSummary,
    rerender: async () => {
      // A mutation from within the panel (delete attachment, re-pin) needs a
      // fresh summary from the server before repainting.
      if (!creating && !scheduleId) {
        state.detailDocumentsSummary = await loadDocumentsSummary(task);
      }
      rerender();
    },
  }));

  // NOTES — free-form, multi-line editable text area for operator notes.
  {
    const notesArea = document.createElement("textarea");
    notesArea.rows = 4;
    notesArea.value = draft.notes || "";
    notesArea.disabled = locked;
    notesArea.placeholder = "Add notes…";
    notesArea.addEventListener("input", () => { draft.notes = notesArea.value; });
    wireEditKeydown(notesArea);
    notesArea.className = "detail-brief-edit";
    const nt = expando("Notes", { open: !!(draft.notes) });
    nt.body.append(notesArea);
    frag.append(nt.panel);
  }

  if (isNow || rec) {
    const runId = isNow ? runIdFor(task) : (run && run.id);
    const lg = expando(isNow ? "Live log" : "Log", { open: isNow });
    lg.body.append(logPre(runId, task, { live: isNow, logId, isActive }));
    frag.append(lg.panel);
  }

  // ARTIFACTS — read-only viewer of the workflow's committed documents (spec §9),
  // shown only for a workflow task with a definition selected. Lazily fetched
  // when the expando is opened; each artifact is a rendered-markdown sub-panel.
  if (!creating && !scheduleId && draft.workflow) {
    frag.append(artifactsPanel(task));
  }

  // BLOCKED — an expandable section, directly below LOG, shown only while the
  // task carries a blocked overlay. Expanding it reveals the blocked reason.
  // To clear blocked status, set STATUS to Ready and save.
  if (!creating && status === "blocked") {
    const overlay = (state.blockedTasks && state.blockedTasks[task]) || {};
    frag.append(blockedSection(overlay));
  }

  if (!creating && status === "expired") frag.append(expiredSection(state.expiredTasks[task]));

  // Settings — segmented switches (left) + model dropdown (right). A plain
  // (always-open, unlabelled) panel below the log, not an expando.
  const set = document.createElement("section");
  set.className = "xpanel";
  const setBody = document.createElement("div");
  setBody.className = "xpanel-body";
  setBody.append(settingsControls(brief, draft, rerender, locked, creating));
  set.append(setBody);
  frag.append(set);

  // Save — bottom-right. Persists the buffered edits in one PATCH, then returns
  // to Now. (Back without Save discards the draft — there is no Cancel button.)
  const actions = document.createElement("div");
  actions.className = "detail-actions";
  const err = document.createElement("p");
  err.className = "error detail-save-error";
  err.hidden = true;
  const saveBtn = document.createElement("button");
  saveBtn.className = "btn primary";
  saveBtn.textContent = creating ? "Create" : "Save";
  saveBtn.disabled = locked;
  saveBtn.addEventListener("click", async () => {
    if (!creating) { saveDetail(brief, draft, err, scheduleId); return; }
    // Creating with enhancement runs a server-side model call; hold the
    // button in a busy state so the wait is visible and double-submits are
    // impossible. On failure the draft (and pane) survive for a retry.
    const prevLabel = saveBtn.textContent;
    saveBtn.disabled = true;
    saveBtn.textContent = draft.enhance ? "Enhancing\u2026" : "Creating\u2026";
    const ok = await createDetail(draft, err);
    if (!ok) {
      saveBtn.disabled = false;
      saveBtn.textContent = prevLabel;
    }
  });
  if (!creating) {
    const delBtn = document.createElement("button");
    delBtn.className = "btn danger";
    delBtn.textContent = "Delete";
    delBtn.disabled = locked;
    delBtn.addEventListener("click", async () => {
      if (scheduleId) {
        if (await deleteSchedule(brief.timing)) closeDetailScreen();
        return;
      }
      const where = state.activePlaylist || "the main queue";
      if (!confirm(`Remove "${task}.md" from ${where}? This deletes the file from this queue.`)) return;
      if (locked) { alert("The running task can't be removed — abort it first."); return; }
      const { ok, data } = await sendJSON(
        `/api/tasks/${encodeURIComponent(task)}${queueParam()}`, "DELETE");
      if (!ok) { alert((data && data.error) || "could not remove task"); return; }
      state.selectedTasks.delete(task);
      closeDetailScreen();
      await loadQueue();
    });
    actions.append(delBtn);
  }
  if (isNow) {
    const abortBtn = document.createElement("button");
    abortBtn.className = "btn danger";
    abortBtn.textContent = "Abort";
    abortBtn.title = "Abort this task: the worker stops and discards the work";
    abortBtn.addEventListener("click", () => abortTasks([task]));
    actions.append(abortBtn);
  }
  if (!creating && rec && run && isResolvable(rec)) {
    appendResolveButton(actions, run.id, task, rec);
  }
  actions.append(err, saveBtn);
  frag.append(actions);
  return frag;
}

// Persist the buffered detail-pane edits, then leave the pane back to Now. The
// payload only sends the model as a raw pin ("default" clears it); the backend
// guards against editing a running task's spec.
async function saveDetail(brief, draft, errEl, scheduleId = null) {
  const payload = {
    title: draft.title.trim(),
    body: draft.body,
    notes: draft.notes || "",
    disabled: !!draft.disabled,
    quarantined: !!draft.quarantined,
    failed: !!draft.failed,
    completed: !!draft.completed,
    evergreen: !!draft.evergreen,
    automerge: !!draft.automerge,
    draft: !!draft.draft,
    split: !!draft.split,
    model: draft.model || "default",
    priority: typeof draft.priority === "number" ? draft.priority : 5,
    loop: !!draft.loop,
    loop_max_iterations: draft.loop ? (draft.loop_max_iterations || 0) : 0,
    // Workflow selection (§4): "" clears it. Planner model rides along.
    workflow: draft.workflow || "",
    planner_model: draft.planner_model || "",
  };
  // The per-task repo override is only sent when the user actually changed it
  // (PATCH semantics — unsent fields are left untouched). A new value pins the
  // task to that repo; clearing it sends null so the override is removed and the
  // task inherits its queue's default repo again.
  const repoNow = (draft.repo || "").trim();
  const repoWas = ((brief.frontmatter_raw && brief.frontmatter_raw.repo) || "").trim();
  if (repoNow !== repoWas) payload.repo = repoNow || null;
  // The preserved original brief is only sent when actually edited (PATCH
  // semantics); an emptied value drops the marker section from the file.
  const origNow = draft.original_brief || "";
  const origWas = brief.original_brief || "";
  if (origNow !== origWas) payload.original_brief = origNow;
  // Reference documents (`docs:`) are always sent so a chip removal actually
  // clears the frontmatter list; the server treats `[]` as "drop the key".
  payload.docs = docsToPayload(draft.docs || []);
  // Repeat decides what is saved: a rule makes (or keeps) this a schedule, and
  // Never on a schedule turns it back into a task.
  const conflict = isRepeating(draft) ? repeatConflict(draft) : null;
  if (conflict) {
    if (errEl) { errEl.textContent = `Repeat can't be combined with ${conflict}`; errEl.hidden = false; }
    return;
  }
  if (isRepeating(draft)) Object.assign(payload, repeatPayload(draft));
  else if (scheduleId) payload.schedule = null;
  if (!payload.title) {
    if (errEl) { errEl.textContent = "title is required"; errEl.hidden = false; }
    return;
  }
  const url = scheduleId
    ? scheduleURL(scheduleId)
    : `/api/tasks/${encodeURIComponent(brief.task)}${queueParam()}`;
  const { ok, data } = await sendJSON(url, "PATCH", payload);
  if (!ok) {
    if (errEl) { errEl.textContent = (data && data.error) || "could not save task"; errEl.hidden = false; }
    return;
  }
  // Releasing the block is a separate action from the frontmatter PATCH: the
  // blocked overlay is a manager-owned DB hold, not a task flag. When the
  // operator moved the STATUS control off Blocked (e.g. to Ready), clear the
  // hold so the task is dispatchable again.
  const unblock = draft.blockedInitial && !draft.blocked;
  const unexpire = draft.expiredInitial && !draft.expired;
  if ((unblock || unexpire) && !isRepeating(draft)) {
    const rel = await sendJSON(
      `/api/tasks/${encodeURIComponent(brief.task)}/reset${queueParam()}`, "POST");
    // An expired brief may have been picked up again while the pane was open:
    // then there is nothing left to release.
    if (!rel.ok && (unblock || rel.status !== 404)) {
      if (errEl) {
        errEl.textContent = (rel.data && rel.data.error) || "could not set the task to Ready";
        errEl.hidden = false;
      }
      return;
    }
    await loadBlocked();
  }
  await loadQueue();  // title/enable/evergreen changes alter the queue rows
  closeDetailScreen();
}

// Create a new task from the buffered create-pane edits, then leave back to
// where the pane was opened from. The whole brief (title, prose, toggles, and
// model) is sent in one POST so the detail view is the single add surface.
async function createDetail(draft, errEl) {
  const title = draft.title.trim();
  if (!title) {
    if (errEl) { errEl.textContent = "title is required"; errEl.hidden = false; }
    return false;
  }
  const payload = {
    title,
    // The create pane's editor is the ORIGINAL brief; the server writes the
    // effective body (verbatim, or the enhance-on-create rewrite when asked).
    text: draft.original_brief,
    enhance: !!draft.enhance,
    notes: draft.notes || "",
    disabled: !!draft.disabled,
    quarantined: !!draft.quarantined,
    failed: !!draft.failed,
    completed: !!draft.completed,
    evergreen: !!draft.evergreen,
    automerge: !!draft.automerge,
    draft: !!draft.draft,
    split: !!draft.split,
    model: draft.model || "default",
    priority: typeof draft.priority === "number" ? draft.priority : 5,
    loop: !!draft.loop,
    loop_max_iterations: draft.loop ? (draft.loop_max_iterations || 0) : 0,
  };
  // Workflow selection (§4): sent only when chosen (create contract omits
  // absent optional fields, matching repo below).
  if (draft.workflow) {
    payload.workflow = draft.workflow;
    if (draft.planner_model) payload.planner_model = draft.planner_model;
  }
  // Per-task repo override: included only when set (empty ⇒ inherit the queue
  // default). Omitted entirely otherwise, matching the create contract.
  if (draft.repo && draft.repo.trim()) payload.repo = draft.repo.trim();
  // Reference documents (`docs:`) travel on create so the first dispatch's pin
  // resolution has something to walk (spec §6).
  if (draft.docs && draft.docs.length) payload.docs = docsToPayload(draft.docs);
  if (isRepeating(draft)) {
    const conflict = repeatConflict(draft);
    if (conflict) {
      if (errEl) { errEl.textContent = `Repeat can't be combined with ${conflict}`; errEl.hidden = false; }
      return false;
    }
    Object.assign(payload, repeatPayload(draft));
  }
  const { ok, data } = await sendJSON(`/api/tasks${queueParam()}`, "POST", payload);
  if (!ok) {
    if (errEl) { errEl.textContent = (data && data.error) || "could not create task"; errEl.hidden = false; }
    return false;
  }
  // Flush buffered attachment uploads to the freshly-created task; each is a
  // raw-bytes POST with the filename as a query param (matches api_documents).
  const newTask = (data && data.task) || null;
  const pending = draft.pendingAttachments || [];
  if (newTask && pending.length) {
    for (const p of pending) {
      const url = `/api/tasks/${encodeURIComponent(newTask)}/attachments`
        + `?name=${encodeURIComponent(p.name)}`
        + (state.activePlaylist ? `&queue=${encodeURIComponent(state.activePlaylist)}` : "");
      try {
        await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: p.data,
        });
      } catch { /* the operator can retry from the detail pane */ }
    }
  }
  await loadQueue();
  closeDetailScreen();
  return true;
}

// ----- full-area detail pane (view "detail") -----------------------------
// One pane serves two flavours: an *editable* brief (opened from a queue/Now
// task) and a *read-only history* record (opened from a History row). Both take
// over the content region with a `<` back control that returns to the view they
// were opened from. An editable pane seeds a fresh draft on open; navigating
// back without saving discards it.
function openDetailScreen(task) {
  if (!task) return;
  state.detailScreenTask = task;
  state.detailSchedule = null;
  state.detailFinding = null;
  state.detailHistory = null;
  state.detailCreate = false;
  state.detailDraft = null;  // seeded once the brief loads in renderDetailScreen
  state.detailReturn = state.view === "queue" ? "queue" : "now";
  setTaskHash(task);
  setView("detail");
}

// Open the detail pane in its create flavour: the same editable surface (title,
// brief, settings, model) but with no file behind it yet. Save creates the
// task. Reachable from the top-bar "+" and the Queue's "New task…" menu item.
function openCreateTask() {
  state.detailScreenTask = null;
  state.detailHistory = null;
  state.detailCreate = true;
  state.detailDraft = null;  // seeded once the defaults load in renderDetailScreen
  state.detailReturn = state.view === "queue" ? "queue" : "now";
  clearTaskHash();
  setView("detail");
}

// Shortcut from the playlists view: activate the given playlist (if not already
// active) then open the create-task pane, returning to playlists on back/save.
async function openCreateTaskForPlaylist(name) {
  if (state.activePlaylist !== name) {
    await activatePlaylist(name, "playlists");
  }
  state.detailScreenTask = null;
  state.detailHistory = null;
  state.detailCreate = true;
  state.detailDraft = null;
  state.detailReturn = "playlists";
  clearTaskHash();
  setView("detail");
}

// Open the read-only history flavour for a completed run's task record.
function openHistoryDetail(run, rec) {
  if (!run || !rec) return;
  state.detailHistory = { run, rec };
  state.detailScreenTask = null;
  state.detailDraft = null;
  state.detailReturn = state.view === "now" ? "now" : "history";
  clearTaskHash();
  setView("detail");
}

// Tear down the open pane's state without navigating (so callers that want a
// specific destination — e.g. Resolve/Run-now jumping to Now — can set it).
function clearDetailState() {
  state.detailScreenTask = null;
  state.detailSchedule = null;
  state.detailFinding = null;
  state.detailHistory = null;
  state.detailCreate = false;
  state.createBrief = null;
  state.detailDraft = null;
  state.detailDocumentsSummary = null;
  clearTaskHash();
}

function closeDetailScreen() {
  const back = state.detailReturn || "now";
  clearDetailState();
  setView(back);
}

function renderDetailScreen() {
  if (state.detailHistory) { renderHistoryDetail(); return; }
  if (state.detailCreate) { renderCreateScreen(); return; }
  if (state.detailSchedule) { renderScheduleDetail(); return; }
  if (state.detailFinding) { renderFindingDetail(); return; }
  const task = state.detailScreenTask;
  const body = $("detail-screen-body");
  if (!task || !body) return;
  getJSON(`/api/tasks/${encodeURIComponent(task)}${queueParam()}`)
    .then((brief) => {
      if (state.detailScreenTask !== task) return;
      $("detail-screen-title").textContent = (brief && brief.title) || task;
      body.innerHTML = "";
      if (!brief || brief.error) {
        const p = document.createElement("p");
        p.className = "empty";
        p.textContent = "This task is no longer in the queue (it may have finished).";
        body.append(p);
        return;
      }
      // Seed the edit buffer once, the first time the brief loads for this task,
      // so a live re-render (status flip, new log line) never clobbers in-flight
      // typing.
      if (!state.detailDraft) state.detailDraft = draftFromBrief(brief);
      // Fire-and-forget the Documents summary (path pins, attachments, drift)
      // for the panel; a follow-up render paints it in when the promise lands.
      if (state.detailDocumentsSummary === null
          || state.detailDocumentsSummary.task !== task) {
        loadDocumentsSummary(task).then((summary) => {
          if (state.detailScreenTask !== task) return;
          state.detailDocumentsSummary = summary;
          renderDetailScreenLocal(brief);
        });
      }
      body.append(taskDetailContent(brief, state.detailDraft, {
        rerender: () => renderDetailScreenLocal(brief),
        isActive: () => state.detailScreenTask === task && state.view === "detail",
        logId: "detail-screen-log",
      }));
    })
    .catch(() => { /* keep the current render on a transient error */ });
}

// Render the create flavour: fetch the active queue's brief-shaped defaults
// (effective model/flags + model options) once, seed an empty draft, then build
// the same editable content with Save wired to create.
function renderCreateScreen() {
  const body = $("detail-screen-body");
  if (!body) return;
  $("detail-screen-title").textContent = "New task";
  // The defaults don't change while the pane is open, so a draft already in hand
  // means we only need to re-render (e.g. after a switch toggle).
  if (state.detailDraft && state.createBrief) {
    renderCreateContent(state.createBrief);
    return;
  }
  getJSON("/api/task-defaults")
    .then((brief) => {
      if (!state.detailCreate) return;
      state.createBrief = brief || {};
      if (!state.detailDraft) state.detailDraft = draftFromBrief(state.createBrief);
      renderCreateContent(state.createBrief);
    })
    .catch(() => { /* keep the current render on a transient error */ });
}

function renderCreateContent(brief) {
  const body = $("detail-screen-body");
  if (!body || !state.detailCreate || !state.detailDraft) return;
  body.innerHTML = "";
  body.append(taskDetailContent(brief, state.detailDraft, {
    creating: true,
    rerender: () => renderCreateContent(brief),
    isActive: () => state.detailCreate && state.view === "detail",
  }));
}

// Re-render the pane from the brief already in hand + the live draft, without a
// round-trip — used when a switch toggles so its pressed state updates in place.
function renderDetailScreenLocal(brief) {
  const body = $("detail-screen-body");
  if (!body || state.detailScreenTask !== brief.task || !state.detailDraft) return;
  body.innerHTML = "";
  body.append(taskDetailContent(brief, state.detailDraft, {
    rerender: () => renderDetailScreenLocal(brief),
    isActive: () => state.detailScreenTask === brief.task && state.view === "detail",
    logId: "detail-screen-log",
  }));
}

// Render the read-only history flavour: the run outcome up top, then BRIEF
// (original prose), RUN DETAILS, FRONTMATTER (segmented displays + model, none
// editable), and LOG as expando panels, with the run actions at the bottom.
function renderHistoryDetail() {
  const { run, rec } = state.detailHistory || {};
  const body = $("detail-screen-body");
  if (!rec || !body) return;
  $("detail-screen-title").textContent = rec.title || rec.task;
  body.innerHTML = "";

  body.append(detailStatusHead(rec.task, rec.status, !!rec.enhanced));

  // Thumbs verdict on this run (the enhanced-vs-raw satisfaction signal).
  if (run && run.id) {
    body.append(ratingControls(run.id, rec.rating || null, {
      onSaved: (next) => {
        applyLocalRating(run.id, next);
        rec.rating = next;
        renderHistoryDetail();
      },
    }));
  }

  // Run outcome — the worker's result line + any classified failure reason.
  if (rec.result_line) {
    const res = document.createElement("div");
    res.className = "detail-result";
    res.textContent = rec.result_line;
    const badge = rec.status === "error" ? failureBadge(rec.failure_kind) : null;
    if (badge) res.append(badge);
    body.append(res);
  }
  if (rec.status === "expired") {
    // The waiting line belongs to the brief's latest run only.
    const info = state.expiredTasks[rec.task];
    const lines = info && info.run_id === run.id
      ? expiredLines(info)
      : [`This run expired: ${rec.failure_reason || "the worker stopped responding"}.`];
    const res = document.createElement("div");
    res.className = "detail-result";
    res.textContent = lines.join(" ");
    body.append(res);
  }
  if (rec.error && (rec.status === "error" || rec.status === "aborted")) {
    const err = document.createElement("pre");
    err.className = "detail-error";
    err.textContent = rec.error;
    body.append(err);
  }

  if (REVIEWERS[rec.schedule]) body.append(janitorRunPanel(run, rec));

  // BRIEF — the original prose captured at task start (read-only). Older runs
  // predate brief capture, so fall back to an explicit note.
  const brf = expando("Brief", { open: true });
  const brief = document.createElement("div");
  brief.className = "detail-brief";
  if (rec.body) {
    brief.textContent = rec.body;
  } else {
    brief.classList.add("muted");
    brief.textContent = "(brief not retained for this run)";
  }
  brf.body.append(brief);
  body.append(brf.panel);

  // RUN DETAILS — only meaningful for tasks that have run, so it's history-only.
  const rd = expando("Run details", { open: true });
  rd.body.append(metaGrid(runDetailPairs(run, rec)));
  body.append(rd.panel);
  const tb = tokenBreakdownPanel(rec);
  if (tb) body.append(tb);

  // NOTES — editable free-form text area for operator notes on this run.
  // Positioned as the last section before LOG.
  {
    let savedNotes = rec.notes || "";

    const notesSave = document.createElement("button");
    notesSave.className = "btn";
    notesSave.textContent = "Save notes";

    const notesErr = document.createElement("p");
    notesErr.className = "error detail-save-error";
    notesErr.hidden = true;

    const notesArea = document.createElement("textarea");
    notesArea.rows = 4;
    notesArea.value = savedNotes;
    notesArea.placeholder = "Add notes…";
    notesArea.className = "detail-brief-edit";
    wireEditKeydown(notesArea);

    notesArea.addEventListener("input", () => {
      notesSave.classList.toggle("primary", notesArea.value !== savedNotes);
    });

    notesSave.addEventListener("click", async () => {
      notesSave.disabled = true;
      const { ok, data } = await sendJSON(
        `/api/runs/${encodeURIComponent(run.id)}/notes`, "PATCH",
        { notes: notesArea.value || null });
      notesSave.disabled = false;
      if (!ok) {
        notesErr.textContent = (data && data.error) || "could not save notes";
        notesErr.hidden = false;
        return;
      }
      notesErr.hidden = true;
      savedNotes = notesArea.value;
      rec.notes = notesArea.value || null;
      notesSave.classList.remove("primary");
    });

    const nt = expando("Notes", { open: !!(rec.notes), accessory: notesSave });
    nt.body.append(notesArea, notesErr);
    body.append(nt.panel);
  }

  // LOG — the run's captured output (history-only).
  const lg = expando("Log", { open: false });
  lg.body.append(logPre(run.id, rec.task, {
    live: false,
    isActive: () => state.detailHistory && state.detailHistory.rec.task === rec.task,
  }));
  body.append(lg.panel);

  // Frontmatter — recorded flags as read-only segmented displays + locked model
  // dropdown. A plain panel below the log, mirroring the queue's settings.
  body.append(historyFrontmatter(rec));

  body.append(historyActions(run, rec));
}

// The history frontmatter panel: draft / automerge / split as a read-only
// segmented display (mirroring the editable switches) and the model as a locked
// dropdown — the recorded spec, shown but not changeable. A plain (unlabelled,
// non-expando) panel, matching the queue's settings panel.
function historyFrontmatter(rec) {
  const panel = document.createElement("section");
  panel.className = "xpanel";
  const body = document.createElement("div");
  body.className = "xpanel-body";
  panel.append(body);
  const fm = rec.frontmatter || {};

  const row = document.createElement("div");
  row.className = "settings-row";

  const seg = document.createElement("div");
  seg.className = "segmented display";
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", "Task flags");
  for (const [label, key] of [["Draft", "draft"], ["Auto-merge", "automerge"], ["Split", "split"]]) {
    const opt = document.createElement("span");
    opt.className = "seg-opt";
    opt.classList.toggle("on", !!fm[key]);
    opt.textContent = label;
    seg.append(opt);
  }

  const wrap = document.createElement("label");
  wrap.className = "model-select";
  const span = document.createElement("span");
  span.className = "model-label";
  span.textContent = "Model";
  const select = document.createElement("select");
  select.className = "ctl-select";
  select.disabled = true;
  const opt = document.createElement("option");
  opt.textContent = fm.model || "default";
  select.append(opt);
  wrap.append(span, select);

  row.append(seg, wrap);
  body.append(row);
  return panel;
}

// The history run actions: Resolve / Revalidate & land (when preserved work can
// finish without a full re-run), Run now (when it's back in the active queue),
// and Delete run.
function historyActions(run, rec) {
  const actions = document.createElement("div");
  actions.className = "detail-actions";
  if (isResolvable(rec)) {
    appendResolveButton(actions, run.id, rec.task, rec);
  }
  const queueItem = state.queue.find((i) => i.task === rec.task);
  if (queueItem) {
    const btn = document.createElement("button");
    btn.className = "btn primary";
    if (queueItem.failed) {
      btn.textContent = "Retry";
      btn.addEventListener("click", () => {
        transport("retry", { task: rec.task });
        clearDetailState();
        setView("now");
      });
    } else {
      btn.textContent = "Run now";
      btn.addEventListener("click", () => {
        transport("play", { mode: "oneshot", task: rec.task });
        clearDetailState();
        setView("now");
      });
    }
    actions.append(btn);
  }
  const del = document.createElement("button");
  del.className = "btn danger";
  del.textContent = "Delete run";
  del.addEventListener("click", async () => {
    if (!confirm(
      "Remove this run record? This deletes its logs from disk, and the task's "
      + "preserved branch/worktree when no other run still needs it."
    )) return;
    if (await deleteRun(run.id)) closeDetailScreen();
  });
  actions.append(del);
  return actions;
}

// ----- deep-link (URL hash) ----------------------------------------------
// The detail pane round-trips through `#task=<id>` so it can be linked and
// restored. We touch only the task key, leaving any other hash content intact.
function setTaskHash(task) {
  const next = `#task=${encodeURIComponent(task)}`;
  if (location.hash !== next) history.replaceState(null, "", next);
}
function clearTaskHash() {
  if (location.hash.startsWith("#task=")) history.replaceState(null, "", location.pathname + location.search);
}
function taskFromHash() {
  const m = location.hash.match(/^#task=([^&]+)/);
  return m ? decodeURIComponent(m[1]) : null;
}
function applyHash() {
  const task = taskFromHash();
  if (task) {
    if (state.detailScreenTask !== task) openTaskDetail(task);
  } else if (state.detailScreenTask && state.view === "detail") {
    closeDetailScreen();
  }
}

function metaGrid(pairs) {
  const grid = document.createElement("div");
  grid.className = "detail-meta";
  for (const [k, v] of pairs) {
    const key = document.createElement("div");
    key.className = "meta-k";
    key.textContent = k;
    const val = document.createElement("div");
    val.className = "meta-v";
    val.textContent = v;
    grid.append(key, val);
  }
  return grid;
}

async function fetchLog(runId, task, key, after) {
  const data = await getJSON(`/api/runs/${encodeURIComponent(runId)}/${encodeURIComponent(task)}/log`);
  state.logCache[key] = data.text || "";
  if (after) after();
}

// --------------------------------------------------------------------------
// SSE + auto refresh
// --------------------------------------------------------------------------
let refreshTimer = null;
function scheduleRefresh() {
  if (refreshTimer) return;
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    refreshPlayer();
    loadRuns();
    loadQueue();
    loadPlaylists();
  }, 250);
}

// SSE is handled by manager-events.js (one EventSource per page); it drives
// the debounced scheduleRefresh() above and the live task_log tail via
// applyTaskLog below.

// Append a live log line from a manager task_log frame and repaint the Now /
// detail-screen tails without waiting for the polled fetchLog. Frames are
// tagged with their queue; only the *focused* queue's frames drive the
// single-context Now log/cursor.
function applyTaskLog(frame) {
  if ((frame.queue || "main") !== focusedQueueKey()) return;
  if (frame.run_id) state.currentRunId = frame.run_id;
  const task = frame.task;
  const line = frame.payload && frame.payload.line;
  if (!task || !line) return;
  const key = `${frame.run_id || state.currentRunId}/${task}`;
  state.logCache[key] = (state.logCache[key] || "") + line;
  // Snappy live tail on the Now screen without waiting for the debounce.
  if (state.view === "now" && task === state.player.now_playing) {
    const log = $("now-log");
    if (log) log.textContent = logTail(state.logCache[key], 12);
  }
  // Keep the editable detail pane's read-only live log current too.
  if (state.detailScreenTask && task === state.detailScreenTask && isRunning(task)) {
    const slog = $("detail-screen-log");
    if (slog) slog.textContent = state.logCache[key];
  }
}

// --------------------------------------------------------------------------
// Add task (reuses the full-area detail pane in its create flavour)
// --------------------------------------------------------------------------
// Adding a task opens the same editable detail surface used to edit one (title,
// brief, settings, model) with no file behind it yet; Save creates the task.
// `<` (or Escape) navigates back, discarding the draft (back *is* cancel).
function openAdd() {
  openCreateTask();
}

// ----- Add dropdown (New task / Add from playlist) -----------------------
function toggleAddMenu(force) {
  const menu = $("add-menu");
  const btn = $("btn-add-menu");
  if (!menu || !btn) return;
  const show = force !== undefined ? force : menu.hidden;
  menu.hidden = !show;
  btn.setAttribute("aria-expanded", show ? "true" : "false");
}
function closeAddMenu() { toggleAddMenu(false); }

// ----- Gear dropdown (Settings / Workers / Repos) ------------------------
// The gear no longer opens Settings directly: it fronts a small menu that also
// reaches the Workers and Repos screens (formerly bottom-bar tabs).
function toggleSettingsMenu(force) {
  const menu = $("settings-menu");
  const btn = $("btn-settings");
  if (!menu || !btn) return;
  const show = force !== undefined ? force : menu.hidden;
  menu.hidden = !show;
  btn.setAttribute("aria-expanded", show ? "true" : "false");
}
function closeSettingsMenu() { toggleSettingsMenu(false); }

// ----- Add from another playlist -----------------------------------------
async function openAddFrom() {
  await loadPlaylists();
  // The main `.tasks/` queue shows up as the special "library" playlist; we
  // only offer it as a source when it isn't already the active queue. Prefetch
  // its tasks so the row can show a count and expand without a round-trip.
  state.libraryTasks = null;
  if (state.activePlaylist !== null) {
    try { state.libraryTasks = await getJSON("/api/main/tasks"); }
    catch { state.libraryTasks = []; }
  }
  $("addfrom-status").hidden = true;
  renderAddFrom();
  $("addfrom-modal").hidden = false;
}

function renderAddFrom() {
  const ul = $("addfrom-list");
  if (!ul) return;
  ul.innerHTML = "";

  // Source queues offered to the picker: the special "library" (main queue,
  // only when it isn't the active queue) followed by every other playlist.
  const sources = [];
  if (state.activePlaylist !== null) {
    sources.push({ name: "library", library: true, task_count: (state.libraryTasks || []).length });
  }
  for (const pl of state.playlists) {
    if (pl.name !== state.activePlaylist) sources.push(pl);
  }

  $("addfrom-empty").hidden = sources.length > 0;
  if (sources.length) ul.append(addFromGroup(sources));
}

// Top-level "Playlists" group — collapsed until clicked, then lists every
// source queue (the library + playlists).
function addFromGroup(sources) {
  const li = document.createElement("li");
  li.className = "addfrom-item addfrom-group";

  const head = document.createElement("div");
  head.className = "addfrom-head addfrom-group-head";
  const chev = document.createElement("button");
  chev.className = "addfrom-chev";
  chev.innerHTML = "&#8250;";
  chev.title = "Show playlists";
  const name = document.createElement("span");
  name.className = "addfrom-name";
  name.textContent = "Playlists";
  const count = document.createElement("span");
  count.className = "addfrom-count";
  count.textContent = `${sources.length}`;
  head.append(chev, name, count);

  const sub = document.createElement("ul");
  sub.className = "addfrom-sub";
  sub.hidden = true;
  for (const s of sources) sub.append(addFromSourceRow(s));

  head.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = !sub.hidden;
    sub.hidden = open;
    chev.classList.toggle("open", !open);
  });

  li.append(head, sub);
  return li;
}

// A single source queue (a playlist, or the special "library" = main queue).
// Clicking the row expands its tasks; the + copies the whole queue across.
function addFromSourceRow(s) {
  const source = s.library ? null : s.name;
  const li = document.createElement("li");
  li.className = "addfrom-item";

  const head = document.createElement("div");
  head.className = "addfrom-head";

  const add = document.createElement("button");
  add.className = "addfrom-add";
  add.innerHTML = "&#43;";
  add.title = `Add all ${s.task_count} task(s) from “${s.name}”`;
  add.addEventListener("click", (e) => { e.stopPropagation(); importFrom(source, null); });

  const name = document.createElement("span");
  name.className = "addfrom-name";
  name.textContent = s.name;
  if (s.library) {
    name.classList.add("addfrom-library");
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "main queue";
    name.append(tag);
  }

  const count = document.createElement("span");
  count.className = "addfrom-count";
  count.textContent = `${s.task_count}`;

  const chev = document.createElement("button");
  chev.className = "addfrom-chev";
  chev.innerHTML = "&#8250;";
  chev.title = "Show tasks";

  const sub = document.createElement("ul");
  sub.className = "addfrom-sub";
  sub.hidden = true;

  const expand = async (e) => {
    e.stopPropagation();
    if (!sub.hidden) { sub.hidden = true; chev.classList.remove("open"); return; }
    if (!sub.dataset.loaded) {
      let tasks = [];
      if (s.library) {
        tasks = state.libraryTasks || [];
      } else {
        try { tasks = await getJSON(`/api/playlists/${encodeURIComponent(s.name)}/tasks`); }
        catch { tasks = []; }
      }
      sub.innerHTML = "";
      if (!tasks.length) {
        const empty = document.createElement("li");
        empty.className = "empty";
        empty.textContent = "No tasks.";
        sub.append(empty);
      } else {
        for (const t of tasks) sub.append(addFromTaskRow(source, t));
      }
      sub.dataset.loaded = "1";
    }
    sub.hidden = false;
    chev.classList.add("open");
  };
  head.addEventListener("click", expand);
  chev.addEventListener("click", expand);

  head.append(add, name, count, chev);
  li.append(head, sub);
  return li;
}

function addFromTaskRow(plName, t) {
  const li = document.createElement("li");
  li.className = "addfrom-task";
  const plus = document.createElement("button");
  plus.className = "addfrom-add";
  plus.innerHTML = "&#43;";
  plus.title = "Add this task";
  const title = document.createElement("span");
  title.className = "addfrom-task-title";
  title.textContent = t.title || t.task;
  const add = (e) => { e.stopPropagation(); importFrom(plName, [t.task]); };
  plus.addEventListener("click", add);
  li.addEventListener("click", add);
  li.append(plus, title);
  return li;
}

async function importFrom(source, tasks) {
  const { ok, data } = await sendJSON("/api/queue/import", "POST", { source, tasks });
  if (!ok) { alert((data && data.error) || "could not add tasks"); return; }
  await loadPlaylists();   // (counts unchanged, but keep the picker fresh)
  await loadQueue();
  const n = (data && data.imported && data.imported.length) || 0;
  const status = $("addfrom-status");
  if (status) {
    status.textContent = `Added ${n} task${n === 1 ? "" : "s"} to ${state.activePlaylist || "the main queue"}.`;
    status.hidden = false;
  }
}

// ----- Import from repository (task publishing inboxes) -------------------
// Drains briefs external tooling published into the bound repo's inbox roots
// (`.tasks/` and `docs/tasks/`) into this queue, removing them from the repo's
// main so they never run twice (docs/spec/2026-07-04-repo-task-import.md).
const REPO_INBOXES = ".tasks/ or docs/tasks/";
async function openRepoImport() {
  $("repoimport-status").hidden = true;
  $("repoimport-desc").textContent = "Scanning the repository\u2026";
  $("repoimport-empty").hidden = true;
  $("repoimport-list").innerHTML = "";
  $("repoimport-all").hidden = true;
  $("repoimport-go").hidden = true;
  $("repoimport-modal").hidden = false;
  await refreshRepoImport();
}

// (Re)scan the inbox and render the picker. Called on open and again after an
// import, since a partial import leaves the unselected briefs published — the
// modal stays usable for a second pass.
async function refreshRepoImport() {
  let data;
  try { data = await getJSON(`/api/queue/repo-tasks${queueParam()}`); }
  catch { data = null; }
  renderRepoImport(data);
}

function renderRepoImport(data) {
  const empty = $("repoimport-empty");
  const desc = $("repoimport-desc");
  const go = $("repoimport-go");
  const ul = $("repoimport-list");
  ul.innerHTML = "";
  desc.textContent = "";
  empty.hidden = true;
  go.hidden = true;
  $("repoimport-all").hidden = true;
  if (!data || data.error) {
    empty.textContent = (data && data.error) || "could not scan the repository";
    empty.hidden = false;
    return;
  }
  if (!data.available) {
    empty.textContent = data.repo
      ? `Repository “${data.repo}” is not available in the workspace.`
      : "This queue has no repository set; bind one on its info page first.";
    empty.hidden = false;
    return;
  }
  if (!data.count) {
    empty.textContent = `No importable tasks in ${data.repo} (${REPO_INBOXES}).`;
    empty.hidden = false;
    return;
  }
  desc.textContent =
    `${data.count} task${data.count === 1 ? "" : "s"} published in ` +
    `${data.repo} (${REPO_INBOXES}). Ticked tasks move into this queue and are ` +
    "removed from the repository; unticked ones stay published there. A brief " +
    "named after a task already here updates it, unless that task has begun.";
  for (const t of data.tasks) ul.append(repoImportRow(t));
  $("repoimport-all").hidden = false;
  go.hidden = false;
  syncRepoImportSelection();   // seeds the button count + the select-all box
}

function repoImportRow(t) {
  const li = document.createElement("li");
  li.className = "addfrom-task";
  const check = document.createElement("input");
  check.type = "checkbox";
  check.className = "repoimport-check";
  // Ticked by default: draining the whole inbox is the common case, so the
  // operator de-selects the exceptions rather than picking one by one. A
  // publisher-quarantined brief is the standing exception — importing it
  // overrides the publisher's hold, so that is an opt-in tick, not a default.
  check.checked = !t.quarantined && !t.error;
  // `source` (the repo-relative path), not the task stem, is a brief's identity
  // in the inbox: the same stem can be published both flat and under the
  // queue's subdir, and those are two distinct briefs.
  check.dataset.source = t.source;
  const title = document.createElement("span");
  title.className = "addfrom-task-title";
  title.textContent = t.title || t.task;
  title.title = t.source;
  li.append(check, title);
  if (t.schedule != null) {
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "schedule";
    tag.title = `Becomes a schedule: ${t.schedule}`;
    li.append(tag);
  }
  if (t.error) {
    const tag = document.createElement("span");
    tag.className = "repoimport-error";
    tag.textContent = `can't import: ${t.error}`;
    tag.title = "Importing leaves this brief in the repository, with this reason written in it.";
    li.append(tag);
  } else if (t.duplicate) {
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "in queue";
    tag.title = "Identical brief already in this queue — the repo copy will just be removed.";
    li.append(tag);
  } else if (t.started) {
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "already running";
    tag.title =
      "A task of this name has already begun, so its brief can't be rewritten. " +
      "Importing leaves this one in the repository, disabled.";
    li.append(tag);
  } else if (t.replaces) {
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "updates";
    tag.title =
      t.schedule != null
        ? "Replaces the schedule or unstarted task of this name."
        : "A task of this name is queued and hasn't started — importing replaces " +
          "its brief, keeping its place in the queue.";
    li.append(tag);
  } else if (t.quarantined) {
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "quarantined";
    tag.title = "The publisher quarantined this brief — auto-import skips it; tick to import it anyway.";
    li.append(tag);
  } else if (t.disabled) {
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "disabled";
    li.append(tag);
  }
  // The whole row is the toggle, not just the box. A click *on* the box already
  // flipped it — don't undo that.
  li.addEventListener("click", (e) => {
    if (e.target !== check) check.checked = !check.checked;
    syncRepoImportSelection();
  });
  return li;
}

function repoImportChecks() {
  return Array.from($("repoimport-list").querySelectorAll(".repoimport-check"));
}

// Keep the Import button's count and the select-all box in step with the row
// ticks — with nothing ticked there is nothing to do, so the button goes inert.
function syncRepoImportSelection() {
  const boxes = repoImportChecks();
  const n = boxes.filter((b) => b.checked).length;
  const all = $("repoimport-all-check");
  all.checked = boxes.length > 0 && n === boxes.length;
  all.indeterminate = n > 0 && n < boxes.length;
  const go = $("repoimport-go");
  go.textContent = `Import ${n} task${n === 1 ? "" : "s"}`;
  go.disabled = n === 0;
}

function toggleAllRepoImport() {
  const on = $("repoimport-all-check").checked;
  for (const b of repoImportChecks()) b.checked = on;
  syncRepoImportSelection();
}

async function runRepoImport() {
  const go = $("repoimport-go");
  if (go.disabled) return;
  const label = go.textContent;
  const status = $("repoimport-status");
  const sources = repoImportChecks().filter((b) => b.checked).map((b) => b.dataset.source);
  if (!sources.length) return;
  // Immediate feedback: the removal side syncs and pushes the repo's main,
  // which can take a few seconds — without this the click looks inert.
  go.disabled = true;
  go.textContent = "Importing\u2026";
  status.textContent =
    `Importing\u2026 moving ${sources.length} task${sources.length === 1 ? "" : "s"} ` +
    "into the queue and removing them from the repository.";
  status.hidden = false;
  let result;
  try {
    result = await sendJSON(
      `/api/queue/repo-tasks/import${queueParam()}`, "POST", { sources });
  } catch {
    result = { ok: false, data: null };
  }
  const { ok, data } = result;
  if (!ok) {
    go.disabled = false;
    go.textContent = label;
    status.textContent = (data && data.error) || "Could not import tasks.";
    return;
  }
  await loadQueue();
  const imported = data.imported || [];
  const n = imported.length;
  const u = imported.filter((t) => t.replaced).length;
  const d = (data.deduped || []).length;
  const r = (data.refused || []).length;
  const m = (data.missing || []).length;
  let msg = `Imported ${n} task${n === 1 ? "" : "s"}` +
    (u ? ` (${u} updated in place)` : "") +
    (d ? ` (${d} already in queue)` : "") +
    (data.removed ? " and removed them from the repository." : ".");
  // A refusal is not a failure, but it is not an import either: the task was
  // already running, so the brief stays in the repo held instead.
  if (r) {
    msg += ` ${r} task${r === 1 ? " was" : "s were"} already running — ` +
      `${r === 1 ? "that brief was" : "those briefs were"} left in the ` +
      "repository, disabled.";
  }
  const bad = (data.invalid || []).length;
  if (bad) {
    msg += ` ${bad} could not be imported — the reason is written in ` +
      `${bad === 1 ? "that brief" : "those briefs"} in the repository.`;
  }
  // Honest reporting: a selection made against a stale preview imports what is
  // still published and says so rather than claiming the rest moved.
  if (m) msg += ` ${m} selected task${m === 1 ? " was" : "s were"} no longer published.`;
  if (data.warning) msg += ` Warning: ${data.warning}`;
  status.textContent = msg;
  // Re-scan: whatever the operator left unticked is still in the inbox, so the
  // modal stays usable for a second pass (and empties out once drained).
  await refreshRepoImport();
}

// ----- Add to another playlist -------------------------------------------
// Copy the row-menu's target task(s) from the current queue into a chosen
// destination queue, reusing the server's `/api/queue/import` endpoint with the
// current queue as the `source` and the picked queue as the destination.
async function openAddTo(targets) {
  state.addToTargets = (targets || []).slice();
  await loadPlaylists();
  const n = state.addToTargets.length;
  const desc = $("addto-desc");
  if (desc) {
    desc.textContent =
      `Pick a destination queue to copy the selected ${n} task${n === 1 ? "" : "s"} into. ` +
      "“library” is the main queue.";
  }
  $("addto-status").hidden = true;
  renderAddTo();
  $("addto-modal").hidden = false;
}

function renderAddTo() {
  const ul = $("addto-list");
  if (!ul) return;
  ul.innerHTML = "";

  // Destinations: every other playlist, plus the special "library" (main queue)
  // when a playlist is currently active — the active queue itself is excluded
  // since it's the source.
  const dests = [];
  if (state.activePlaylist !== null) {
    dests.push({ name: "library", library: true });
  }
  for (const pl of state.playlists) {
    if (pl.name !== state.activePlaylist) dests.push(pl);
  }

  $("addto-empty").hidden = dests.length > 0;
  for (const d of dests) ul.append(addToDestRow(d));
}

// A single destination queue. Clicking the row (or its +) copies the selected
// task(s) into that queue.
function addToDestRow(d) {
  const dest = d.library ? null : d.name;
  const li = document.createElement("li");
  li.className = "addfrom-item";

  const head = document.createElement("div");
  head.className = "addfrom-head";

  const add = document.createElement("button");
  add.className = "addfrom-add";
  add.innerHTML = "&#43;";
  add.title = `Add to “${d.name}”`;

  const name = document.createElement("span");
  name.className = "addfrom-name";
  name.textContent = d.name;
  if (d.library) {
    name.classList.add("addfrom-library");
    const tag = document.createElement("span");
    tag.className = "addfrom-tag";
    tag.textContent = "main queue";
    name.append(tag);
  }

  const count = document.createElement("span");
  count.className = "addfrom-count";
  if (typeof d.task_count === "number") count.textContent = `${d.task_count}`;

  const go = (e) => { e.stopPropagation(); exportTo(dest, d.name); };
  add.addEventListener("click", go);
  head.addEventListener("click", go);

  head.append(add, name, count);
  li.append(head);
  return li;
}

async function exportTo(dest, label) {
  const tasks = state.addToTargets || [];
  if (!tasks.length) return;
  // An explicit empty `queue` param targets the main queue; a name targets that
  // playlist. The current queue is the source (null = main).
  const destParam = dest === null ? "?queue=" : `?queue=${encodeURIComponent(dest)}`;
  const { ok, data } = await sendJSON(
    `/api/queue/import${destParam}`, "POST",
    { source: state.activePlaylist, tasks });
  if (!ok) { alert((data && data.error) || "could not add tasks"); return; }
  await loadPlaylists();
  renderAddTo();   // refresh destination counts
  const n = (data && data.imported && data.imported.length) || 0;
  const status = $("addto-status");
  if (status) {
    status.textContent = `Added ${n} task${n === 1 ? "" : "s"} to ${label}.`;
    status.hidden = false;
  }
}

// --------------------------------------------------------------------------
// Settings — full-page multi-tier editor
// --------------------------------------------------------------------------
const settingsState = {
  tiers: [],
  activeSurface: null,
  activeCategory: null,
  dirty: {},
  errors: {},
  searchQuery: "",
};

async function openSettings() {
  const data = await getJSON("/api/settings");
  settingsState.tiers = data.tiers || [];
  settingsState.dirty = {};
  settingsState.errors = {};
  settingsState.searchQuery = "";

  if (settingsState.tiers.length && !settingsState.activeSurface) {
    const first = settingsState.tiers[0];
    settingsState.activeSurface = first.surface;
    if (first.categories.length) {
      settingsState.activeCategory = first.categories[0].name;
    }
  }

  setView("settings");
  renderSettingsSidebar();
  renderSettingsFields();
  updateSaveBar();
  $("settings-search").value = "";
}

function renderSettingsSidebar() {
  const tree = $("settings-tree");
  tree.innerHTML = "";
  for (const tier of settingsState.tiers) {
    const div = document.createElement("div");
    div.className = "st-tier";
    const label = document.createElement("div");
    label.className = "st-tier-label";
    label.textContent = tier.surface.charAt(0).toUpperCase() + tier.surface.slice(1);
    div.append(label);
    for (const cat of tier.categories) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "st-cat";
      if (tier.surface === settingsState.activeSurface && cat.name === settingsState.activeCategory) {
        btn.classList.add("active");
      }
      btn.textContent = cat.name;
      btn.setAttribute("role", "treeitem");
      btn.addEventListener("click", () => {
        settingsState.activeSurface = tier.surface;
        settingsState.activeCategory = cat.name;
        settingsState.searchQuery = "";
        $("settings-search").value = "";
        renderSettingsSidebar();
        renderSettingsFields();
      });
      div.append(btn);
    }
    tree.append(div);
  }
}

function renderSettingsFields() {
  const pane = $("settings-fields-pane");
  pane.innerHTML = "";

  const query = settingsState.searchQuery.toLowerCase().trim();
  if (query) {
    renderSearchResults(pane, query);
    return;
  }

  const tier = settingsState.tiers.find(t => t.surface === settingsState.activeSurface);
  if (!tier) return;
  const cat = tier.categories.find(c => c.name === settingsState.activeCategory);
  if (!cat) return;

  const title = document.createElement("h2");
  title.className = "settings-cat-title";
  title.textContent = cat.name;
  pane.append(title);

  for (const field of cat.fields) {
    pane.append(buildFieldRow(field, tier.surface));
  }

  const allReadonly = cat.fields.every(f => f.type === "readonly");
  if (!allReadonly) {
    const rawDetails = document.createElement("details");
    rawDetails.className = "sf-raw-json";
    const summary = document.createElement("summary");
    summary.textContent = "Raw JSON";
    const textarea = document.createElement("textarea");
    textarea.rows = 8;
    textarea.spellcheck = false;
    const rawData = {};
    for (const f of cat.fields) {
      if (!f.secret && f.type !== "readonly") rawData[f.key] = f.stored;
    }
    textarea.value = JSON.stringify(rawData, null, 2);
    textarea.dataset.surface = tier.surface;
    textarea.dataset.category = cat.name;
    rawDetails.append(summary, textarea);
    pane.append(rawDetails);
  }
}

function renderSearchResults(pane, query) {
  const title = document.createElement("h2");
  title.className = "settings-cat-title";
  title.textContent = `Search: "${query}"`;
  pane.append(title);

  let count = 0;
  for (const tier of settingsState.tiers) {
    for (const cat of tier.categories) {
      for (const field of cat.fields) {
        const searchable = `${field.label} ${field.key} ${field.desc}`.toLowerCase();
        if (searchable.includes(query)) {
          pane.append(buildFieldRow(field, tier.surface));
          count++;
        }
      }
    }
  }
  if (!count) {
    const empty = document.createElement("div");
    empty.className = "sf-empty-search";
    empty.textContent = "No settings match your search.";
    pane.append(empty);
  }
}

function buildFieldRow(field, surface) {
  const row = document.createElement("div");
  row.className = "sf-row";
  const fullKey = `${surface}.${field.key}`;
  if (fullKey in settingsState.dirty) row.classList.add("sf-dirty");
  if (fullKey in settingsState.errors) row.classList.add("sf-error");

  const head = document.createElement("div");
  head.className = "sf-head";
  const label = document.createElement("span");
  label.className = "sf-label";
  label.textContent = field.label;
  const key = document.createElement("code");
  key.className = "sf-key";
  key.textContent = field.key;
  head.append(label, key);

  const badges = document.createElement("span");
  badges.className = "sf-badges";
  // Badge only the consequential apply mode: restart. next-task and live are
  // the common cases and get no badge — they would just be noise.
  if (field.apply === "restart") {
    const b = document.createElement("span");
    b.className = "sf-badge sf-badge-restart";
    b.textContent = "restart";
    badges.append(b);
  }
  if (field.secret) {
    const b = document.createElement("span");
    b.className = "sf-badge sf-badge-secret";
    b.textContent = "secret";
    badges.append(b);
  }
  head.append(badges);
  row.append(head);

  const desc = document.createElement("div");
  desc.className = "sf-desc";
  desc.textContent = field.desc;
  desc.id = `sf-desc-${fullKey}`;
  row.append(desc);

  if (field.env_shadowed) {
    const warn = document.createElement("div");
    warn.className = "sf-env-warn";
    warn.textContent = `Overridden by \`${field.env}\`; editing the file won't change the running value until the env var is unset.`;
    row.append(warn);
  }

  const control = document.createElement("div");
  control.className = "sf-control";
  control.setAttribute("aria-describedby", `sf-desc-${fullKey}`);
  control.append(buildControl(field, surface, fullKey));
  row.append(control);

  if (fullKey in settingsState.errors) {
    const errMsg = document.createElement("div");
    errMsg.className = "sf-error-msg";
    errMsg.textContent = settingsState.errors[fullKey];
    row.append(errMsg);
  }

  return row;
}

function buildControl(field, surface, fullKey) {
  const currentValue = fullKey in settingsState.dirty
    ? settingsState.dirty[fullKey]
    : field.stored;

  switch (field.type) {
    case "bool": return buildToggle(field, surface, fullKey, currentValue);
    case "enum": return buildSelect(field, surface, fullKey, currentValue);
    case "int":
    case "float": return buildNumber(field, surface, fullKey, currentValue);
    case "duration": return buildDuration(field, surface, fullKey, currentValue);
    case "string": return field.secret
      ? buildSecret(field, surface, fullKey)
      : buildText(field, surface, fullKey, currentValue);
    case "string_list":
    case "int_list":
    case "regex_list": return buildChipEditor(field, surface, fullKey, currentValue);
    case "str_map": return buildMapEditor(field, surface, fullKey, currentValue);
    case "readonly": return buildReadonly(currentValue);
    default: return buildText(field, surface, fullKey, currentValue);
  }
}

function markDirty(surface, field, fullKey, value) {
  const original = field.stored;
  if (JSON.stringify(value) === JSON.stringify(original)) {
    delete settingsState.dirty[fullKey];
  } else {
    settingsState.dirty[fullKey] = value;
  }
  delete settingsState.errors[fullKey];
  updateSaveBar();
  const row = document.querySelector(`[data-sf-key="${fullKey}"]`)?.closest(".sf-row");
  if (row) {
    row.classList.toggle("sf-dirty", fullKey in settingsState.dirty);
    row.classList.remove("sf-error");
    const errEl = row.querySelector(".sf-error-msg");
    if (errEl) errEl.remove();
  }
}

const MODEL_ID_KEYWORDS = new Set(["auto", "max", "default", ""]);

function validateModelId(value, allowKeywords) {
  if (value == null) return null;
  const v = String(value).trim();
  if (!v) return allowKeywords ? null : "model id must not be empty";
  if (MODEL_ID_KEYWORDS.has(v.toLowerCase())) {
    return allowKeywords ? null : `'${v}' is a keyword, not a qualified model id \u2014 use provider/model`;
  }
  if (!v.includes("/")) return `'${v}' requires a provider/ prefix (e.g. claude-code/${v})`;
  return null;
}

function fieldValidateHint(field) {
  return field.validate || null;
}

function runFieldValidation(field, fullKey, value) {
  const hint = fieldValidateHint(field);
  if (!hint) return null;
  switch (hint) {
    case "model_id":
      return (value != null) ? validateModelId(value, false) : null;
    case "model_id_or_keyword":
      return (value != null) ? validateModelId(value, true) : null;
    case "model_id_list":
      if (!Array.isArray(value)) return null;
      for (let i = 0; i < value.length; i++) {
        const err = validateModelId(value[i], false);
        if (err) return `item ${i + 1}: ${err}`;
      }
      return null;
    case "model_id_map":
      if (!value || typeof value !== "object") return null;
      for (const [k, v] of Object.entries(value)) {
        let err = validateModelId(k, false);
        if (err) return `key '${k}': ${err}`;
        err = validateModelId(v, false);
        if (err) return `value for '${k}': ${err}`;
      }
      return null;
  }
  return null;
}

function showFieldError(fullKey, msg) {
  settingsState.errors[fullKey] = msg;
  const row = document.querySelector(`[data-sf-key="${fullKey}"]`)?.closest(".sf-row");
  if (row) {
    row.classList.add("sf-error");
    let errEl = row.querySelector(".sf-error-msg");
    if (!errEl) {
      errEl = document.createElement("div");
      errEl.className = "sf-error-msg";
      row.append(errEl);
    }
    errEl.textContent = msg;
  }
}

function clearFieldError(fullKey) {
  delete settingsState.errors[fullKey];
  const row = document.querySelector(`[data-sf-key="${fullKey}"]`)?.closest(".sf-row");
  if (row) {
    row.classList.remove("sf-error");
    const errEl = row.querySelector(".sf-error-msg");
    if (errEl) errEl.remove();
  }
}

function onFieldBlur(field, fullKey) {
  const value = fullKey in settingsState.dirty ? settingsState.dirty[fullKey] : field.stored;
  const err = runFieldValidation(field, fullKey, value);
  if (err) {
    showFieldError(fullKey, err);
  } else {
    clearFieldError(fullKey);
  }
}

function findFieldByFullKey(fullKey) {
  const [surface, ...rest] = fullKey.split(".");
  const key = rest.join(".");
  for (const tier of settingsState.tiers) {
    if (tier.surface !== surface) continue;
    for (const cat of tier.categories) {
      const field = cat.fields.find(f => f.key === key);
      if (field) return field;
    }
  }
  return null;
}

function buildToggle(field, surface, fullKey, value) {
  const wrap = document.createElement("div");
  wrap.className = "sf-toggle";
  const track = document.createElement("div");
  track.className = "sf-toggle-track" + (value ? " on" : "");
  track.dataset.sfKey = fullKey;
  const thumb = document.createElement("div");
  thumb.className = "sf-toggle-thumb";
  track.append(thumb);
  const lbl = document.createElement("span");
  lbl.className = "sf-toggle-label";
  lbl.textContent = value ? "On" : "Off";
  track.addEventListener("click", () => {
    const newVal = !track.classList.contains("on");
    track.classList.toggle("on", newVal);
    lbl.textContent = newVal ? "On" : "Off";
    markDirty(surface, field, fullKey, newVal);
  });
  wrap.append(track, lbl);
  return wrap;
}

function buildSelect(field, surface, fullKey, value) {
  const select = document.createElement("select");
  for (const opt of (field.options || [])) {
    const o = document.createElement("option");
    o.value = opt;
    o.textContent = opt;
    if (opt === value) o.selected = true;
    select.append(o);
  }
  select.dataset.sfKey = fullKey;
  select.addEventListener("change", () => {
    markDirty(surface, field, fullKey, select.value);
  });
  return select;
}

function buildNumber(field, surface, fullKey, value) {
  const input = document.createElement("input");
  input.type = "number";
  input.value = value != null ? value : "";
  input.dataset.sfKey = fullKey;
  if (field.type === "float") input.step = "any";
  input.addEventListener("input", () => {
    const v = field.type === "int" ? parseInt(input.value, 10) : parseFloat(input.value);
    if (!isNaN(v)) markDirty(surface, field, fullKey, v);
  });
  return input;
}

function buildDuration(field, surface, fullKey, value) {
  const wrap = document.createElement("div");
  const input = document.createElement("input");
  input.type = "text";
  input.value = value || "";
  input.placeholder = "e.g. 45s, 30m, 1h30m";
  input.dataset.sfKey = fullKey;
  const hint = document.createElement("div");
  hint.className = "sf-duration-hint";
  const validate = () => {
    const v = input.value.trim();
    if (!v) { hint.textContent = ""; hint.className = "sf-duration-hint"; return; }
    if (/^(\d+[smh]\s*)+$/i.test(v)) {
      hint.textContent = "Valid duration";
      hint.className = "sf-duration-hint valid";
      markDirty(surface, field, fullKey, v);
    } else {
      hint.textContent = "Invalid format (use 45s, 30m, 1h30m)";
      hint.className = "sf-duration-hint invalid";
    }
  };
  input.addEventListener("input", validate);
  validate();
  wrap.append(input, hint);
  return wrap;
}

function buildText(field, surface, fullKey, value) {
  const input = document.createElement("input");
  input.type = "text";
  input.value = value != null ? value : "";
  input.dataset.sfKey = fullKey;
  input.addEventListener("input", () => {
    const v = input.value;
    markDirty(surface, field, fullKey, v || null);
  });
  if (fieldValidateHint(field)) {
    input.addEventListener("blur", () => onFieldBlur(field, fullKey));
  }
  return input;
}

function buildSecret(field, surface, fullKey) {
  const wrap = document.createElement("div");
  const status = document.createElement("div");
  status.className = "sf-secret-status" + (field.is_set ? " is-set" : "");
  status.textContent = field.is_set ? "Currently set" : "Not set";
  const input = document.createElement("input");
  input.type = "password";
  input.placeholder = "Leave blank to keep current value";
  input.dataset.sfKey = fullKey;
  input.addEventListener("input", () => {
    if (input.value) {
      markDirty(surface, field, fullKey, input.value);
    } else {
      delete settingsState.dirty[fullKey];
      updateSaveBar();
    }
  });
  wrap.append(status, input);
  return wrap;
}

function buildReadonly(value) {
  const el = document.createElement("code");
  el.className = "sf-readonly-value";
  el.textContent = value != null ? String(value) : "—";
  return el;
}

function buildChipEditor(field, surface, fullKey, value) {
  const items = Array.isArray(value) ? [...value] : [];
  const wrap = document.createElement("div");
  wrap.className = "sf-chips";
  wrap.dataset.sfKey = fullKey;

  const rerender = () => {
    wrap.innerHTML = "";
    items.forEach((item, i) => {
      const row = document.createElement("div");
      row.className = "sf-chip-row";
      const input = document.createElement("input");
      input.className = "sf-chip-input";
      input.type = field.type === "int_list" ? "number" : "text";
      input.value = item;
      input.addEventListener("input", () => {
        const v = field.type === "int_list" ? parseInt(input.value, 10) : input.value;
        items[i] = v;
        if (field.type === "regex_list") {
          try { new RegExp(input.value); input.classList.remove("invalid"); }
          catch { input.classList.add("invalid"); }
        }
        markDirty(surface, field, fullKey, [...items]);
      });
      if (field.type === "regex_list") {
        try { new RegExp(item); } catch { input.classList.add("invalid"); }
      }
      if (fieldValidateHint(field)) {
        input.addEventListener("blur", () => onFieldBlur(field, fullKey));
      }
      const del = document.createElement("button");
      del.type = "button";
      del.className = "sf-chip-del";
      del.textContent = "\u00d7";
      del.addEventListener("click", () => {
        items.splice(i, 1);
        markDirty(surface, field, fullKey, [...items]);
        rerender();
      });
      row.append(input, del);
      wrap.append(row);
    });
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "sf-chip-add";
    addBtn.textContent = "+ Add";
    addBtn.addEventListener("click", () => {
      items.push(field.type === "int_list" ? 0 : "");
      markDirty(surface, field, fullKey, [...items]);
      rerender();
    });
    wrap.append(addBtn);
  };
  rerender();
  return wrap;
}

function buildMapEditor(field, surface, fullKey, value) {
  const entries = Object.entries(value || {}).map(([k, v]) => ({ k, v }));
  const wrap = document.createElement("div");
  wrap.className = "sf-map";
  wrap.dataset.sfKey = fullKey;

  const collectMap = () => {
    const obj = {};
    for (const e of entries) { if (e.k) obj[e.k] = e.v; }
    return obj;
  };

  const rerender = () => {
    wrap.innerHTML = "";
    entries.forEach((entry, i) => {
      const row = document.createElement("div");
      row.className = "sf-map-row";
      const ki = document.createElement("input");
      ki.className = "sf-map-key";
      ki.placeholder = "key";
      ki.value = entry.k;
      ki.addEventListener("input", () => {
        entries[i].k = ki.value;
        markDirty(surface, field, fullKey, collectMap());
      });
      if (fieldValidateHint(field)) {
        ki.addEventListener("blur", () => onFieldBlur(field, fullKey));
      }
      const sep = document.createElement("span");
      sep.className = "sf-map-sep";
      sep.textContent = "\u2192";
      const vi = document.createElement("input");
      vi.className = "sf-map-val";
      vi.placeholder = "value";
      vi.value = entry.v;
      vi.addEventListener("input", () => {
        entries[i].v = vi.value;
        markDirty(surface, field, fullKey, collectMap());
      });
      if (fieldValidateHint(field)) {
        vi.addEventListener("blur", () => onFieldBlur(field, fullKey));
      }
      const del = document.createElement("button");
      del.type = "button";
      del.className = "sf-chip-del";
      del.textContent = "\u00d7";
      del.addEventListener("click", () => {
        entries.splice(i, 1);
        markDirty(surface, field, fullKey, collectMap());
        rerender();
      });
      row.append(ki, sep, vi, del);
      wrap.append(row);
    });
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "sf-chip-add";
    addBtn.textContent = "+ Add entry";
    addBtn.addEventListener("click", () => {
      entries.push({ k: "", v: "" });
      rerender();
    });
    wrap.append(addBtn);
  };
  rerender();
  return wrap;
}

function updateSaveBar() {
  const bar = $("settings-savebar");
  const count = Object.keys(settingsState.dirty).length;
  if (count === 0) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  $("settings-dirty-count").textContent =
    `${count} unsaved change${count === 1 ? "" : "s"}`;
}

function discardSettings() {
  settingsState.dirty = {};
  settingsState.errors = {};
  updateSaveBar();
  renderSettingsFields();
}

async function saveSettings() {
  const delta = {};
  for (const [fullKey, value] of Object.entries(settingsState.dirty)) {
    const [surface, ...rest] = fullKey.split(".");
    const key = rest.join(".");
    if (!delta[surface]) delta[surface] = {};
    delta[surface][key] = value;
  }

  // Client-side validation before save.
  const clientErrors = {};
  for (const [fullKey, value] of Object.entries(settingsState.dirty)) {
    const field = findFieldByFullKey(fullKey);
    if (!field) continue;
    const err = runFieldValidation(field, fullKey, value);
    if (err) clientErrors[fullKey] = err;
  }
  if (Object.keys(clientErrors).length) {
    settingsState.errors = clientErrors;
    renderSettingsFields();
    return;
  }

  const { ok, data } = await sendJSON("/api/settings", "PUT", delta);
  if (!ok) {
    if (data && data.errors) {
      settingsState.errors = data.errors;
      renderSettingsFields();
    }
    return;
  }

  settingsState.dirty = {};
  settingsState.errors = {};
  settingsState.tiers = data.tiers || settingsState.tiers;
  updateSaveBar();
  renderSettingsFields();

  if (data.restart_required && data.restart_required.length) {
    const banner = $("settings-restart-banner");
    banner.textContent = "Restart required to apply: " +
      data.restart_required.map(k => k.split(".").slice(1).join(".")).join(", ");
    banner.hidden = false;
  }

  if (data.applied_live && data.applied_live.length) {
    for (const key of data.applied_live) {
      if (key === "player.theme" || key.endsWith(".theme")) {
        const tier = settingsState.tiers.find(t => t.surface === "player");
        if (tier) {
          for (const cat of tier.categories) {
            const f = cat.fields.find(f => f.key === "theme");
            if (f) {
              localStorage.setItem(THEME_KEY, f.stored);
              applyTheme(f.stored);
            }
          }
        }
      }
      if (key === "player.transport_mode" || key.endsWith(".transport_mode")) {
        const tier = settingsState.tiers.find(t => t.surface === "player");
        if (tier) {
          for (const cat of tier.categories) {
            const f = cat.fields.find(f => f.key === "transport_mode");
            if (f && f.stored) setMode(f.stored);
          }
        }
      }
    }
  }
}

function initSettingsSearch() {
  const input = $("settings-search");
  if (!input) return;
  input.addEventListener("input", () => {
    settingsState.searchQuery = input.value;
    renderSettingsFields();
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      input.value = "";
      settingsState.searchQuery = "";
      renderSettingsFields();
    }
  });
}

// --------------------------------------------------------------------------
// Restart the manager (operator-requested in-app restart)
// --------------------------------------------------------------------------
async function restartManager() {
  if (!window.confirm(
    "Restart the manager?\n\n" +
    "The manager will re-exec to pick up settings and new code. The UI " +
    "will reconnect automatically once it is back."
  )) return;

  // Lightweight full-screen "Restarting…" overlay reusing the modal styling.
  const overlay = document.createElement("div");
  overlay.className = "modal";
  overlay.innerHTML =
    '<div class="modal-card"><h3>Restarting manager…</h3>' +
    '<p class="raw-json" id="restart-status">Sending restart request…</p></div>';
  document.body.appendChild(overlay);
  const status = overlay.querySelector("#restart-status");

  const { ok } = await sendJSON("/api/control/restart", "POST", {});
  if (!ok) {
    status.textContent = "Restart request failed. The manager was not restarted.";
    setTimeout(() => overlay.remove(), 3000);
    return;
  }
  status.textContent = "Waiting for the manager to come back…";

  // Poll a cheap existing GET until the server answers again, then reload.
  // The server drops the socket mid-restart, so failures here are expected;
  // we only reload once /api/info responds from the fresh process.
  const startedAt = Date.now();
  const poll = async () => {
    try {
      const r = await fetch("/api/info", { cache: "no-store" });
      if (r.ok) { location.reload(); return; }
    } catch (_e) { /* still down — keep polling */ }
    if (Date.now() - startedAt > 60000) {
      status.textContent =
        "The manager is taking longer than expected. Reloading anyway…";
      setTimeout(() => location.reload(), 2000);
      return;
    }
    setTimeout(poll, 1000);
  };
  setTimeout(poll, 1500);
}

// --------------------------------------------------------------------------
// Wiring
// --------------------------------------------------------------------------
function wire() {
  $("btn-play").addEventListener("click", togglePlayPause);
  $("btn-stop").addEventListener("click", () => transport("stop"));
  $("btn-skip").addEventListener("click", () => transport("skip"));
  for (const b of document.querySelectorAll("#mode .mode-opt")) {
    b.addEventListener("click", () => setMode(b.dataset.mode));
  }
  for (const b of document.querySelectorAll("#bottomnav .navbtn")) {
    b.addEventListener("click", () =>
      b.dataset.view === "now" ? cycleNow() : setView(b.dataset.view));
  }
  document.addEventListener("keydown", onGlobalKeydown);
  $("btn-add").addEventListener("click", openAdd);
  $("queue-info").addEventListener("click", () => openPlaylistInfo(state.activePlaylist ?? LIBRARY_QUEUE));
  // Queue chrome play/pause: holds and releases the focused queue in place.
  const queuePlayBtn = $("queue-play");
  if (queuePlayBtn) queuePlayBtn.addEventListener("click", toggleQueuePlayPause);
  // UP NEXT sort toggle: manual (drag) order <-> priority sort.
  const sortBtn = $("queue-sort");
  if (sortBtn) sortBtn.addEventListener("click", toggleSortMode);
  // UP NEXT eye toggle: show <-> hide the disabled rows.
  const hideDisabledBtn = $("queue-hide-disabled");
  if (hideDisabledBtn) hideDisabledBtn.addEventListener("click", toggleHideDisabled);
  // Play-priority filter: [ALL|P0..P5] multi-select. ALL clears the filter;
  // each Pn toggles that level in/out of the set.
  const playFilter = $("play-filter");
  if (playFilter) {
    for (const opt of playFilter.querySelectorAll(".pf-opt")) {
      opt.addEventListener("click", () => {
        const raw = opt.dataset.priority;
        if (raw === "all") setPlayPriorities([]);
        else togglePlayPriority(Number(raw));
      });
    }
  }
  wireFindings();
  $("queue-tab-next").addEventListener("click", () => setQueueTab("next"));
  $("queue-tab-scheduled").addEventListener("click", () => setQueueTab("scheduled"));
  // Queue Add dropdown: New task / Add from playlist.
  $("btn-add-menu").addEventListener("click", (e) => { e.stopPropagation(); toggleAddMenu(); });
  for (const item of document.querySelectorAll("#add-menu .add-menu-item")) {
    item.addEventListener("click", () => {
      closeAddMenu();
      if (item.dataset.act === "new") openAdd();
      else if (item.dataset.act === "import-repo") openRepoImport();
      else openAddFrom();
    });
  }
  document.addEventListener("click", closeAddMenu);
  // The floating row-actions menu closes on any outside click, and on scroll
  // or resize (it's absolutely positioned to its trigger, so it would drift).
  document.addEventListener("click", (e) => {
    if (!rowMenuEl) return;
    const inMenu = rowMenuEl.contains(e.target);
    const inSub = rowSubmenuEl && rowSubmenuEl.contains(e.target);
    if (!inMenu && !inSub) closeRowMenu();
  });
  window.addEventListener("resize", closeRowMenu);
  window.addEventListener("scroll", closeRowMenu, true);
  $("addfrom-close").addEventListener("click", () => ($("addfrom-modal").hidden = true));
  $("addfrom-modal").addEventListener("click", (e) => {
    if (e.target === $("addfrom-modal")) $("addfrom-modal").hidden = true;
  });
  $("addto-close").addEventListener("click", () => ($("addto-modal").hidden = true));
  $("addto-modal").addEventListener("click", (e) => {
    if (e.target === $("addto-modal")) $("addto-modal").hidden = true;
  });
  $("repoimport-close").addEventListener("click", () => ($("repoimport-modal").hidden = true));
  $("repoimport-modal").addEventListener("click", (e) => {
    if (e.target === $("repoimport-modal")) $("repoimport-modal").hidden = true;
  });
  $("repoimport-go").addEventListener("click", runRepoImport);
  $("repoimport-all-check").addEventListener("change", toggleAllRepoImport);
  // Gear → popup menu (Settings / Workers / Repos), mirroring the Add dropdown.
  $("btn-settings").addEventListener("click", (e) => {
    e.stopPropagation();
    toggleSettingsMenu();
  });
  for (const item of document.querySelectorAll("#settings-menu .add-menu-item")) {
    item.addEventListener("click", () => {
      closeSettingsMenu();
      const act = item.dataset.act;
      if (act === "settings") openSettings();
      else if (act === "workers") setView("workers");
      else if (act === "repos") setView("repos");
      else if (act === "workflows") setView("workflows");
      else if (act === "restart") restartManager();
    });
  }
  document.addEventListener("click", closeSettingsMenu);
  $("settings-discard").addEventListener("click", discardSettings);
  $("settings-save-btn").addEventListener("click", saveSettings);
  initSettingsSearch();
  $("btn-clear").addEventListener("click", clearCompleted);
  $("btn-stats").addEventListener("click", openStats);
  $("stats-back").addEventListener("click", closeStats);
  $("detail-back").addEventListener("click", closeDetailScreen);
  $("btn-add-playlist").addEventListener("click", openPlaylistCreate);
  $("playlist-cancel").addEventListener("click", () => ($("playlist-modal").hidden = true));
  $("playlist-save").addEventListener("click", savePlaylist);
  // Playlists page: scan the workspace for git repos -> one playlist per repo.
  const rescanPlBtn = $("btn-rescan-playlists");
  if (rescanPlBtn) rescanPlBtn.addEventListener("click", () => rescanPlaylists(rescanPlBtn));
  // Playlists page: toggle visibility of hidden (disabled) playlists.
  const showHiddenBtn = $("btn-show-hidden");
  if (showHiddenBtn) showHiddenBtn.addEventListener("click", () => {
    state.showHidden = !state.showHidden;
    renderPlaylists();
  });
  // Playlist-info pane: the top-left chevron cancels (discards edits).
  const plInfoBack = $("playlist-info-back");
  if (plInfoBack) plInfoBack.addEventListener("click", closePlaylistInfo);
  // Repos page: re-scan the workspace for repos (auto-resumes paused tasks).
  const rescanBtn = $("btn-rescan");
  if (rescanBtn) rescanBtn.addEventListener("click", () => rescanRepos(rescanBtn));
  // Back/forward and manual hash edits drive the deep-linked detail view.
  window.addEventListener("hashchange", applyHash);
}

// Periodic safety refresh: SSE drives live updates; this polled pass is the
// fallback for missed frames. Cadence is config-driven (manager.cadences.
// refresh_ms via /api/info, captured in applyBranding); the constant only
// covers the case where /api/info is unavailable.
const FALLBACK_REFRESH_MS = 20000;
let refreshMs = FALLBACK_REFRESH_MS;
function startAutoRefresh() {
  setInterval(() => {
    loadRuns();
    loadQueue();
    loadPlaylists();
    // The Repos page's Monitoring/CI-Hold badges are CI state, which changes
    // on the reconciler's cadence rather than on an operator action -- without
    // this the badges only moved on a view switch. Scoped to the active view
    // so every other screen keeps its existing request budget.
    if (state.view === "repos") loadRepos();
    // Cheap, and the only way a mid-session clock correction on the host ever
    // reaches the ages already on screen.
    getJSON("/api/info").then(applyServerClock).catch(() => {});
  }, refreshMs);
}

// Retitle the shared operator UI when it's served by the manager, and pick up
// the config-driven refresh cadence. The manager exposes /api/info with
// brand_name + refresh_ms; without it the static branding and fallback stand.
async function applyBranding() {
  try {
    const info = await getJSON("/api/info");
    if (info && info.brand_name) {
      const el = $("brand-name") || document.querySelector(".brand-name");
      if (el) el.textContent = info.brand_name;
      document.title = info.brand_name;
    }
    if (info && typeof info.refresh_ms === "number" && info.refresh_ms > 0) {
      refreshMs = info.refresh_ms;
    }
    applyServerClock(info);
  } catch { /* no /api/info (single-process server): keep static branding */ }
}

async function init() {
  wire();
  // Await so the config-driven refresh_ms lands before startAutoRefresh reads it.
  await applyBranding();
  setView("now");
  let defaultTheme = "dark";
  try {
    const s = await getJSON("/api/settings");
    if (s.tiers) {
      const player = s.tiers.find(t => t.surface === "player");
      if (player) {
        for (const cat of player.categories) {
          for (const f of cat.fields) {
            if (f.key === "theme" && f.stored) defaultTheme = f.stored;
            if (f.key === "transport_mode" && f.stored) setMode(f.stored);
          }
        }
      }
    } else {
      defaultTheme = (s.values && s.values.theme) || defaultTheme;
      if (s.values && s.values.transport_mode) setMode(s.values.transport_mode);
    }
  } catch { /* settings optional at boot */ }
  initTheme(defaultTheme);
  // Establish the active queue first so queue/runs load against the right one.
  try {
    const active = await getJSON("/api/active");
    syncActivePlaylist(active && active.active_playlist);
  } catch { /* default to main */ }
  await Promise.all([loadQueue(), loadRuns(), loadPlaylists(), loadRepos(), loadWorkflows()]);
  // Seed the per-queue state map, then drive the focused queue's view from it
  // (the aggregate flat state follows whichever queue is running, which may not
  // be the focused one).
  await refreshQueues();
  applyFocusedState();
  // Restore a deep-linked detail view (#task=<id>) once data is loaded.
  applyHash();
  startAutoRefresh();
  setInterval(tickElapsed, 1000);
}

init();
