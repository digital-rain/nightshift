"""Shared helpers for the Janitor tests that run through the manager."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from _schedules import tick
from nightshift import janitor
from nightshift.backends import WorkerResult
from nightshift.git.store import commit_tasks
from nightshift.worker.client import ManagerClient
from nightshift.worker.config import WorkerConfig
from nightshift.worker.local_store import LocalStore
from nightshift.worker.loop import WorkerLoop


AREA, IDEA = {"kind": "area", "name": "src/billing"}, {"kind": "concept", "name": "price"}


def brief(title: str = "Two price lookups", extra: str = "") -> str:
    return f"---\ntitle: {title}\nlocations: src/a.py:1\n{extra}---\n\nThey differ.\n"


def swept(row: dict[str, str]) -> dict[str, Any]:
    return {**row, "reviewed": "all", "note": f"looked at {row['name']}"}


class Agent:
    """A backend that writes the report it is told to. Without one it answers a
    survey with two rows, and reviews a row without finding anything."""

    name = "claude-code"
    agentic = True
    tool_capable = True

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.models: list[str] = []
        self.findings: list[str] = []
        self.report: dict[str, Any] | None = None
        self.before: Callable[[Path], None] = lambda _cwd: None

    def available(self, config: Any = None) -> bool:
        return True

    def run(self, spec: Any, emit_log: Any, should_abort: Any, on_worker_start: Any = None) -> WorkerResult:
        self.prompts.append(spec.prompt)
        self.models.append(spec.model)
        self.before(Path(spec.cwd))
        (out,) = (
            Path(line.split(": ", 1)[1]) for line in spec.prompt.splitlines()
            if line.startswith("The OUTPUT_DIR variable is: ")
        )
        rows = [r for r in (AREA, IDEA) if f"- {r['kind']} `{r['name']}`" in spec.prompt]
        report = self.report
        if report is None:
            report = {"rows": [swept(r) for r in rows]} if rows else {"add": [AREA, IDEA]}
        (out / "report.json").write_text(json.dumps(report))
        (out / "findings").mkdir()
        for i, text in enumerate(self.findings if rows else []):
            (out / "findings" / f"{i}.md").write_text(text)
        return WorkerResult(returncode=0, turns=1)


class RecordingClient(ManagerClient):
    """The real client, talking to a manager in this process."""

    def __init__(self, tc: TestClient) -> None:
        super().__init__("http://test")
        self._http = tc
        self.submitted: list[tuple[str, dict[str, Any]]] = []

    def submit(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.submitted.append((run_id, payload))
        return super().submit(run_id, payload)


def worker(tc: TestClient, workspace: Path, name: str = "w1") -> tuple[WorkerLoop, RecordingClient]:
    client = RecordingClient(tc)
    cfg = WorkerConfig(
        workspace=workspace, worker_id=name, manager_url="http://test",
        models=["claude-code/sonnet"],
    )
    loop = WorkerLoop(cfg, client, LocalStore(workspace))
    loop.checkin()
    tick(tc)  # the manager lets go of runs that waited for such a worker
    return loop, client


def turn_on(workspace: Path, rel: str = "main", **changes: Any) -> str | None:
    root = workspace / "nightshift-tasks"
    task = janitor.save_settings(
        root, rel, changes, on=True, repo="longitude", now=datetime.now(UTC)
    )
    commit_tasks(root, "janitor on")
    return task
