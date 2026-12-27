"""Worker-facing manager API — checkin / poll / heartbeat / run events /
submit / resolve-result.

Split out of ``manager/app.py`` in Phase 3 of the rebuild-in-place migration;
Phase 4 rewrote ``worker_submit`` around the pure transition core; Phase 7 made
landing asynchronous. The submit handler parses the outcome, computes a
:class:`~nightshift.lifecycle.Transition` or a :class:`~nightshift.lifecycle.
GitPhase`, and branches:

* no git work (blocked/error/no-change) — apply the transition synchronously,
  exactly as Phase 4 did;
* adopt-check / split harvest — bounded git jobs on the per-repo executor,
  awaited inline (the response reports their result);
* land — CAS the attempt RUNNING → LANDING (``on_land_enqueued``, persisting
  ``branch_ref``/``head_sha`` for restart recovery), enqueue the serialized
  land job, and return ``{"queued": true}`` immediately so heartbeats and
  polls keep flowing during a slow land. The job's completion applies the same
  ``on_land_result`` transition via ``store.apply_transition``, whose CAS
  (attempt still LANDING, still this worker's) is the stale-result fence; a
  refused result is logged and traced on the run's event log.

``worker_poll`` is a read-only hot path (candidates → pick → create the
attempt → return); deadline expiry, stale-worker reaping, and hold writes
live in the reconciler.
Endpoints are registered onto the shared FastAPI app by
:func:`register_worker_api`; the app wiring (store, registry, event emitter,
SSE broadcaster, executor pool, sync throttle) is injected by ``create_app``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, assert_never

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

from nightshift import janitor, repos
from nightshift import playlists as playlists_mod
from nightshift.config.manager import ManagerConfig
from nightshift.events import new_run_id
from nightshift.git.executor import ExecutorPool
from nightshift.git.refs import published_base
from nightshift.git.squash import compute_code_loc
from nightshift.git.store import commit_tasks
from nightshift.git.sync import SyncThrottle, sync_main_locked
from nightshift.lifecycle import (
    ATTEMPT_RESOLVABLE_STATES,
    LAND_SUCCESS_KINDS,
    MERGE_FAILURE_KINDS,
    AttemptRef,
    AttemptState,
    Backoff,
    FailureKind,
    GitPhase,
    LandingMode,
    LandKind,
    LandOutcome,
    RetryPolicy,
    RunStatus,
    SubmitPolicy,
    TaskHoldKind,
    Transition,
    WorkflowStepPolicy,
)
from nightshift.manager import failure_policy
from nightshift.manager.landing import (
    adopt_or_nothing_locked,
    canonical_head,
    land_locked,
    push_resolved_main_locked,
)
from nightshift.manager.registry import Registry
from nightshift.manager.scheduler import (
    WorkerFilter,
    build_candidates,
    pick_next,
    queue_label,
)
from nightshift.manager.store import NightshiftStore
from nightshift.manager.wire import (
    BroadcastFn,
    CheckinBody,
    EmitFn,
    HeartbeatBody,
    PollBody,
    ResolveResultBody,
    RunEventsBody,
    StartResolveFn,
    SubmitBody,
    jsonable,
)
from nightshift.manager.work_orders import (
    _DOCS_PIN_DIRTY_KEY,
    _DOCS_PIN_KEY,
    DocsBlocked,
    build_work_order,
    is_ci_fix_task,
    red_repos,
    task_meta,
)
from nightshift.model_id import provider_of
from nightshift.schedules import RUN_KIND, SCHEDULED_LANE, in_lane
from nightshift.spawn_daily import (
    is_failed,
    load_queue_config,
    resolve_config,
    split_frontmatter,
)
from nightshift.task_files import (
    delete_artifacts,
    drop_completed_task,
    failed_tasks,
    frontmatter_held_tasks,
    harvest_split_output,
    set_engine_meta,
    set_task_meta,
    task_is_evergreen,
    write_artifact,
)
from nightshift.transitions import (
    ABORT_HOLD_REASON,
    on_deadline,
    on_janitor_result,
    on_land_enqueued,
    on_land_result,
    on_split_result,
    on_submit,
    on_workflow_land,
    on_workflow_split,
)
from nightshift.workflows import (
    END,
    StepKind,
    format_visits,
    make_resolver,
    parse_visits,
    route,
)


# A submit is only honored while its attempt is RUNNING AND owned by the
# submitting worker. An expired, aborted, or already consumed attempt means
# the task may have been re-dispatched elsewhere — honoring the stale submit
# would double-land it. 409, no writes (enforced by apply_transition's CAS).
# The wording is the pre-Phase-8 wire detail, kept byte-identical.
_STALE_SUBMIT = "stale submit: lease is not live for this worker"

_log = logging.getLogger("nightshift.manager.api_worker")

# How long an environment failure cools the submitting worker down for its
# queue (Phase 5): long enough that a broken box stops eating the queue,
# short enough that a transient outage self-heals without operator action.
WORKER_COOLDOWN_SECONDS = 300.0

# A doc step's document rides the submit payload (spec §7.1): capped at 256 KB
# so a runaway agent can't wedge the tasks repo with a multi-megabyte commit.
_DOCUMENT_MAX_BYTES = 256 * 1024

# Absolute ceiling for any operator-configured document cap (under GitHub's
# non-LFS blob limit).  Imported by docs_resolve for the effective-cap helper.
DOCUMENT_CAP_CEILING_BYTES = 5 * 1024 * 1024


def _refused(body: SubmitBody, reason: str) -> SubmitBody:
    """The submit as a failed attempt, for a result that cannot be used."""
    return body.model_copy(update={
        "status": RunStatus.ERROR,
        "failure_kind": FailureKind.WORKER_ERROR,
        "failure_reason": reason,
        "result_line": reason,
        "document": None,
        "janitor": None,
    })


def _build_workflow_step_policy(
    workflows: dict[str, Any],
    attempt_workflow: dict[str, Any] | None,
    meta: dict[str, Any],
    outcome_signal: str | None,
    *,
    evergreen: bool,
) -> WorkflowStepPolicy | None:
    """Resolve the step policy the pure transition core acts on (§6.3).

    The api layer owns definition-loading and graph routing; the transition
    core only reads the precomputed verdict. Returns ``None`` for a non-workflow
    attempt (no workflow block persisted on the row), leaving the classic
    transitions in charge.
    """
    if not attempt_workflow:
        return None
    name = str(attempt_workflow.get("name") or "").strip()
    step_id = str(attempt_workflow.get("step") or "").strip()
    wf = workflows.get(name)
    if wf is None or not step_id or not wf.has_step(step_id):
        # An authoring error here would have blocked the task at dispatch; a
        # missing definition at submit time (e.g. a hot-removed asset) is not
        # ours to route — fall back to the classic transitions.
        return None
    step = wf.step(step_id)
    route_to = route(step, outcome_signal)
    visits = parse_visits(str(meta.get("workflow_visits") or ""))
    dest_kind: StepKind | None = None
    dest_exhausted = False
    exhausted_reason = ""
    if route_to != END:
        dest = wf.step(route_to)
        dest_kind = dest.kind
        # Entry-based counting (§6.4): entering ``route_to`` would make its
        # visit count ``current + 1``; exhausted iff that exceeds its budget.
        prospective = visits.get(route_to, 0) + 1
        if prospective > dest.max_visits:
            dest_exhausted = True
            exhausted_reason = (
                f"workflow '{name}' budget exhausted at step '{route_to}' "
                f"(max_visits={dest.max_visits})"
            )
    return WorkflowStepPolicy(
        workflow=name,
        step_id=step_id,
        kind=step.kind,
        output=step.output,
        route_to=route_to,
        dest_kind=dest_kind,
        dest_visits_exhausted=dest_exhausted,
        evergreen=evergreen,
        visits=visits,
        exhausted_reason=exhausted_reason,
    )


def _cooldown_exclusions(
    cooldowns: dict[tuple[str, str], datetime], worker_id: str
) -> set[str]:
    """Reap expired worker cooldowns and return the queue labels this worker
    is currently cooled down for (other workers keep seeing those queues)."""
    now = datetime.now(UTC)
    excluded: set[str] = set()
    for (wid, label), expiry in list(cooldowns.items()):
        if expiry <= now:
            cooldowns.pop((wid, label), None)
        elif wid == worker_id:
            excluded.add(label)
    return excluded


def register_worker_api(
    app: FastAPI,
    *,
    cfg: ManagerConfig,
    workspace: Path,
    tasks_root: Path,
    tasks_repo: str,
    _store: Callable[[], NightshiftStore],
    _registry: Callable[[], Registry],
    _emit: EmitFn,
    _queue_from_label: Callable[[str | None], str | None],
    _all_queues: Callable[[], list[str | None]],
    _failure_state: Callable[[str], failure_policy.QueueFailureState],
    _start_resolve: StartResolveFn,
    _broadcast: BroadcastFn,
    # Phase 7: the per-repo git executor pool and the app-owned sync throttle
    # (all git mutation routes through the pool; the throttle replaces the
    # old module-global sync state).
    _executors: ExecutorPool,
    _sync_throttle: SyncThrottle,
) -> None:
    """Register the worker endpoints. Shared wiring (store/registry accessors,
    the event emitter, the SSE broadcaster, the executor pool, and the resolve
    spawner) is injected by ``create_app`` under the same names the handler
    bodies always used."""
    def _set_frontmatter_flag_job(
        queue: str | None, task: str, key: str, value: bool,
        *, reason_key: str | None = None, reason: str | None = None,
    ) -> None:
        """Write a boolean frontmatter field (quarantined/failed) and an
        optional companion reason field directly to the task's .md file.
        Runs as a tasks-repo executor job (content-store mutation).

        This is the single writer for quarantine/failed state — the .md file
        is the source of truth, not the DB overlay.
        """
        changes: dict[str, object | None] = {key: value}
        if reason_key:
            changes[reason_key] = reason if value else None
        tasks_rel = playlists_mod.tasks_rel(queue)
        set_task_meta(tasks_root, task, changes, tasks_rel)
        commit_tasks(tasks_root, f"nightshift: {key} {task}")

    def _set_engine_meta_job(
        queue: str | None, task: str, changes: dict[str, object | None],
    ) -> None:
        """Write engine-owned workflow meta (``workflow_step``/``workflow_visits``)
        to the task's .md file and commit. The engine meta lane is separate from
        operator meta: only :func:`set_engine_meta` may touch these keys."""
        tasks_rel = playlists_mod.tasks_rel(queue)
        set_engine_meta(tasks_root, task, changes, tasks_rel)
        commit_tasks(tasks_root, f"nightshift: workflow step {task}")

    def _write_artifact_job(
        queue: str | None, task: str, name: str, text: str,
    ) -> None:
        """Persist a workflow artifact (doc-step output) into the task's
        artifacts dir and commit it to the tasks repo."""
        tasks_rel = playlists_mod.tasks_rel(queue)
        write_artifact(tasks_root, task, name, text, tasks_rel)
        commit_tasks(tasks_root, f"nightshift: artifact {name} {task}")

    def _workflow_reset_job(queue: str | None, task: str) -> None:
        """Evergreen ``$end`` reset (§6.5): clear the engine meta lane and drop
        the workflow's artifacts, leaving the (evergreen) brief in place.

        The docs feature (spec §4 / §7): also clear ``docs_pin`` so the next
        cycle re-pins to the then-current ``base_ref``. Attachments and the
        operator-owned ``docs:``/``attachments:`` frontmatter are retained —
        operator inputs are cycle-independent.
        """
        tasks_rel = playlists_mod.tasks_rel(queue)
        set_engine_meta(
            tasks_root, task,
            {
                "workflow_step": None,
                "workflow_visits": None,
                "docs_pin": None,
            },
            tasks_rel,
        )
        delete_artifacts(tasks_root, task, tasks_rel)
        commit_tasks(tasks_root, f"nightshift: workflow reset {task}")

    def _record_janitor_job(
        queue: str | None, task: str, run_id: str,
        block: dict[str, Any], report: janitor.Report,
        still_owned: Callable[[], bool],
    ) -> bool:
        """Write a Janitor run's findings and inventory in one commit. It is safe
        to repeat, so it runs before the attempt is marked finished. False, with
        nothing written, if the attempt ended while this job waited its turn."""
        if not still_owned():
            return False
        tasks_rel = playlists_mod.tasks_rel(queue)
        janitor.record(
            tasks_root, tasks_rel, run_id=run_id, task=task,
            block=block, report=report, now=datetime.now(UTC),
        )
        title = janitor.reviewer_of_block(block).title.lower()
        commit_tasks(
            tasks_root, f"nightshift: {title} report {task}", pathspecs=(tasks_rel,)
        )
        return True

    def _task_is_failed_in_frontmatter(queue: str | None, task: str) -> bool:
        """Check if a task is currently marked ``failed: true`` in frontmatter."""
        tasks_rel = playlists_mod.tasks_rel(queue)
        task_path = tasks_root / tasks_rel / f"{task}.md"
        if not task_path.exists():
            return False
        text = task_path.read_text(errors="replace")
        if not text.startswith("---"):
            return False
        meta = split_frontmatter(text)[0]
        return is_failed(meta)

    async def _same_worktree_failures(
        queue: str | None, run_id: str, body: SubmitBody
    ) -> int:
        """How many attempts of this task just before ``run_id`` failed with the
        same ``worktree_failed`` error as ``body``."""
        if body.failure_kind is not FailureKind.WORKTREE_FAILED:
            return 0
        count = 0
        for past in await _store().list_attempts(queue=queue or ""):
            if past["task"] != body.task or past["id"] == run_id:
                continue
            if (
                past.get("failure_kind") != FailureKind.WORKTREE_FAILED
                or past.get("failure_reason") != body.failure_reason
            ):
                break
            count += 1
        return count

    # ----- worker auth (optional shared secret) ---------------------------- #

    def _require_secret(x_nightshift_secret: str | None = Header(default=None)) -> None:
        if cfg.shared_secret and x_nightshift_secret != cfg.shared_secret:
            raise HTTPException(status_code=401, detail="bad or missing worker secret")

    async def _lease_and_build(
        queue: str | None, task: str, repo: str | None,
        required_mcps: tuple[str, ...],
        *, worker_id: str, backend: str | None,
    ) -> dict[str, Any] | None:
        """Lease + work-order construction shared by the poll hot path and
        Phase-7 chaining. Clears any stale repo/blocked overlay, resyncs origin
        for remote landing, stamps a workflow first-step + visit when the brief
        has no cursor yet, builds the order, and CAS-creates the attempt (with
        the persisted workflow routing block). Returns the work order, or
        ``None`` when the CAS lost the race for this task."""
        store = _store()
        # Clear any prior paused/blocked overlay (e.g. a now-resolved repo) so
        # the dispatch is clean, and pin the target repo's HEAD as base_ref.
        prior = await store.get_task_state(queue, task)
        if prior and prior.get("state") in (
            TaskHoldKind.REPO_UNAVAILABLE, TaskHoldKind.BLOCKED,
        ):
            await store.clear_task_state(queue, task)
        # Origin-aware dispatch: for any remote-landing mode resync local main
        # to origin/main before pinning base_ref. Best-effort.
        d_meta = task_meta(tasks_root, task, queue)
        d_mode = LandingMode.PR if d_meta.get("make_pr") else cfg.landing_mode
        if (
            repo
            and d_mode.is_remote
            and cfg.rendezvous_remote
            and _sync_throttle.due(workspace, repo, cfg.cadences.git_refresh_seconds)
        ):
            with contextlib.suppress(Exception):
                await asyncio.wrap_future(_executors.submit(repo, partial(
                    sync_main_locked,
                    workspace, repo, cfg.rendezvous_remote,
                    min_interval_seconds=cfg.cadences.git_refresh_seconds,
                    force=False,
                    throttle=_sync_throttle,
                )))
        base_ref = canonical_head(workspace / repo) if repo else None
        run_id = new_run_id()
        # Workflow first-step stamp (§6.4): a workflow brief with no
        # ``workflow_step`` yet gets the first step + its first visit written
        # *before* the work order is built, so the order carries the correct
        # step's artifacts + routing. (Chained steps already carry a cursor.)
        wf_name = str(d_meta.get("workflow") or "").strip()
        if wf_name:
            wf_def = app.state.workflows.get(wf_name)
            if wf_def is not None and not str(d_meta.get("workflow_step") or "").strip():
                first_step = wf_def.first.id
                with contextlib.suppress(Exception):
                    await _run_tasks_repo_job(_executors, tasks_repo, partial(
                        _set_engine_meta_job, queue, task,
                        {
                            "workflow_step": first_step,
                            "workflow_visits": format_visits({first_step: 1}),
                        },
                    ))
        try:
            order = build_work_order(
                workspace, tasks_root, task, queue, repo,
                run_id, run_id, base_ref, cfg,
                workflow_defs=app.state.workflows,
            )
            # A worker elsewhere can only fetch pushed commits. The attempt row
            # keeps local main: adoption compares against it, and an older base
            # there would make unpushed commits look like the agent's own land.
            if repo and d_mode.is_remote and cfg.rendezvous_remote:
                order["base_ref"] = published_base(
                    workspace / repo, cfg.rendezvous_remote
                )
        except DocsBlocked as exc:
            # Authoring/environment error resolving ``docs:``/``attachments:``
            # (spec §7): hold the task with the operator-facing reason and
            # hand out no lease. The reconciler / operator surface the reason
            # through the existing task-state overlay.
            with contextlib.suppress(Exception):
                await store.set_task_state(
                    queue, task, TaskHoldKind.BLOCKED,
                    blocked_reason=exc.reason,
                )
            return None
        except (janitor.DamagedFile, janitor.OtherRepo, janitor.AllDisabled) as exc:
            # A damaged janitor file, rows that describe another repo, or no
            # enabled row: nothing can be reviewed until the operator settles it.
            with contextlib.suppress(Exception):
                await store.set_task_state(
                    queue, task, TaskHoldKind.BLOCKED, blocked_reason=str(exc),
                )
            return None
        # Persist a fresh ``docs_pin`` when resolution rewrote it. The pin
        # rides the same tasks-repo executor lane as the workflow cursor,
        # then is stripped from the order so the wire stays clean.
        if order.get(_DOCS_PIN_DIRTY_KEY):
            rendered = order.get(_DOCS_PIN_KEY)
            with contextlib.suppress(Exception):
                await _run_tasks_repo_job(_executors, tasks_repo, partial(
                    _set_engine_meta_job, queue, task, {"docs_pin": rendered},
                ))
        order.pop(_DOCS_PIN_KEY, None)
        order.pop(_DOCS_PIN_DIRTY_KEY, None)
        planned_validate = order["config"].get("validate_cmd") or None
        # The attempt row persists the work order's workflow block MINUS
        # ``artifacts`` (context lives in the tasks repo; the row stores routing
        # metadata only) so the submit path can compute the step policy.
        wf_block = order["config"].get("workflow")
        wf_persisted = (
            {k: v for k, v in wf_block.items() if k != "artifacts"}
            if wf_block else None
        )
        # A Janitor run keeps what it was asked to review in the same column, so
        # its report can be checked after a manager restart.
        if "janitor" in order["config"]:
            wf_persisted = janitor.persisted_block(order["config"]["janitor"])
        attempt = await store.create_attempt(
            run_id,
            task=task,
            queue=queue,
            worker_id=worker_id,
            backend=provider_of(order["config"]["model"]) or backend,
            model=order["config"]["model"],
            base_ref=base_ref,
            ttl_seconds=cfg.cadences.lease_ttl_seconds,
            title=order["title"],
            body=order["body"],
            notes=order.get("notes"),
            required_mcps=list(required_mcps),
            repo=repo,
            validate_cmd=planned_validate or None,
            enhanced=bool(order.get("enhanced", False)),
            workflow=wf_persisted,
            kind=d_meta.get("kind") or None,
            schedule=(
                (d_meta.get("schedule") or None)
                if d_meta.get("kind") == RUN_KIND else None
            ),
        )
        if attempt is None:
            return None
        await _registry().set_busy(
            worker_id, task=task, queue=queue, run_id=run_id
        )
        await _emit(
            "lease_acquired", run_id=run_id, queue=queue, task=task,
            payload={"worker_id": worker_id, "lease_id": run_id},
        )
        await _emit(
            "run_started", run_id=run_id, queue=queue, task=task,
            payload={"title": order["title"], "worker_id": worker_id},
        )
        return order

    async def _dispatch_guards_ok(
        queue: str | None, task: str, repo: str | None, worker_id: str,
    ) -> bool:
        """The dispatch guards the poll path applies, factored so Phase-7
        chaining re-runs them (it bypasses ``worker_poll``): queue not paused,
        dedication honored for *this* worker, task not backed off, repo present.
        Capability matching is the caller's job (it holds the WorkerFilter)."""
        store = _store()
        label = queue_label(queue)
        if label in await store.queue_pauses():
            return False
        # Queue dedication: a dedicated queue's tasks only go to its bound
        # worker(s) — a chaining worker not in the owner set must not chain.
        owners = (await store.queue_dedication()).get(label)
        if owners and worker_id not in owners:
            return False
        if repo and not repos.repo_available(workspace, repo):
            return False
        if (queue, task) in {
            (_queue_from_label(b["queue"]), b["task"])
            for b in await store.tasks_backing_off()
        }:
            return False
        return True

    async def _maybe_chain(
        t: Transition, body: SubmitBody, queue: str | None, tasks_rel: str,
    ) -> dict[str, Any] | None:
        """Phase-7 chaining (spec §7.4). When a doc step advanced the cursor to
        a mid-workflow step, hand the submitting worker its next order in the
        submit response — but only if the worker's registered capabilities
        accept the next step's resolved model *and* every dispatch guard the
        chain bypasses still passes. Any miss returns ``None`` (normal polling
        picks the step up). Chaining chains the lease, never the context."""
        # Only a cursor-advancing doc transition carries a real next step.
        next_step = t.response.get("workflow_step")
        if not next_step or next_step == END:
            return None
        # Rebuild the candidate for this task off the freshly-advanced cursor;
        # it carries the next step's resolved model (or a workflow_error).
        resolver = make_resolver(
            app.state.workflows,
            planner_model=cfg.planner_model,
            default_model=cfg.default_model,
        )
        cands = build_candidates(
            tasks_root, queue, default_model=cfg.default_model,
            review_models=janitor.run_models(cfg), workflow_resolver=resolver,
        )
        cand = next((c for c in cands if c.task == body.task), None)
        if cand is None or cand.workflow_error is not None:
            return None
        # Capability match: the submitting worker's registered filter must
        # accept the next step's resolved model (affinity, not stickiness).
        snap = {w["id"]: w for w in await _registry().snapshot()}
        me = snap.get(body.worker_id)
        if me is None or me.get("status") == "offline":
            return None
        worker = WorkerFilter(
            worker_id=body.worker_id,
            queues=me.get("queues"),
            priorities=me.get("priorities"),
            models=me.get("models"),
            mcps=me.get("mcps"),
        )
        dedication = await _store().queue_dedication()
        if not worker.accepts(cand, dedication=dedication):
            return None
        # Re-run the guards the poll path applies (chaining bypasses poll).
        if not await _dispatch_guards_ok(queue, body.task, cand.repo, body.worker_id):
            return None
        return await _lease_and_build(
            queue, body.task, cand.repo, cand.required_mcps,
            worker_id=body.worker_id, backend=body.backend,
        )

    # ===================================================================== #
    # Worker API
    # ===================================================================== #

    async def _expire_lost_runs(
        body: CheckinBody, previous: dict[str, Any] | None,
    ) -> None:
        """A worker's lane checks in only when it has no run in hand (at process
        start, or after its loop failed), so a RUNNING attempt it still owns is
        lost. The worker's other lane may be busy, so its runs are left alone,
        unless this is a new process: then both lanes' runs are lost.
        Expire it now instead of waiting for the deadline. LANDING attempts are
        already submitted and belong to the land job."""
        old_pid = ((previous or {}).get("meta") or {}).get("pid")
        pid = (body.meta or {}).get("pid")
        same_process = old_pid is not None and old_pid == pid
        new_process = None not in (old_pid, pid) and old_pid != pid
        reason = (
            "the worker hit an error and dropped this run" if same_process
            else "the worker restarted before this run finished"
        )
        expired = False
        for attempt in await _store().live_attempts():
            if (
                attempt.get("worker_id") != body.worker_id
                or attempt.get("state") != AttemptState.RUNNING
                or not (new_process or in_lane(attempt.get("kind"), body.lane))
            ):
                continue
            t = on_deadline(
                AttemptRef(
                    id=attempt["id"],
                    queue=_queue_from_label(attempt.get("queue")),
                    task=attempt["task"],
                ),
                reason=reason,
            )
            event_ids = await _store().apply_transition(
                t, expected_status=AttemptState.RUNNING,
                expected_worker_id=body.worker_id,
            )
            if event_ids is None:
                continue
            expired = True
            for event_id, ev in zip(event_ids, t.events, strict=True):
                await _broadcast({
                    "id": event_id, "kind": ev.kind, "run_id": ev.run_id,
                    "queue": ev.queue, "task": ev.task,
                    "payload": dict(ev.payload or {}),
                })
        if expired:
            # Drop the lost run from the worker's row too.
            await _registry().set_idle(body.worker_id)

    @app.post("/api/worker/checkin", dependencies=[Depends(_require_secret)])
    async def worker_checkin(body: CheckinBody) -> JSONResponse:
        previous = await _store().get_worker(body.worker_id)
        worker = await _registry().checkin(
            body.worker_id,
            backend=body.backend,
            queues=body.queues,
            priorities=body.priorities,
            models=body.models,
            mcps=body.mcps,
            meta=body.meta,
        )
        await _expire_lost_runs(body, previous)
        await _emit("worker_registered", payload={"worker_id": body.worker_id})
        return JSONResponse(
            {
                "ok": True,
                "lanes": True,
                "worker": jsonable(worker),
                "cadences": {
                    "poll_seconds": cfg.cadences.poll_seconds,
                    "heartbeat_seconds": cfg.cadences.heartbeat_seconds,
                    "lease_ttl_seconds": cfg.cadences.lease_ttl_seconds,
                    "refresh_ms": cfg.cadences.refresh_ms,
                },
            }
        )

    @app.post("/api/worker/poll", dependencies=[Depends(_require_secret)])
    async def worker_poll(body: PollBody) -> JSONResponse:
        store = _store()
        # Phase 7: the poll hot path is pure reads — build candidates → pick →
        # lease → return. Lease reclaim, stale-worker reaping, and the
        # unroutable / repo-availability hold *writes* all moved to the
        # reconciler; a no-work poll performs zero store writes.

        # Build candidates across every queue from the canonical briefs in the
        # content store (each candidate already carries its resolved target repo).
        # Queues paused via the transport controls or locally backed-off by this
        # worker are excluded from dispatch.
        exclude = set(body.exclude_queues or [])
        # Environment-failure cooldowns: a worker that just env-failed in a
        # queue isn't offered that queue until the cooldown expires.
        exclude |= _cooldown_exclusions(app.state.worker_cooldowns, body.worker_id)
        queue_pauses = await store.queue_pauses()
        workflow_resolver = make_resolver(
            app.state.workflows,
            planner_model=cfg.planner_model,
            default_model=cfg.default_model,
        )
        candidates_by_queue = {
            q: build_candidates(
                tasks_root, q, default_model=cfg.default_model,
                review_models=janitor.run_models(cfg), workflow_resolver=workflow_resolver,
            )
            for q in _all_queues()
            if queue_label(q) not in queue_pauses and queue_label(q) not in exclude
        }

        # Manager-side queue dedication (queue label -> bound worker ids).
        dedication = await store.queue_dedication()

        # Quarantined/failed tasks are sourced from frontmatter (the single
        # source of truth). live_ordered_queue already skips them so they
        # won't appear in candidates, but we still need the sets for the
        # repo-check guard below and for Phase B retry.
        quarantined: set[tuple[str | None, str]] = set()
        failed: set[tuple[str | None, str]] = set()
        for q in _all_queues():
            tasks_rel = playlists_mod.tasks_rel(q)
            for row in frontmatter_held_tasks(tasks_root, tasks_rel):
                key = (_queue_from_label(row["queue"]), row["task"])
                if row["state"] == TaskHoldKind.QUARANTINED:
                    quarantined.add(key)
                elif row["state"] == TaskHoldKind.FAILED:
                    failed.add(key)

        # Dispatch exclusion for bad/absent repo references stays here (read
        # only — never hand out undispatchable work); the corresponding hold
        # writes and warnings are the reconciler's.
        repo_excluded: set[tuple[str | None, str]] = set()
        for cands in candidates_by_queue.values():
            for cand in cands:
                if cand.repo_error is not None or (
                    cand.repo and not repos.repo_available(workspace, cand.repo)
                ):
                    repo_excluded.add((cand.queue, cand.task))
                # A workflow authoring error (unknown definition/step, or an
                # unresolvable role) is an operator error: block the task with
                # the error as reason, exactly like a repo_error.
                elif cand.workflow_error is not None:
                    repo_excluded.add((cand.queue, cand.task))
                    with contextlib.suppress(Exception):
                        await store.set_task_state(
                            cand.queue, cand.task, TaskHoldKind.BLOCKED,
                            blocked_reason=cand.workflow_error,
                        )

        # CI gate: tasks whose monitored repo has a red main are held out of
        # dispatch on the same seam as unavailable repos. Only RED gates, so
        # CI latency never stalls a queue, and the CI-resolution task itself is
        # never excluded -- it is the thing that turns the repo green. Filtered
        # to repos at least one queue currently monitors, so a stale red row
        # left behind after monitoring was switched off never gates dispatch.
        ci_rows = await store.repo_ci()
        red = red_repos(tasks_root, _all_queues(), ci_rows)
        if red:
            for cands in candidates_by_queue.values():
                for cand in cands:
                    if cand.repo in red and not is_ci_fix_task(
                        tasks_root, cand, ci_rows
                    ):
                        repo_excluded.add((cand.queue, cand.task))

        active = await store.live_attempts()
        leased = {(_queue_from_label(le["queue"]), le["task"]) for le in active}
        blocked_rows = await store.list_blocked()
        blocked = {(_queue_from_label(b["queue"]), b["task"]) for b in blocked_rows}
        # The operator aborted these: not even the retry path may take them.
        aborted = {
            (_queue_from_label(b["queue"]), b["task"])
            for b in blocked_rows if b.get("blocked_reason") == ABORT_HOLD_REASON
        }
        # Never dispatch a paused (repo_unavailable), repo-blocked,
        # quarantined (re-execution loop), or failed task.
        blocked |= repo_excluded
        blocked |= quarantined
        blocked |= failed
        # Retry backoff (Phase 5): a task whose next_eligible_at hasn't
        # elapsed is not dispatchable — by any worker, on any path.
        backing_off = {
            (_queue_from_label(b["queue"]), b["task"])
            for b in await store.tasks_backing_off()
        }
        blocked |= backing_off

        # Phase B: once a queue has no active leases and no ready (non-failed)
        # candidate left, let its earliest failed/blocked-retryable task back
        # into dispatch -- one at a time, never two failed tasks concurrently.
        # Failed tasks come from frontmatter; blocked-retryable come from DB.
        # Each lane judges this by its own tasks: a queue with a frequent
        # schedule would otherwise never get to its retries.
        for q in list(candidates_by_queue):
            label = queue_label(q)
            if label in queue_pauses:
                continue
            if any(
                queue_label(le.get("queue")) == label
                and in_lane(le.get("kind"), body.lane)
                for le in active
            ):
                continue
            cands = [c for c in candidates_by_queue[q] if in_lane(c.kind, body.lane)]
            ready_exists = any((c.queue, c.task) not in blocked for c in cands)
            if ready_exists:
                continue
            tasks_rel = playlists_mod.tasks_rel(q)
            fm_failed = failed_tasks(tasks_root, tasks_rel)
            db_retryable = await store.retryable_tasks(q)
            # Backoff applies to the retry path too: a failed task isn't
            # retryable until its next_eligible_at elapses.
            retryable = [
                r for r in [*fm_failed, *db_retryable]
                if (q, r["task"]) not in backing_off | aborted
                and in_lane(task_meta(tasks_root, r["task"], q).get("kind"), body.lane)
            ]
            if not retryable:
                continue
            order_list = load_queue_config(tasks_root, tasks_rel).get("order") or []
            pick = failure_policy.pick_retry(retryable, order=order_list)
            if pick is not None:
                blocked.discard((q, pick))
                failed.discard((q, pick))

        worker = WorkerFilter(
            worker_id=body.worker_id,
            queues=body.queues,
            priorities=body.priorities,
            models=body.models,
            mcps=body.mcps,
            janitor=body.janitor,
            lane=body.lane,
        )
        chosen = pick_next(
            candidates_by_queue,
            worker=worker,
            leased=leased,
            blocked=blocked,
            state=(
                app.state.scheduled_sched_state if body.lane == SCHEDULED_LANE
                else app.state.sched_state
            ),
            dedication=dedication,
            requested={
                (_queue_from_label(label), task)
                for label, task in app.state.run_next.items()
            },
        )
        if chosen is None:
            return JSONResponse({"work": None, "lanes": True, "queue_pauses": dict(queue_pauses)}, status_code=200)

        order = await _lease_and_build(
            chosen.queue, chosen.task, chosen.repo, chosen.required_mcps,
            worker_id=body.worker_id, backend=body.backend,
        )
        if order is None:
            # Lost a race for this task; let the worker poll again shortly.
            return JSONResponse({"work": None, "lanes": True}, status_code=200)
        if app.state.run_next.get(chosen.label) == chosen.task:
            del app.state.run_next[chosen.label]
        return JSONResponse({"work": order, "lanes": True, "queue_pauses": dict(queue_pauses)})

    @app.post("/api/worker/heartbeat", dependencies=[Depends(_require_secret)])
    async def worker_heartbeat(body: HeartbeatBody) -> JSONResponse:
        await _registry().heartbeat(body.worker_id)
        if body.lease_id:
            await _store().heartbeat_attempt(body.lease_id, cfg.cadences.lease_ttl_seconds)
            # The manager never calls a worker, so this is how it hears that the
            # operator aborted its run. Per run: a worker can have one per lane.
            attempt = await _store().get_attempt(body.lease_id)
            if attempt is not None and attempt["state"] == AttemptState.ABORTED:
                return JSONResponse({"ok": True, "aborted": True})
        return JSONResponse({"ok": True})

    @app.post("/api/worker/runs/{run_id}/events", dependencies=[Depends(_require_secret)])
    async def worker_run_events(run_id: str, body: RunEventsBody) -> JSONResponse:
        store = _store()
        run = await store.get_attempt(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="unknown run")
        for ev in body.events:
            kind = ev.get("type", "task_log")
            await _emit(
                kind,
                run_id=run_id,
                queue=_queue_from_label(run.get("queue")),
                task=ev.get("task") or run.get("task"),
                payload=ev,
            )
            if kind == "task_status" and ev.get("phase"):
                await store.update_attempt(run_id, phase=ev["phase"])
        return JSONResponse({"ok": True})

    @app.post("/api/worker/runs/{run_id}/submit", dependencies=[Depends(_require_secret)])
    async def worker_submit(run_id: str, body: SubmitBody) -> JSONResponse:
        store = _store()
        run = await store.get_attempt(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="unknown run")
        queue = _queue_from_label(body.queue)
        # body.lease_id carries the attempt id (the work order hands the same
        # value out under both keys). Advisory fast-fail on the same predicate
        # the CAS below enforces, so a stale submit never reaches git work. The
        # *authoritative* fence is apply_transition's CAS — an attempt consumed
        # between this read and the apply still yields 409 with no writes.
        lease = await store.get_attempt(body.lease_id)
        if (
            lease is None
            or lease.get("state") != AttemptState.RUNNING
            or lease.get("worker_id") != body.worker_id
        ):
            raise HTTPException(status_code=409, detail=_STALE_SUBMIT)
        # The target repo the worker ran against is recorded on the attempt
        # (workspace-relative); landing materialises ``workspace / repo``.
        repo = run.get("repo")
        tasks_rel = playlists_mod.tasks_rel(queue)
        meta = task_meta(tasks_root, body.task, queue)
        # A task may force PR mode with `make_pr: true`; otherwise the manager's
        # configured landing_mode applies. make_pr never forces squash/push.
        effective_mode = LandingMode.PR if meta.get("make_pr") else cfg.landing_mode
        label = queue_label(queue)
        # The persisted counter replaces the run-history streak scan: the task
        # row carries attempts_without_progress *before* this outcome; the
        # transition's Progress op adds the current outcome itself.
        task_row = await store.get_task_state(queue, body.task)
        # Workflow step policy (§6.3): resolve routing from the attempt row's
        # persisted workflow block + this outcome's signal. ``None`` for a
        # non-workflow attempt keeps the classic transitions in charge.
        evergreen = task_is_evergreen(
            meta, body.task, resolve_config(workspace, tasks_root, tasks_rel)
        )
        workflow_step_policy = _build_workflow_step_policy(
            app.state.workflows, run.get("workflow"), meta, body.signal,
            evergreen=evergreen,
        )
        # Document size cap (spec §7.1): a doc step's document rides the submit
        # payload capped at 256 KB — over-cap coerces the outcome to a
        # WORKER_ERROR before it reaches the transition core (which then routes
        # it through the normal failure ladder, cursor unmoved).
        if (
            body.document is not None
            and len(body.document.encode("utf-8")) > _DOCUMENT_MAX_BYTES
        ):
            over = (
                f"doc step document exceeds {_DOCUMENT_MAX_BYTES} bytes "
                f"({len(body.document.encode('utf-8'))} bytes)"
            )
            body = _refused(body, over)
        # A Janitor run's report is checked against what the run was asked to do,
        # as stored on its attempt: the inventory may have changed since.
        sweep = janitor.attempt_block(run.get("workflow"))
        report: janitor.Report | None = None
        if sweep is not None and body.status is RunStatus.COMPLETED:
            try:
                report = janitor.check_report(body.janitor, sweep)
            except ValueError as exc:
                body = _refused(body, str(exc))
        # An undeclared signal is honored by nobody — trace it (spec §7.3
        # "logged and ignored"); ``route()`` already falls through to ``next``.
        if (
            workflow_step_policy is not None
            and body.signal
            and body.signal not in app.state.workflows[
                workflow_step_policy.workflow
            ].step(workflow_step_policy.step_id).signals
        ):
            _log.warning(
                "task %s step %s emitted undeclared signal %r — ignored",
                body.task, workflow_step_policy.step_id, body.signal,
            )
        policy = SubmitPolicy(
            retry=RetryPolicy(
                quarantine_after=cfg.quarantine_threshold,
                immediate_quarantine=body.quarantine,
                backoff=Backoff(base_seconds=cfg.retry_backoff_seconds),
            ),
            attempts_without_progress=(
                int(task_row["attempts_without_progress"]) if task_row else 0
            ),
            same_worktree_failures=await _same_worktree_failures(
                queue, run_id, body
            ),
            was_retry=_task_is_failed_in_frontmatter(queue, body.task),
            watch_armed=_failure_state(label).watch_armed,
            queue_paused=label in await store.queue_pauses(),
            split=bool(meta.get("split")),
            evergreen=evergreen,
            auto_resolve=cfg.auto_resolve,
            pr_mode=effective_mode is LandingMode.PR,
            no_change_ok=(
                meta.get("kind") == RUN_KIND and meta.get("no_change") != "failure"
            ),
            janitor=sweep is not None,
            workflow_step=workflow_step_policy,
        )
        ref = AttemptRef(id=run_id, queue=queue, task=body.task)

        async def _finish(
            t: Transition,
            *,
            set_idle: bool,
            expected: AttemptState = AttemptState.RUNNING,
        ) -> dict[str, Any] | None:
            """Apply the transition and run its post-commit side effects.

            The CAS (attempt still in ``expected`` state, still this worker's)
            is the authoritative fence: an attempt consumed while a queued land
            ran means the result is stale — return ``None``, write nothing.
            Content-store mutations (frontmatter flags, brief drop) route
            through the tasks-repo executor. ``set_idle`` is false on the
            deferred land path, where the worker went idle at enqueue time
            (that path expects LANDING — the state on_land_enqueued set).
            """
            event_ids = await store.apply_transition(
                t, expected_status=expected, expected_worker_id=body.worker_id
            )
            if event_ids is None:
                return None
            response = dict(t.response)
            for flag in t.effects.frontmatter:
                await _run_tasks_repo_job(_executors, tasks_repo, partial(
                    _set_frontmatter_flag_job,
                    queue, body.task, flag.key, flag.value,
                    reason_key=flag.reason_key, reason=flag.reason,
                ))
            # Workflow effects (§6.3–§6.5), applied post-commit on the same
            # tasks-repo executor lane as frontmatter flags. Order matters:
            # persist the doc-step artifact BEFORE advancing the cursor so a
            # crash between the two re-runs the step rather than skipping it.
            if t.effects.write_artifact is not None:
                art_name, art_text = t.effects.write_artifact
                await _run_tasks_repo_job(_executors, tasks_repo, partial(
                    _write_artifact_job, queue, body.task, art_name, art_text,
                ))
            if t.effects.workflow_reset:
                await _run_tasks_repo_job(_executors, tasks_repo, partial(
                    _workflow_reset_job, queue, body.task,
                ))
            elif t.effects.engine_meta is not None:
                await _run_tasks_repo_job(_executors, tasks_repo, partial(
                    _set_engine_meta_job, queue, body.task, t.effects.engine_meta,
                ))
            if t.effects.watch_armed is not None:
                _failure_state(label).watch_armed = t.effects.watch_armed
            if t.effects.pause_queue is not None:
                # Phase 7: pauses are durable — a manager restart no longer
                # silently unpauses a failure-tripped queue.
                await store.set_queue_pause(label, t.effects.pause_queue)
            if t.effects.worker_cooldown:
                app.state.worker_cooldowns[(body.worker_id, label)] = (
                    datetime.now(UTC) + timedelta(seconds=WORKER_COOLDOWN_SECONDS)
                )
            if t.effects.drop_brief:
                # Backstop the worker's queue removal: a landed regular task must
                # leave the content store (evergreen tasks keep their file).
                with contextlib.suppress(Exception):
                    await _run_tasks_repo_job(_executors, tasks_repo, partial(
                        drop_completed_task, tasks_root, body.task, tasks_rel,
                        queue=queue,
                    ))
            if set_idle:
                await _registry().set_idle(body.worker_id)
            for event_id, ev in zip(event_ids, t.events, strict=True):
                await _broadcast({
                    "id": event_id, "kind": ev.kind, "run_id": ev.run_id,
                    "queue": ev.queue, "task": ev.task, "payload": dict(ev.payload or {}),
                })
            if t.effects.start_resolve:
                # Auto-escalate: immediately spawn the out-of-process resolver
                # instead of waiting for an operator to click Resolve.
                started, _child, _err = await _start_resolve(
                    run_id, task=body.task, queue=queue, repo=repo, title=body.title,
                )
                response["resolving"] = started
                if not started and _child is None:
                    # Refused by the per-repo cap, not broken: the reconciler
                    # starts it once the running resolve is done.
                    app.state.deferred_resolves[(queue, body.task)] = {
                        "origin_run_id": run_id, "repo": repo, "title": body.title,
                    }
            return response

        async def _with_loc(result: LandOutcome) -> LandOutcome:
            """Annotate a landed outcome with its LOC delta (read-only git)."""
            if result.kind in LAND_SUCCESS_KINDS and result.sha:
                with contextlib.suppress(Exception):
                    return replace(result, loc=await asyncio.to_thread(
                        compute_code_loc, workspace / repo, result.sha
                    ))
            return result

        computed = on_submit(ref, body, policy)
        if isinstance(computed, Transition):
            # No git work (blocked/error/validation-failed/...): fully
            # synchronous, exactly as before.
            response = await _finish(computed, set_idle=True)
            if response is None:
                raise HTTPException(status_code=409, detail=_STALE_SUBMIT)
            # Phase 7 chaining (spec §7.4): a doc step that advanced the cursor
            # to a mid-workflow step hands the worker its next order in the
            # submit response — no re-poll — when the worker's capabilities
            # accept the next step's resolved model and the dispatch guards it
            # bypasses still pass. Any miss simply omits ``next_order`` and the
            # step reaches workers through normal polling.
            next_order = await _maybe_chain(
                computed, body, queue, tasks_rel,
            )
            if next_order is not None:
                response["next_order"] = next_order
            return JSONResponse(response)

        match computed:
            case GitPhase.HARVEST_SPLIT:
                # Decomposition run: harvest subtask briefs from the split
                # output dir and enqueue them, then retire the parent. A
                # content-store mutation -> the tasks-repo executor,
                # synchronous-wait (cheap, and the response reports `created`).
                # An evergreen workflow split retains its parent (the
                # ``workflow_reset`` effect clears it), so the harvest must not
                # drop the brief; every other split consumes the parent as today.
                retain_parent = (
                    policy.workflow_step is not None
                    and policy.workflow_step.evergreen
                )
                created = await asyncio.wrap_future(_executors.submit(
                    tasks_repo, partial(
                        harvest_split_output,
                        workspace, tasks_root, repo, body.task, meta,
                        queue=queue, tasks_rel=tasks_rel,
                        retain_parent=retain_parent,
                    ),
                ))
                t = (
                    on_workflow_split(ref, body, created, policy)
                    if policy.workflow_step is not None
                    else on_split_result(ref, body, created)
                )
            case GitPhase.RECORD_JANITOR:
                assert sweep is not None and report is not None
                loop = asyncio.get_running_loop()

                def still_owned() -> bool:
                    # Runs on the executor's thread; the store lives on the loop.
                    row = asyncio.run_coroutine_threadsafe(
                        store.get_attempt(run_id), loop
                    ).result(timeout=30)
                    return (
                        row is not None
                        and row.get("state") == AttemptState.RUNNING
                        and row.get("worker_id") == body.worker_id
                    )

                try:
                    recorded = await _run_tasks_repo_job(_executors, tasks_repo, partial(
                        _record_janitor_job, queue, body.task, run_id, sweep, report,
                        still_owned,
                    ))
                    if not recorded:
                        raise HTTPException(status_code=409, detail=_STALE_SUBMIT)
                    t = on_janitor_result(ref, body, policy)
                except (ValueError, OSError) as exc:
                    # The Janitor's files are damaged, cannot be written, or went
                    # with the playlist. Left to escape, the attempt would expire
                    # and run again without ever counting as a failure.
                    failed = on_submit(ref, _refused(body, str(exc)), policy)
                    assert isinstance(failed, Transition)
                    t = failed
            case GitPhase.ADOPT_CHECK:
                # Nothing landable: the cheap adopt-or-nothing detection (never
                # an origin sync or squash attempt). Its adopt path applies
                # remote policy (a push/PR) = target-repo mutation, so it runs
                # on the repo executor too — synchronous-wait, because it is
                # bounded (no integrate loop) and its response is consumed
                # inline.
                result = await asyncio.wrap_future(_executors.submit(
                    repo, partial(
                        adopt_or_nothing_locked,
                        workspace, repo, body.task, body.title,
                        queue=queue,
                        base_ref=lease.get("base_ref"),
                        landing_mode=effective_mode,
                        automerge=bool(meta.get("automerge", True)),
                        draft=bool(meta.get("draft", False)),
                    ),
                ))
                landed = await _with_loc(result)
                t = (
                    on_workflow_land(ref, body, landed, policy)
                    if policy.workflow_step is not None
                    else on_land_result(ref, body, landed, policy)
                )
            case GitPhase.LAND:
                # Async land (Phase 7): move the attempt to LANDING, enqueue
                # the serialized land job, and return immediately — heartbeats
                # and polls keep flowing while a slow land runs. Phase 8 made
                # entering LANDING a CAS from RUNNING (on_land_enqueued, which
                # also persists branch_ref/head_sha for restart re-enqueue) so
                # a stale submit can't enqueue a land. The result arrives as
                # the same on_land_result transition the synchronous path
                # applied, CAS-fenced (expected LANDING) against an attempt
                # consumed mid-land.
                enqueued = await store.apply_transition(
                    on_land_enqueued(
                        ref, branch_ref=body.branch_ref, head_sha=body.head_sha
                    ),
                    expected_status=AttemptState.RUNNING,
                    expected_worker_id=body.worker_id,
                )
                if enqueued is None:
                    raise HTTPException(status_code=409, detail=_STALE_SUBMIT)
                land_future = _executors.submit(repo, partial(
                    land_locked,
                    workspace, repo, body.task, body.title,
                    queue=queue,
                    base_ref=lease.get("base_ref"),
                    landing_mode=effective_mode,
                    automerge=bool(meta.get("automerge", True)),
                    draft=bool(meta.get("draft", False)),
                    branch_ref=body.branch_ref,
                    head_sha=body.head_sha,
                    rendezvous_remote=cfg.rendezvous_remote,
                    git_refresh_seconds=cfg.cadences.git_refresh_seconds,
                    throttle=_sync_throttle,
                    attempt_id=run_id,
                ))

                async def _complete_land() -> None:
                    try:
                        result = await asyncio.wrap_future(land_future)
                    except Exception as exc:
                        # A crashed land job maps to the same terminal shape an
                        # in-band pipeline error would produce; the branch is
                        # preserved for a resolve.
                        result = LandOutcome(
                            kind=LandKind.TRANSPORT_FAILED,
                            detail=f"land job crashed: {exc}",
                        )
                    else:
                        result = await _with_loc(result)
                    land_t = (
                        on_workflow_land(ref, body, result, policy)
                        if policy.workflow_step is not None
                        else on_land_result(ref, body, result, policy)
                    )
                    applied = await _finish(
                        land_t,
                        set_idle=False,
                        expected=AttemptState.LANDING,
                    )
                    if applied is None:
                        # The attempt was consumed (aborted) while the land
                        # job ran and the CAS refused the result. The git
                        # work may already be on origin — never let that vanish
                        # silently: leave an operator-visible trace on the run
                        # (task_log rides the existing wire kind).
                        line = (
                            "land result discarded: lease no longer live "
                            f"(kind={result.kind}, sha={result.sha or '-'})"
                        )
                        _log.warning("run %s %s/%s: %s",
                                     run_id, label, body.task, line)
                        with contextlib.suppress(Exception):
                            await _emit(
                                "task_log", run_id=run_id, queue=queue,
                                task=body.task,
                                payload={
                                    "line": line,
                                    "land_kind": str(result.kind),
                                    "sha": result.sha,
                                },
                            )

                # Completion runs on the event loop (never blocks the executor
                # thread — a land targeting the tasks repo itself would
                # otherwise self-deadlock on the content-store side effects).
                # The tracking set is the drain seam's second half.
                completion = asyncio.create_task(_complete_land())
                app.state.land_completions.add(completion)
                completion.add_done_callback(app.state.land_completions.discard)
                await _registry().set_idle(body.worker_id)
                return JSONResponse(
                    {"landed": None, "status": "landing", "queued": True}
                )
            case _:
                assert_never(computed)

        response = await _finish(t, set_idle=True)
        if response is None:
            raise HTTPException(status_code=409, detail=_STALE_SUBMIT)
        return JSONResponse(response)

    @app.post(
        "/api/worker/runs/{run_id}/resolve-result",
        dependencies=[Depends(_require_secret)],
    )
    async def worker_resolve_result(
        run_id: str, body: ResolveResultBody
    ) -> JSONResponse:
        """Record the outcome of an out-of-process resolve (see resolve_job).

        Phase 7: the resolver subprocess stops at the resolved squash SHA on
        its local main — push authority is the manager's. A push-mode resolve
        reports ``pushed: None`` and the origin push runs here, on the repo
        executor (the last cross-process integrate-lock consumer is gone).

        On a landed resolve: complete the resolve run, reflect the land onto the
        original run, clear the task overlay, and drop the brief (non-evergreen).
        Otherwise: re-block the task so it stays resolvable."""
        store = _store()
        queue = _queue_from_label(body.queue)
        # Fence (mirrors the submit fence): the origin run must still be waiting
        # on a resolve. If it already reached a terminal outcome by another route
        # (e.g. the task was re-leased and landed), this report is stale —
        # honoring it would double-land / wrongly re-block the task. 409, no
        # writes.
        if body.origin_run_id:
            origin = await store.get_attempt(body.origin_run_id)
            if origin is None or origin.get("state") not in ATTEMPT_RESOLVABLE_STATES:
                raise HTTPException(
                    status_code=409,
                    detail="stale resolve result: origin run is not resolvable",
                )
        telemetry = {
            "turns": body.turns,
            "input_tokens": body.input_tokens,
            "output_tokens": body.output_tokens,
            "cache_read_input_tokens": body.cache_read_input_tokens,
            "cache_creation_input_tokens": body.cache_creation_input_tokens,
            "usage": body.usage,
            "cost_usd": body.cost_usd,
            "billing": body.billing,
        }
        landed = bool(body.landed and body.status == RunStatus.COMPLETED)
        sha, remote_kind, pushed = body.sha, body.remote, body.pushed
        result_line = body.result_line
        failure_kind, failure_reason = body.failure_kind, body.failure_reason
        if (
            landed
            and sha
            and pushed is None
            and cfg.landing_mode is LandingMode.PUSH
            and cfg.rendezvous_remote
        ):
            run = await store.get_attempt(run_id)
            repo = (run or {}).get("repo")
            if repo:
                ok, info = await asyncio.wrap_future(_executors.submit(
                    repo, partial(
                        push_resolved_main_locked,
                        workspace, repo, cfg.rendezvous_remote, sha,
                        max_retries=cfg.max_push_retries,
                        throttle=_sync_throttle,
                        # The resolve child's id stamps the idempotency trailer
                        # on the replayed commit.
                        attempt_id=run_id,
                    ),
                ))
                if ok:
                    sha, remote_kind, pushed = info, "push", True
                else:
                    # Same terminal shape the subprocess used to report on its
                    # own push failure: the resolved commit stays on local main
                    # and the task re-blocks for another resolve.
                    landed = False
                    result_line = result_line or "resolve failed"
                    failure_kind = failure_kind or FailureKind.MERGE_CONFLICT
                    failure_reason = failure_reason or info
        if landed:
            # A landed resolve stores LANDED on both the child and the origin
            # (pre-Phase-8: status=completed + commit_sha — same "completed"
            # wire projection, now with the truthful landed state).
            await store.update_attempt(
                run_id,
                state=AttemptState.LANDED,
                result_line=result_line or "resolved: landed",
                commit_sha=sha,
                loc=body.loc,
                remote=remote_kind,
                pushed=pushed,
                **telemetry,
            )
            if body.origin_run_id:
                with contextlib.suppress(Exception):
                    await store.update_attempt(
                        body.origin_run_id,
                        state=AttemptState.LANDED,
                        result_line=result_line or "resolved",
                        commit_sha=sha,
                    )
            # A landed resolve is real progress — the retry counter resets.
            await store.clear_task_state(queue, body.task, reset_progress=True)
            tasks_rel = playlists_mod.tasks_rel(queue)
            meta = task_meta(tasks_root, body.task, queue)
            if not task_is_evergreen(
                meta, body.task, resolve_config(workspace, tasks_root, tasks_rel)
            ):
                with contextlib.suppress(Exception):
                    await asyncio.wrap_future(_executors.submit(tasks_repo, partial(
                        drop_completed_task, tasks_root, body.task, tasks_rel,
                        queue=queue,
                    )))
            await _emit(
                "task_result", run_id=run_id, queue=queue, task=body.task,
                payload={
                    "status": "completed", "commit_sha": sha,
                    "remote": remote_kind, "pushed": pushed,
                },
            )
            await _emit("queue_changed", queue=queue)
        else:
            # The stored state follows the failure kind (CONFLICT for merge
            # kinds — the default — FAILED otherwise), matching the fold the
            # migration applies to legacy error rows. The kind is stored as it
            # arrived on the wire, exactly as before.
            effective_kind = failure_kind or FailureKind.MERGE_CONFLICT
            state = (
                AttemptState.CONFLICT
                if effective_kind in MERGE_FAILURE_KINDS
                else AttemptState.FAILED
            )
            await store.update_attempt(
                run_id,
                state=state,
                result_line=result_line or "resolve failed",
                failure_kind=effective_kind,
                failure_reason=failure_reason,
                **telemetry,
            )
            reason = "needs resolve: " + (
                result_line or failure_reason or "resolve failed"
            )
            await store.set_task_state(
                queue, body.task, TaskHoldKind.BLOCKED, blocked_reason=reason,
            )
            await _emit(
                "task_blocked", queue=queue, task=body.task,
                payload={"reason": failure_kind or "merge_conflict"},
            )
            await _emit(
                "task_result", run_id=run_id, queue=queue, task=body.task,
                payload={"status": "error", "failure_kind": failure_kind},
            )
        app.state.resolves.pop(run_id, None)
        return JSONResponse({"ok": True})


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


async def _run_tasks_repo_job(
    executors: ExecutorPool, tasks_repo: str, fn: Callable[[], Any]
) -> Any:
    """Run a content-store mutation as a job on the tasks repo's executor —
    the tasks repo is a repo like any other target (Phase 7)."""
    return await asyncio.wrap_future(executors.submit(tasks_repo, fn))
