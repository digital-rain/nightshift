"""Schedules through the reconciler: firing, pausing and re-activating."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path

from _schedules import (
    FORM,
    ID,
    Clock,
    add,
    client_for,
    finish,
    queue,
    tasks_log,
    tick,
    view,
)
from _workspace import build_workspace
from nightshift import schedules
from nightshift.manager.store_sqlite import SqliteStore


def test_a_due_schedule_queues_one_committed_run(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={"backlog": "x"}), Clock()
    with client_for(workspace, clock) as client:
        add(client)
        tick(client)
        assert queue(client) == ["backlog"]
        clock.forward(minutes=61)
        tick(client)
        tick(client)
        run, backlog = queue(client)
        assert run.startswith(f"{ID}-") and backlog == "backlog"
        assert client.get("/api/queue?queue=").json()[0]["schedule"] == ID
        assert tasks_log(workspace) == ""


def test_five_slots_missed_while_paused_give_one_run(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client)
        client.post(f"/api/schedules/{ID}/pause?queue=")
        clock.forward(hours=5, minutes=1)
        tick(client)
        assert queue(client) == []
        client.post(f"/api/schedules/{ID}/resume?queue=")
        tick(client)
        assert len(queue(client)) == 1


def test_five_slots_missed_while_stopped_give_one_run(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client)
    clock.forward(hours=5, minutes=1)
    with client_for(workspace, clock) as client:  # a new, empty store
        assert len(queue(client)) == 1
        tick(client)
        assert len(queue(client)) == 1


def test_a_run_that_changes_nothing_succeeds_every_time(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client)
        for _ in range(3):
            clock.forward(hours=1, minutes=1)
            tick(client)
            finish(client)
            assert queue(client) == []
        item = view(client)
        assert item["active"] is True
        assert [r["state"] for r in item["runs"]] == ["no_change"] * 3


def test_no_change_can_be_a_failure(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client, no_change="failure")
        clock.forward(minutes=61)
        tick(client)
        finish(client)
        tick(client)
        assert view(client)["paused_reason"] == schedules.BY_FAILURE


def test_a_failed_run_pauses_and_its_retry_reactivates(tmp_path: Path) -> None:
    workspace, clock, store = build_workspace(tmp_path, tasks={}), Clock(), SqliteStore()
    with client_for(workspace, clock, store) as client:
        add(client)
        clock.forward(minutes=61)
        tick(client)
        task = finish(client, status="error")
        tick(client)
        item = view(client)
        assert (item["active"], item["paused_by"]) == (False, task)
        assert item["open_run"] == {"task": task, "failed": True, "waiting": None}

        refused = client.post(f"/api/schedules/{ID}/resume?queue=")
        assert (refused.status_code, refused.json()["failed_run"]) == (409, task)

        asyncio.run(store.clear_task_backoff(None, task))
        assert finish(client) == task  # Nightshift's automatic retry
        assert view(client)["active"] is True
        assert tasks_log(workspace) == ""


def test_a_failed_run_being_retried_cannot_be_deleted(tmp_path: Path) -> None:
    workspace, clock, store = build_workspace(tmp_path, tasks={}), Clock(), SqliteStore()
    who = {"worker_id": "w1", "backend": "claude-code"}
    with client_for(workspace, clock, store) as client:
        add(client)
        clock.forward(minutes=61)
        tick(client)
        task = finish(client, status="error")
        tick(client)
        asyncio.run(store.clear_task_backoff(None, task))
        assert client.post("/api/worker/poll", json=who).json()["work"]
        r = client.post(
            f"/api/schedules/{ID}/resume?queue=", json={"delete_failed_run": True}
        )
        assert r.status_code == 409, view(client)
        assert queue(client) == [task]


def test_reactivating_can_delete_the_failed_run(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client)
        clock.forward(minutes=61)
        tick(client)
        finish(client, status="error")
        tick(client)
        r = client.post(
            f"/api/schedules/{ID}/resume?queue=", json={"delete_failed_run": True}
        )
        assert r.status_code == 200
        assert view(client)["active"] is True and queue(client) == []


def test_waiting_for_a_worker_does_not_pause(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client, model="nobody/has-this")
        client.post(
            "/api/worker/checkin",
            json={"worker_id": "w1", "backend": "claude-code", "models": ["a/b"]},
        )
        clock.forward(minutes=61)
        for _ in range(3):
            tick(client)
        item = view(client)
        assert item["active"] is True
        assert item["open_run"]["failed"] is False
        assert "nobody/has-this" in item["open_run"]["waiting"]


def test_a_disabled_playlist_queues_nothing(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        client.post("/api/playlists", json={"name": "side"})
        config = workspace / "nightshift-tasks/side/config.json"
        config.write_text(json.dumps({"repo": "longitude", "disabled": True}))
        client.post("/api/tasks?queue=side", json=FORM)
        clock.forward(minutes=61)
        tick(client)
        assert client.get("/api/queue?queue=side").json() == []


def test_run_local_does_not_fire_schedules(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock, fire_schedules=False) as client:
        add(client)
        clock.forward(minutes=61)
        tick(client)
        assert queue(client) == []


def test_deleting_a_schedule_keeps_its_open_run(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client)
        clock.forward(minutes=61)
        tick(client)
        assert client.delete(f"/api/schedules/{ID}?queue=").status_code == 200
        assert len(queue(client)) == 1


def test_same_named_schedules_in_two_queues_stay_apart(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        client.post("/api/playlists", json={"name": "side"})
        (workspace / "nightshift-tasks/side/config.json").write_text(
            json.dumps({"repo": "longitude"})
        )
        add(client)
        client.post("/api/tasks?queue=side", json=FORM)
        client.post(f"/api/schedules/{ID}/run?queue=")
        finish(client, status="error")
        tick(client)
        assert len(view(client)["runs"]) == 1
        (side,) = client.get("/api/schedules?queue=side").json()
        assert side["active"] is True and side["runs"] == []
        # The other direction: main must not read the playlist's runs.
        store = client.app.state.store
        client.portal.call(partial(
            store.create_attempt, "side-run", task="side-task", queue="side",
            worker_id="w1", backend="claude-code", model="auto", base_ref=None,
            ttl_seconds=60, schedule=ID,
        ))
        assert len(view(client)["runs"]) == 1


def test_the_playlists_page_counts_schedules_stopped_by_a_failure(
    tmp_path: Path,
) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    root = workspace / "nightshift-tasks"
    with client_for(workspace, clock) as client:
        client.post("/api/playlists", json={"name": "side"})
        (root / "side/config.json").write_text(json.dumps({"repo": "longitude"}))
        client.post("/api/tasks?queue=side", json=FORM)
        task = client.post(f"/api/schedules/{ID}/run?queue=side").json()["task"]

        def stopped() -> int:
            rows = client.get("/api/playlists").json()
            return next(r["schedules_failed"] for r in rows if r["name"] == "side")

        assert stopped() == 0
        schedules.pause_for_failure(root, "side", ID, task)
        assert stopped() == 1
        client.post(f"/api/schedules/{ID}/pause?queue=side")  # Keep paused
        assert stopped() == 0
