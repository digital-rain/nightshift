"""The Janitor's endpoints: its settings and inventory, and the findings that
wait for the operator. The files and rules are in :mod:`nightshift.janitor`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from nightshift import janitor, repos, schedules
from nightshift import playlists as playlists_mod
from nightshift.manager.api_schedules import ScheduleOps, rule_view


class JanitorUpdate(BaseModel):
    """Only the fields sent are changed."""

    on: bool | None = None
    schedule: str | None = None
    timezone: str | None = None
    areas_per_run: int | None = None
    max_findings: int | None = None
    max_thermo: int | None = None
    thermo: bool | None = None
    max_cleanup: int | None = None
    cleanup: bool | None = None
    max_open: int | None = None
    auto_promote: bool | None = None
    finding_priority: int | None = None
    instructions: str | None = None
    # Answers to what turning it on may ask.
    new_inventory: bool | None = None
    delete_failed_run: bool = False


class JanitorResume(BaseModel):
    delete_failed_run: bool = False


class InventoryUpdate(BaseModel):
    # Each {kind, name, note?, disabled?, was?: {kind, name}}; ``was`` is the row
    # edited.
    rows: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []


class FindingNames(BaseModel):
    names: list[str]


class FindingPromotion(FindingNames):
    before: str | None = None


class FindingUpdate(BaseModel):
    """Only the fields sent are changed."""

    title: str | None = None
    body: str | None = None
    needs_decision: bool | None = None
    # Answer the brief's question with what it recommends.
    accept_decision: bool = False


_NOT_SETTINGS = {"on", "schedule", "timezone", "new_inventory", "delete_failed_run"}


def register_janitor_api(
    app: FastAPI,
    *,
    workspace: Path,
    tasks_root: Path,
    _resolve_queue: Callable[[str | None], str | None],
    _queue_exists: Callable[[str | None], bool],
    _queue_repo: Callable[[str | None], str | None],
    _schedules: ScheduleOps,
) -> None:
    @app.exception_handler(janitor.DamagedFile)
    async def damaged_file(_request: Request, exc: janitor.DamagedFile) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=409)

    def _error(message: str, status: int = 400, **more: Any) -> JSONResponse:
        return JSONResponse({"error": message, **more}, status_code=status)

    def _unavailable(queue: str | None) -> str | None:
        """Why the Janitor cannot be on in this playlist, or None."""
        repo = _queue_repo(queue)
        if not repo:
            return "This playlist has no repository. Choose one first."
        if not repos.repo_available(workspace, repo):
            return f"The repository {repo} is not available on the manager."
        return None

    async def _timing(queue: str | None) -> dict[str, Any] | None:
        rel = playlists_mod.tasks_rel(queue)
        try:
            item = schedules.read_schedule(tasks_root, rel, janitor.JANITOR_ID)
        except FileNotFoundError:
            return None
        return await _schedules.view(queue, item, schedules.open_runs(tasks_root, rel))

    def _is_on(timing: dict[str, Any] | None) -> bool:
        """A pause after a failure leaves the switch on."""
        return timing is not None and (
            timing["active"] or timing["paused_reason"] != schedules.BY_OPERATOR
        )

    async def _state(queue: str | None) -> dict[str, Any]:
        rel = playlists_mod.tasks_rel(queue)
        timing = await _timing(queue)
        settings = janitor.read_settings(tasks_root, rel)
        inventory = janitor.inventory(tasks_root, rel)
        rule_text = timing["schedule"] if timing else janitor.DEFAULT_RULE
        pace = None
        if not (timing and timing["error"]):
            daily = janitor.runs_per_day(schedules.parse_rule(rule_text))
            runs = -(-len(janitor.enabled_rows(inventory["rows"])) // settings.areas_per_run)
            pace = {"runs_per_day": daily, "days": runs / daily}
        return {
            "on": _is_on(timing),
            "unavailable": _unavailable(queue),
            "repo": _queue_repo(queue),
            "timing": timing or {
                "schedule": rule_text,
                "timezone": janitor.host_timezone(),
                "rule": rule_view(schedules.parse_rule(rule_text)),
            },
            "settings": asdict(settings),
            "limits": {k: list(v[1:]) for k, v in janitor.LIMITS.items()},
            "inventory": inventory,
            "pace": pace,
            "open": janitor.open_work(tasks_root, rel),
            "removed": janitor.removed_count(tasks_root, rel),
            "last_run": janitor.last_run(tasks_root, rel),
        }

    def _missing_queue() -> JSONResponse:
        return _error("queue not found", 404)

    @app.get("/api/janitor")
    async def get_janitor(queue: str | None = None) -> JSONResponse:
        target = _resolve_queue(queue)
        if not _queue_exists(target):
            return _missing_queue()
        return JSONResponse(await _state(target))

    @app.put("/api/janitor")
    async def put_janitor(body: JanitorUpdate, queue: str | None = None) -> JSONResponse:
        target = _resolve_queue(queue)
        if not _queue_exists(target):
            return _missing_queue()
        sent = body.model_dump(exclude_unset=True)
        changes = {k: v for k, v in sent.items() if k not in _NOT_SETTINGS}

        # The repo is read in the job too: it may have just been changed.
        def options() -> dict[str, Any]:
            return {
                "on": body.on, "repo": _queue_repo(target),
                "schedule": body.schedule, "timezone": body.timezone,
                "new_inventory": body.new_inventory,
            }

        def check(tasks_rel: str) -> None:
            if reason := _unavailable(target):
                raise ValueError(reason)
            janitor.check_save(tasks_root, tasks_rel, changes, **options())

        def job(tasks_rel: str) -> None:
            if body.on:
                check(tasks_rel)
            janitor.save_settings(
                tasks_root, tasks_rel, changes, now=datetime.now(UTC), **options()
            )

        message = "nightshift: janitor settings"
        try:
            if body.on:
                refused = await _schedules.reopen(
                    target, janitor.JANITOR_ID, body.delete_failed_run, message,
                    job, check=check,
                )
                if refused is not None:
                    return refused
                # A run that waited for this answer can go now, whichever repo
                # the playlist had when it was held.
                for held in (janitor.OtherRepo, janitor.AllDisabled):
                    await _schedules.release(target, janitor.JANITOR_ID, held.PREFIX)
            else:
                await _schedules.write(target, message, job)
        except janitor.DamagedFile:
            raise
        except janitor.OtherRepo as exc:
            return _error(str(exc), 409, inventory_repo=exc.held)
        except ValueError as exc:
            return _error(str(exc))
        return JSONResponse(await _state(target))

    @app.post("/api/janitor/run")
    async def run_janitor(queue: str | None = None) -> JSONResponse:
        target = _resolve_queue(queue)
        if reason := _unavailable(target):
            return _error(reason)
        try:
            task = await _schedules.write(
                target, "nightshift: run the janitor now",
                lambda rel: janitor.run_now(
                    tasks_root, rel, datetime.now(UTC), repo=_queue_repo(target)
                ),
            )
        except FileNotFoundError:
            return _error("the Janitor is not set up here", 404)
        except janitor.OtherRepo as exc:
            return _error(f"{exc}. Turn the Janitor on to choose what to do with it.", 409)
        except ValueError as exc:
            return _error(str(exc), 409)
        return JSONResponse({"task": task})

    @app.post("/api/janitor/discover")
    async def discover(
        body: JanitorResume | None = None, queue: str | None = None
    ) -> JSONResponse:
        """Queue a survey that adds to the inventory, also while it is off."""
        target = _resolve_queue(queue)
        if not _queue_exists(target):
            return _missing_queue()

        def check(tasks_rel: str) -> None:
            if reason := _unavailable(target):
                raise ValueError(reason)
            janitor.check_repo(tasks_root, tasks_rel, _queue_repo(target))

        def job(tasks_rel: str) -> None:
            check(tasks_rel)
            repo = _queue_repo(target)
            assert repo is not None  # _unavailable
            janitor.discover(tasks_root, tasks_rel, datetime.now(UTC), repo=repo)
            item = schedules.read_schedule(tasks_root, tasks_rel, janitor.JANITOR_ID)
            if item.paused_reason == schedules.BY_FAILURE:
                # The failed run was just deleted, so nothing else would lift it.
                schedules.resume(tasks_root, tasks_rel, janitor.JANITOR_ID)

        try:
            refused = await _schedules.reopen(
                target, janitor.JANITOR_ID, bool(body and body.delete_failed_run),
                "nightshift: discover what the janitor should review", job, check=check,
            )
        except janitor.DamagedFile:
            raise
        except janitor.OtherRepo as exc:
            return _error(f"{exc}. Turn the Janitor on to choose what to do with it.", 409)
        except ValueError as exc:
            return _error(str(exc), 409)
        return refused or JSONResponse(await _state(target))

    @app.post("/api/janitor/resume")
    async def resume_janitor(
        body: JanitorResume | None = None, queue: str | None = None
    ) -> JSONResponse:
        """Lift a pause after a failure. Turning on is the switch's job, because
        that asks about the inventory."""
        target = _resolve_queue(queue)

        def check(tasks_rel: str) -> None:
            item = schedules.read_schedule(tasks_root, tasks_rel, janitor.JANITOR_ID)
            if item.paused_reason == schedules.BY_OPERATOR:
                raise ValueError("the Janitor is off")

        def job(tasks_rel: str) -> None:
            check(tasks_rel)
            schedules.resume(tasks_root, tasks_rel, janitor.JANITOR_ID)

        try:
            refused = await _schedules.reopen(
                target, janitor.JANITOR_ID, bool(body and body.delete_failed_run),
                "nightshift: resume the janitor", job, check=check,
            )
        except FileNotFoundError:
            return _error("the Janitor is not set up here", 404)
        except ValueError as exc:
            return _error(str(exc), 409)
        return refused or JSONResponse(await _state(target))

    @app.put("/api/janitor/inventory")
    async def put_inventory(
        body: InventoryUpdate, queue: str | None = None
    ) -> JSONResponse:
        target = _resolve_queue(queue)
        if not _queue_exists(target):
            return _missing_queue()
        try:
            await _schedules.write(
                target, "nightshift: edit the janitor inventory",
                lambda rel: janitor.edit_inventory(
                    tasks_root, rel, rows=body.rows, removed=body.removed
                ),
            )
            # A run that waited for a row to review; held again if there is none.
            await _schedules.release(
                target, janitor.JANITOR_ID, janitor.AllDisabled.PREFIX
            )
        except ValueError as exc:
            return _error(str(exc))
        return JSONResponse(await _state(target))

    @app.delete("/api/janitor/removed")
    async def forget_removed(queue: str | None = None) -> JSONResponse:
        target = _resolve_queue(queue)
        if not _queue_exists(target):
            return _missing_queue()
        await _schedules.write(
            target, "nightshift: forget removed findings",
            lambda rel: janitor.forget_removed(tasks_root, rel),
        )
        return JSONResponse(await _state(target))

    @app.get("/api/findings")
    async def get_findings(queue: str | None = None) -> JSONResponse:
        """The findings, and what the section says when there are none."""
        target = _resolve_queue(queue)
        if not _queue_exists(target):
            return _missing_queue()
        rel = playlists_mod.tasks_rel(target)
        timing = await _timing(target)
        return JSONResponse({
            "findings": janitor.findings(tasks_root, rel),
            "on": _is_on(timing),
            "timing": timing,
            "auto_promote": janitor.read_settings(tasks_root, rel).auto_promote,
            "last_run": janitor.last_run(tasks_root, rel),
        })

    @app.put("/api/findings/order")
    async def order_findings(
        body: FindingNames, queue: str | None = None
    ) -> JSONResponse:
        target = _resolve_queue(queue)
        if not _queue_exists(target):
            return _missing_queue()
        await _schedules.write(
            target, "nightshift: reorder findings",
            lambda rel: janitor.reorder_findings(tasks_root, rel, body.names),
        )
        return JSONResponse({"ok": True})

    @app.post("/api/findings/promote")
    async def promote_findings(
        body: FindingPromotion, queue: str | None = None
    ) -> JSONResponse:
        try:
            tasks = await _schedules.write(
                _resolve_queue(queue),
                f"nightshift: promote {len(body.names)} finding(s)",
                lambda rel: janitor.promote(
                    tasks_root, rel, body.names, before=body.before
                ),
            )
        except ValueError as exc:
            return _error(str(exc), 409)
        return JSONResponse({"tasks": tasks})

    @app.post("/api/findings/accept-and-promote")
    async def accept_and_promote_findings(
        body: FindingNames, queue: str | None = None
    ) -> JSONResponse:
        tasks = await _schedules.write(
            _resolve_queue(queue),
            f"nightshift: accept and promote {len(body.names)} finding(s)",
            lambda rel: janitor.accept_and_promote(tasks_root, rel, body.names),
        )
        return JSONResponse({"tasks": tasks})

    @app.post("/api/findings/remove")
    async def remove_findings(
        body: FindingNames, queue: str | None = None
    ) -> JSONResponse:
        removed = await _schedules.write(
            _resolve_queue(queue), f"nightshift: remove {len(body.names)} finding(s)",
            lambda rel: janitor.remove(
                tasks_root, rel, body.names, now=datetime.now(UTC)
            ),
        )
        return JSONResponse({"removed": removed})

    @app.get("/api/findings/{name}")
    async def get_finding(name: str, queue: str | None = None) -> JSONResponse:
        rel = playlists_mod.tasks_rel(_resolve_queue(queue))
        try:
            return JSONResponse(janitor.read_finding(tasks_root, rel, name))
        except FileNotFoundError:
            return _error("finding not found", 404)

    @app.put("/api/findings/{name}")
    async def put_finding(
        name: str, body: FindingUpdate, queue: str | None = None
    ) -> JSONResponse:
        if body.title is not None and not body.title.strip():
            return _error("a finding needs a title")
        try:
            await _schedules.write(
                _resolve_queue(queue), f"nightshift: edit finding {name}",
                lambda rel: janitor.edit_finding(
                    tasks_root, rel, name, **body.model_dump()
                ),
            )
        except FileNotFoundError:
            return _error("finding not found", 404)
        except ValueError as exc:
            return _error(str(exc), 409)
        return JSONResponse({"name": name})
