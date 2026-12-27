"""Schedule endpoints other than save. Creating, editing and converting go
through the task form's endpoints in :mod:`nightshift.manager.api_operator`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from nightshift import janitor, schedules
from nightshift import playlists as playlists_mod
from nightshift.git.executor import ExecutorPool
from nightshift.git.store import commit_tasks
from nightshift.lifecycle import AttemptState, TaskHoldKind
from nightshift.manager.scheduler import UNROUTABLE_REASON_PREFIXES, queue_label
from nightshift.manager.store import NightshiftStore
from nightshift.manager.wire import jsonable
from nightshift.task_files import delete_task


class SchedulePreview(BaseModel):
    schedule: str
    timezone: str


class ScheduleResume(BaseModel):
    delete_failed_run: bool = False


@dataclass(frozen=True)
class ScheduleOps:
    """What the Janitor's endpoints share with these."""

    # (queue, commit message, job(tasks_rel)) -> the job's result
    write: Callable[[str | None, str, Callable[[str], Any]], Awaitable[Any]]
    # (queue, schedule, delete its failed run?, commit message, job, check=)
    # -> refusal
    reopen: Callable[..., Awaitable[JSONResponse | None]]
    # (queue, schedule, open runs) -> the schedule as the UI shows it
    view: Callable[..., Awaitable[dict[str, Any]]]
    # (queue, schedule, prefix) lets go of an open run whose hold starts so
    release: Callable[[str | None, str, str], Awaitable[None]]


def _not_reserved(schedule_id: str) -> None:
    """Refuse the reviewers here, so their limits and settings cannot be bypassed."""
    try:
        schedules.refuse_reserved(schedule_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def rule_view(rule: schedules.Rule) -> dict[str, Any]:
    """A parsed rule as the fields of the form's Repeat control."""
    if rule.every is not None:
        minutes = int(rule.every.total_seconds() // 60)
        for unit, size in (("d", 1440), ("h", 60), ("m", 1)):
            if minutes % size == 0:
                return {"mode": "every", "count": minutes // size, "unit": unit}
    assert rule.at is not None
    return {
        "mode": "at",
        "time": rule.at.strftime("%H:%M"),
        "days": [schedules.DAYS[i] for i in sorted(rule.days)],
        "month_day": rule.month_day,
    }


async def run_failed(
    store: NightshiftStore, queue: str | None, schedule_id: str,
    run: schedules.OpenRun,
) -> bool:
    """Did an attempt leave ``run`` failed, quarantined or blocked? A block the
    manager set because nothing can run the task yet is waiting, not failure:
    either its reason says so, or no attempt has finished.

    The store is asked for queue ``""``, its key for main: ``None`` there means
    every queue, which would mix in same-named schedules."""
    if run.failed:
        return True
    row = await store.get_task_state(queue, run.task) or {}
    if row.get("state") != TaskHoldKind.BLOCKED:
        return False
    if (row.get("blocked_reason") or "").startswith(UNROUTABLE_REASON_PREFIXES):
        return False
    attempts = await store.list_attempts(
        queue=queue or "", schedule=schedule_id, limit=20
    )
    return any(
        a["task"] == run.task
        and a["state"] not in (AttemptState.RUNNING, AttemptState.LANDING)
        for a in attempts
    )


def register_schedules_api(
    app: FastAPI,
    *,
    tasks_root: Path,
    tasks_repo: str,
    _store: Callable[[], NightshiftStore],
    _emit: Callable[..., Awaitable[None]],
    _executors: ExecutorPool,
    _resolve_queue: Callable[[str | None], str | None],
) -> ScheduleOps:
    async def _write(queue: str | None, message: str, job: Callable[[str], Any]) -> Any:
        """Run ``job(tasks_rel)`` and its commit as one tasks-repo job."""
        tasks_rel = playlists_mod.tasks_rel(queue)

        def work() -> Any:
            result = job(tasks_rel)
            commit_tasks(tasks_root, message, pathspecs=(tasks_rel,))
            return result

        result = await asyncio.wrap_future(_executors.submit(tasks_repo, work))
        await _emit("queue_changed", queue=queue)
        return result

    async def _is_live(queue: str | None, run: schedules.OpenRun) -> bool:
        return any(
            a["task"] == run.task and (a.get("queue") or "main") == queue_label(queue)
            for a in await _store().live_attempts()
        )

    async def _waiting(queue: str | None, run: schedules.OpenRun) -> str:
        store = _store()
        if await _is_live(queue, run):
            return "running"
        if run.disabled:
            return "the run is disabled"
        row = await store.get_task_state(queue, run.task) or {}
        if row.get("state") == TaskHoldKind.CI_RED:
            return "CI is red"
        if row.get("state") == TaskHoldKind.REPO_UNAVAILABLE:
            return "the repo is not available"
        if row.get("state") == TaskHoldKind.BLOCKED:
            return str(row.get("blocked_reason") or "blocked")
        if queue_label(queue) in await store.queue_pauses():
            return "the playlist is paused"
        return "a worker"

    async def _view(
        queue: str | None, item: schedules.Schedule,
        runs: dict[str, schedules.OpenRun],
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        run = runs.get(item.id)
        past = await _store().list_attempts(
            queue=queue or "", schedule=item.id, limit=10
        )
        failed = run is not None and await run_failed(_store(), queue, item.id, run)
        return {
            "id": item.id,
            "title": item.title,
            "schedule": item.rule_text,
            "timezone": item.timezone,
            "rule": None if item.error else rule_view(schedules.parse_rule(item.rule_text)),
            "no_change": item.no_change,
            "active": item.active,
            "paused_reason": item.paused_reason,
            "paused_by": item.paused_by,
            "error": item.error,
            "next": [schedules.stamp(s) for s in item.upcoming(now)],
            "held": (
                janitor.limit_reason(
                    tasks_root, playlists_mod.tasks_rel(queue), janitor.REVIEWERS[item.id]
                )
                if item.id in janitor.REVIEWERS and run is None else None
            ),
            "clock_ahead": item.last_slot is not None and item.last_slot > now,
            "playlist_disabled": playlists_mod.is_disabled(tasks_root, queue),
            "open_run": None if run is None else {
                "task": run.task,
                "failed": failed,
                "waiting": None if failed else await _waiting(queue, run),
            },
            "runs": [
                jsonable({
                    "id": a["id"], "task": a["task"], "state": a["state"],
                    "result_line": a.get("result_line"),
                    "finished_at": a.get("finished_at"),
                })
                for a in past
            ],
        }

    async def _reopen(
        queue: str | None, schedule_id: str, delete_failed_run: bool,
        message: str, job: Callable[[str], Any],
        check: Callable[[str], Any] = lambda _rel: None,
    ) -> JSONResponse | None:
        """Run ``job``, which makes the schedule active again. A failed run in
        the way is deleted in the same commit if the operator said so; otherwise
        this returns the refusal that asks them. ``check`` raises if ``job``
        would fail: here, so its question comes first, and again in the job,
        because the failed run must not be deleted for nothing."""
        check(playlists_mod.tasks_rel(queue))
        run = schedules.open_runs(
            tasks_root, playlists_mod.tasks_rel(queue)
        ).get(schedule_id)
        if run is None or not await run_failed(_store(), queue, schedule_id, run):
            await _write(queue, message, job)
            return None
        if not delete_failed_run:
            return JSONResponse(
                {"error": "its last run is still failed", "failed_run": run.task},
                status_code=409,
            )
        # The failed flag stays on the brief during a retry, so check for one
        # before deleting the brief from under its worker.
        if await _is_live(queue, run):
            return JSONResponse(
                {"error": "its failed run is being retried; stop it or wait"},
                status_code=409,
            )

        def work(tasks_rel: str) -> None:
            check(tasks_rel)
            delete_task(tasks_root, run.task, tasks_rel)
            job(tasks_rel)

        await _write(queue, message, work)
        await _store().clear_task_state(queue, run.task, reset_progress=True)
        return None

    async def _release(queue: str | None, schedule_id: str, prefix: str) -> None:
        run = schedules.open_runs(
            tasks_root, playlists_mod.tasks_rel(queue)
        ).get(schedule_id)
        row = await _store().get_task_state(queue, run.task) if run else None
        if (
            run and row and row.get("state") == TaskHoldKind.BLOCKED
            and (row.get("blocked_reason") or "").startswith(prefix)
        ):
            await _store().clear_task_state(queue, run.task, reset_progress=True)

    def _missing() -> JSONResponse:
        return JSONResponse({"error": "schedule not found"}, status_code=404)

    @app.get("/api/schedules")
    async def get_schedules(queue: str | None = None) -> JSONResponse:
        target = _resolve_queue(queue)
        tasks_rel = playlists_mod.tasks_rel(target)
        runs = schedules.open_runs(tasks_root, tasks_rel)
        return JSONResponse([
            await _view(target, item, runs)
            for item in schedules.list_schedules(tasks_root, tasks_rel)
        ])

    @app.post("/api/schedules/preview")
    async def preview_schedule(body: SchedulePreview) -> JSONResponse:
        now = datetime.now(UTC)
        try:
            slots = schedules.next_slots(
                schedules.parse_rule(body.schedule),
                schedules.parse_timezone(body.timezone), now, now,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"next": [schedules.stamp(s) for s in slots]})

    @app.get("/api/schedules/{schedule_id}")
    async def get_schedule(schedule_id: str, queue: str | None = None) -> JSONResponse:
        target = _resolve_queue(queue)
        tasks_rel = playlists_mod.tasks_rel(target)
        try:
            item = schedules.read_schedule(tasks_root, tasks_rel, schedule_id)
            brief = schedules.schedule_brief(tasks_root, tasks_rel, schedule_id)
        except FileNotFoundError:
            return _missing()
        view = await _view(
            target, item, schedules.open_runs(tasks_root, tasks_rel)
        )
        # ``task`` is null because no such task exists; ``disabled`` drives the
        # form's status control, where it reads Paused.
        return JSONResponse(
            {**brief, "task": None, "disabled": not item.active, "timing": view}
        )

    @app.delete("/api/schedules/{schedule_id}", dependencies=[Depends(_not_reserved)])
    async def delete_schedule(
        schedule_id: str, queue: str | None = None
    ) -> JSONResponse:
        try:
            await _write(
                _resolve_queue(queue), f"nightshift: delete schedule {schedule_id}",
                lambda rel: schedules.delete_schedule(tasks_root, rel, schedule_id),
            )
        except FileNotFoundError:
            return _missing()
        return JSONResponse({"deleted": True})

    @app.post("/api/schedules/{schedule_id}/pause", dependencies=[Depends(_not_reserved)])
    async def pause_schedule(
        schedule_id: str, queue: str | None = None
    ) -> JSONResponse:
        try:
            await _write(
                _resolve_queue(queue), f"nightshift: pause schedule {schedule_id}",
                lambda rel: schedules.pause(tasks_root, rel, schedule_id),
            )
        except FileNotFoundError:
            return _missing()
        return JSONResponse({"active": False})

    @app.post("/api/schedules/{schedule_id}/resume", dependencies=[Depends(_not_reserved)])
    async def resume_schedule(
        schedule_id: str, body: ScheduleResume | None = None,
        queue: str | None = None,
    ) -> JSONResponse:
        try:
            refused = await _reopen(
                _resolve_queue(queue), schedule_id,
                bool(body and body.delete_failed_run),
                f"nightshift: resume schedule {schedule_id}",
                lambda rel: schedules.resume(tasks_root, rel, schedule_id),
            )
        except FileNotFoundError:
            return _missing()
        return refused or JSONResponse({"active": True})

    @app.post("/api/schedules/{schedule_id}/run", dependencies=[Depends(_not_reserved)])
    async def run_schedule(
        schedule_id: str, queue: str | None = None
    ) -> JSONResponse:
        now = datetime.now(UTC)
        try:
            task = await _write(
                _resolve_queue(queue), f"nightshift: run schedule {schedule_id} now",
                lambda rel: schedules.run_now(tasks_root, rel, schedule_id, now),
            )
        except FileNotFoundError:
            return _missing()
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse({"task": task})

    @app.post("/api/schedules/{schedule_id}/reset-position", dependencies=[Depends(_not_reserved)])
    async def reset_position(
        schedule_id: str, queue: str | None = None
    ) -> JSONResponse:
        now = datetime.now(UTC)
        try:
            await _write(
                _resolve_queue(queue),
                f"nightshift: reset schedule position {schedule_id}",
                lambda rel: schedules.reset_position(tasks_root, rel, schedule_id, now),
            )
        except FileNotFoundError:
            return _missing()
        return JSONResponse({"reset": True})

    return ScheduleOps(write=_write, reopen=_reopen, view=_view, release=_release)
