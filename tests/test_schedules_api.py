"""Schedules through the API: saving the task form, converting, running now."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from _schedules import (
    FORM,
    ID,
    Clock,
    add,
    client_for,
    queue,
    tasks_log,
    view,
)
from _workspace import build_workspace
from nightshift import schedules


def test_run_now_works_while_paused_and_only_once(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        add(client, disabled=True)
        assert client.post(f"/api/schedules/{ID}/run?queue=").status_code == 200
        assert client.post(f"/api/schedules/{ID}/run?queue=").status_code == 409
        assert view(client)["active"] is False


def test_the_form_converts_both_ways(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={"tidy": "Tidy up."}), Clock()
    timing = {"schedule": "daily at 17:00", "timezone": "Pacific/Guam"}
    with client_for(workspace, clock) as client:
        r = client.patch("/api/tasks/tidy?queue=", json={"priority": 1, **timing})
        assert r.json() == {"kind": "schedule", "id": "tidy"}
        assert queue(client) == []
        opened = client.get("/api/schedules/tidy?queue=").json()
        assert opened["body"] == "Tidy up."
        assert opened["timing"]["rule"] == {
            "mode": "at", "time": "17:00", "month_day": None,
            "days": list(schedules.DAYS),
        }
        r = client.patch("/api/schedules/tidy?queue=", json={"schedule": None})
        assert r.json() == {"kind": "task", "id": "tidy"}
        assert queue(client) == ["tidy"]
        assert client.get("/api/schedules?queue=").json() == []
        assert tasks_log(workspace) == ""


def test_a_running_task_cannot_be_scheduled(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={"tidy": "Tidy up."}), Clock()
    who = {"worker_id": "w1", "backend": "claude-code"}
    with client_for(workspace, clock) as client:
        client.post("/api/worker/checkin", json=who)
        assert client.post("/api/worker/poll", json=who).json()["work"]
        r = client.patch(
            "/api/tasks/tidy?queue=", json={"schedule": "every 1h", "timezone": "UTC"}
        )
        assert r.status_code == 409 and queue(client) == ["tidy"]


def test_bad_input_is_a_400_and_writes_nothing(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    with client_for(workspace, clock) as client:
        for bad in ({"schedule": "sometimes"}, {"timezone": "Mars/Base"}, {"loop": True}):
            r = client.post("/api/tasks?queue=", json={**FORM, **bad})
            assert r.status_code == 400, bad
        assert client.get("/api/schedules?queue=").json() == []
        r = client.post(
            "/api/schedules/preview", json={"schedule": "every 1h", "timezone": "UTC"}
        )
        assert len(r.json()["next"]) == 3


def rule_from_form(rule: dict[str, Any]) -> str:
    """What the form rebuilds from the fields it was given (schedules.js)."""
    return f"every {rule['count']}{rule['unit']}"


@pytest.mark.parametrize("rule", ["every 1w", "every 24h", "every 60m"])
def test_saving_only_a_title_keeps_the_position(tmp_path: Path, rule: str) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    path = workspace / f"nightshift-tasks/main/schedules/{ID}.md"
    with client_for(workspace, clock) as client:
        add(client, schedule=rule)
        old = "2026-01-01T00:00:00Z"
        path.write_text(
            re.sub(r"(anchor|last_slot): .*", rf"\1: {old}", path.read_text())
        )
        timing = client.get(f"/api/schedules/{ID}?queue=").json()["timing"]
        r = client.patch(f"/api/schedules/{ID}?queue=", json={
            "title": "New title", "schedule": rule_from_form(timing["rule"]),
            "timezone": timing["timezone"],
        })
        assert r.status_code == 200
        assert path.read_text().count(old) == 2
        assert view(client)["title"] == "New title"


def test_reset_position_moves_it_to_now(tmp_path: Path) -> None:
    workspace, clock = build_workspace(tmp_path, tasks={}), Clock()
    path = workspace / f"nightshift-tasks/main/schedules/{ID}.md"
    with client_for(workspace, clock) as client:
        add(client)
        path.write_text(
            re.sub(r"last_slot: .*", "last_slot: 2099-01-01T00:00:00Z", path.read_text())
        )
        assert view(client)["clock_ahead"] is True
        client.post(f"/api/schedules/{ID}/reset-position?queue=")
        assert view(client)["clock_ahead"] is False
