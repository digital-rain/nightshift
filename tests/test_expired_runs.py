"""Expired runs: a restarted worker's lost run, the way back to Ready, and Run now."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from _workspace import build_workspace
from nightshift.lifecycle import AttemptState, TaskHoldKind
from nightshift.manager.app import create_app
from nightshift.manager.store_sqlite import SqliteStore


@pytest.fixture
def env(tmp_path: Path):
    workspace = build_workspace(tmp_path, tasks={"10.a": "Do a.", "20.b": "Do b."})
    store = SqliteStore()
    with TestClient(create_app(workspace, store=store)) as client:
        yield client, store


def _checkin(client: TestClient, worker: str = "w1", pid: int = 1) -> None:
    client.post("/api/worker/checkin", json={
        "worker_id": worker, "backend": "claude-code", "meta": {"pid": pid},
    }).raise_for_status()


def _poll(client: TestClient, worker: str = "w1") -> dict[str, Any] | None:
    return client.post("/api/worker/poll", json={
        "worker_id": worker, "backend": "claude-code",
    }).json()["work"]


def _transport(client: TestClient, **body: Any):
    return client.post("/api/transport", json={"queue": "", **body})


def _attempt(store: SqliteStore, order: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(store.get_attempt(order["lease_id"]))


def _expired(client: TestClient) -> list[dict[str, Any]]:
    return client.get("/api/expired", params={"queue": ""}).json()


def _lose_a_run(client: TestClient) -> dict[str, Any]:
    _checkin(client)
    order = _poll(client)
    assert order is not None and order["task"] == "10.a"
    _checkin(client, pid=2)
    return order


def test_a_restarted_worker_gives_up_its_run_at_once(env) -> None:
    client, store = env
    order = _lose_a_run(client)
    row = _attempt(store, order)
    assert row["state"] == "expired" and row["finished_at"] is not None
    assert "restarted" in row["failure_reason"]
    worker = next(w for w in client.get("/api/workers").json() if w["id"] == "w1")
    assert worker["current_task"] is None
    again = _poll(client)
    assert again is not None and again["task"] == "10.a"
    assert _expired(client) == [], "the new run supersedes the expiry"


def test_a_checkin_from_the_same_process_is_not_called_a_restart(env) -> None:
    client, store = env
    _checkin(client)
    order = _poll(client)
    _checkin(client)
    assert "hit an error" in _attempt(store, order)["failure_reason"]


def test_a_checkin_leaves_other_runs_alone(env) -> None:
    client, store = env
    _checkin(client)
    _checkin(client, "w2")
    mine, other = _poll(client), _poll(client, "w2")
    asyncio.run(store.update_attempt(mine["lease_id"], state=AttemptState.LANDING))
    _checkin(client, pid=2)
    assert _attempt(store, mine)["state"] == "landing", "already submitted"
    assert _attempt(store, other)["state"] == "running", "another worker's run"


def test_expired_says_what_the_retry_waits_for_and_ready_clears_it(env) -> None:
    client, store = env
    order = _lose_a_run(client)
    [row] = _expired(client)
    assert (row["task"], row["run_id"]) == ("10.a", order["run_id"])
    assert "restarted" in row["reason"] and row["waiting_on"] == []

    _transport(client, action="pause")
    assert _expired(client)[0]["waiting_on"] == ["the queue is paused (press Play)"]
    asyncio.run(store.set_task_state(None, "10.a", TaskHoldKind.CI_RED, repo="r"))

    released = client.post("/api/tasks/10.a/reset", params={"queue": ""})
    assert released.json() == {"released": True, "prior_state": "expired"}
    assert _expired(client) == []
    hold = asyncio.run(store.get_task_state(None, "10.a"))
    assert hold["state"] == "ci_red", "Ready does not lift a CI hold"
    asyncio.run(store.clear_task_state(None, "10.a"))
    assert client.post("/api/tasks/10.a/reset", params={"queue": ""}).status_code == 404
    # The run stays expired in History, and the brief runs again.
    assert _attempt(store, order)["state"] == "expired"
    _transport(client, action="play")
    assert _poll(client)["task"] == "10.a"


def test_ready_clears_a_block_and_an_expiry_together(env) -> None:
    client, store = env
    _lose_a_run(client)
    asyncio.run(store.set_task_state(None, "10.a", TaskHoldKind.BLOCKED, blocked_reason="x"))
    assert client.post("/api/tasks/10.a/reset", params={"queue": ""}).json()["released"]
    assert _expired(client) == []
    assert asyncio.run(store.get_task_state(None, "10.a")) is None


def test_run_now_runs_the_brief_that_was_clicked(env) -> None:
    client, _ = env
    _checkin(client)
    _transport(client, action="pause")
    resp = _transport(client, action="play", task="20.b").json()
    assert "waiting_on" not in resp
    assert _poll(client)["task"] == "20.b"
    _checkin(client, "w2")
    assert _poll(client, "w2")["task"] == "10.a", "the rest keep their order"


def test_run_now_on_a_held_brief_says_why_and_does_not_stall_the_queue(env) -> None:
    client, store = env
    _checkin(client)
    asyncio.run(store.set_task_state(None, "20.b", TaskHoldKind.BLOCKED, blocked_reason="why"))
    resp = _transport(client, action="play", task="20.b").json()
    assert resp["waiting_on"] == ["the task is blocked: why"]
    assert _poll(client)["task"] == "10.a"


def test_run_now_is_dropped_by_pause_and_refused_for_a_missing_brief(env) -> None:
    client, _ = env
    _checkin(client)
    _transport(client, action="pause")
    assert _transport(client, action="play", task="nope").status_code == 404
    assert _poll(client) is None, "a refused Run now leaves the queue paused"
    _transport(client, action="play", task="20.b")
    _transport(client, action="pause")
    _transport(client, action="play")
    assert _poll(client)["task"] == "10.a"


def test_wait_reasons_name_an_unfinished_dependency(tmp_path: Path) -> None:
    workspace = build_workspace(
        tmp_path, tasks={"10.a": "Do a.", "20.b": "---\nafter: 10.a\n---\nDo b."}
    )
    with TestClient(create_app(workspace, store=SqliteStore())) as client:
        _checkin(client)
        resp = _transport(client, action="play", task="20.b").json()
        assert resp["waiting_on"] == ["10.a has to finish first"]
        assert _poll(client)["task"] == "10.a"
