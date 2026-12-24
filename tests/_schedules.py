"""Shared helpers for the schedule tests that run through the manager."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from nightshift.manager.app import create_app
from nightshift.manager.store_sqlite import SqliteStore


ID = "dependency-audit"
FORM = {
    "title": "Dependency audit", "text": "Audit it.",
    "schedule": "every 1h", "timezone": "UTC",
}


class Clock:
    """The reconciler's clock, moved by hand."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def forward(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def client_for(
    workspace: Path, clock: Clock, store: SqliteStore | None = None, **kw: Any
) -> TestClient:
    app = create_app(workspace, store=store or SqliteStore(), **kw)
    app.state.reconciler.clock = clock
    return TestClient(app)


def tick(client: TestClient) -> None:
    client.portal.call(client.app.state.reconciler.reconcile_once)


def queue(client: TestClient) -> list[str]:
    return [t["task"] for t in client.get("/api/queue?queue=").json()]


def view(client: TestClient) -> dict[str, Any]:
    (only,) = client.get("/api/schedules?queue=").json()
    return only


def add(client: TestClient, **fields: Any) -> None:
    r = client.post("/api/tasks?queue=", json={**FORM, **fields})
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "schedule"


def finish(client: TestClient, status: str = "completed") -> str:
    """Let a worker take the next task and finish it without a diff."""
    who = {"worker_id": "w1", "backend": "claude-code"}
    client.post("/api/worker/checkin", json=who)
    order = client.post("/api/worker/poll", json=who).json()["work"]
    assert order is not None
    r = client.post(
        f"/api/worker/runs/{order['run_id']}/submit",
        json={
            **who, "lease_id": order["lease_id"], "task": order["task"],
            "queue": "main", "title": order["title"], "status": status,
            "landable": False, "failure_kind": None if status == "completed" else "worker_error",
        },
    )
    assert r.status_code == 200, r.text
    return order["task"]


def tasks_log(workspace: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain"], cwd=workspace / "nightshift-tasks",
        check=True, capture_output=True, text=True,
    ).stdout
