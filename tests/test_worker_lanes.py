"""A worker does scheduled runs beside ordinary tasks, on a thread for each."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from _janitor import RecordingClient
from _workspace import build_workspace, git
from nightshift import backends, preflight
from nightshift.backends import WorkerResult
from nightshift.manager.app import create_app
from nightshift.manager.store_sqlite import SqliteStore
from nightshift.worker.config import WorkerConfig
from nightshift.worker.local_store import LocalStore
from nightshift.worker.loop import WorkerLoop, create_lanes
from nightshift.worker.ui_app import create_worker_app


SCHEDULED = "---\nkind: scheduled\nschedule: audit\n---\nAudit it."


def eventually(cond: Callable[[], Any], timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


class Env:
    def __init__(self, workspace: Path, client: TestClient, store: SqliteStore) -> None:
        self.workspace, self.client, self.store = workspace, client, store

    def checkin(self, lane: str | None = None, worker: str = "w1", pid: int = 1) -> None:
        self.client.post("/api/worker/checkin", json={
            "worker_id": worker, "backend": "claude-code", "lane": lane,
            "meta": {"pid": pid},
        }).raise_for_status()

    def poll(self, lane: str | None = None, worker: str = "w1") -> dict[str, Any] | None:
        return self.client.post("/api/worker/poll", json={
            "worker_id": worker, "backend": "claude-code", "lane": lane,
        }).json()["work"]

    def state(self, order: dict[str, Any]) -> str:
        return asyncio.run(self.store.get_attempt(order["lease_id"]))["state"]

    def worker(self) -> dict[str, Any]:
        (row,) = self.client.get("/api/workers").json()
        return row


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Callable[..., Env]]:
    open_clients: list[TestClient] = []

    def build(**tasks: str) -> Env:
        workspace = build_workspace(tmp_path, tasks=tasks)
        store = SqliteStore()
        client = TestClient(create_app(workspace, store=store, fire_schedules=False))
        open_clients.append(client.__enter__())
        return Env(workspace, client, store)

    yield build
    for client in open_clients:
        client.__exit__(None, None, None)


class HeldAgent:
    """Commits a file for each task, once that task is released."""

    name = "claude-code"
    agentic = True
    tool_capable = True

    def __init__(self) -> None:
        self.started: list[str] = []
        self.gates: dict[str, threading.Event] = {}

    def gate(self, task: str) -> threading.Event:
        return self.gates.setdefault(task, threading.Event())

    def available(self, config: Any = None) -> bool:
        return True

    def run(self, spec: Any, emit_log: Any, *_: Any) -> WorkerResult:
        self.started.append(spec.task)
        emit_log(f"log of {spec.task}\n")
        assert self.gate(spec.task).wait(30)
        (Path(spec.cwd) / f"{spec.task}.txt").write_text("done\n")
        git(Path(spec.cwd), "add", "-A")
        git(Path(spec.cwd), "commit", "-m", spec.task)
        return WorkerResult(returncode=0)


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[HeldAgent]:
    fake = HeldAgent()
    monkeypatch.setattr(backends, "require_backend", lambda _provider: fake)
    yield fake
    for gate in fake.gates.values():
        gate.set()


def start(env: Env) -> tuple[list[WorkerLoop], LocalStore, list[threading.Thread], WorkerConfig]:
    cfg = WorkerConfig(workspace=env.workspace, worker_id="w1", manager_url="http://test")
    local = LocalStore(env.workspace)
    loops = create_lanes(cfg, RecordingClient(env.client), local)
    for loop in loops:
        loop.poll_seconds = 0.02
    threads = [threading.Thread(target=loop.run_forever, daemon=True) for loop in loops]
    for thread in threads:
        thread.start()
    return loops, local, threads, cfg


def test_a_scheduled_run_and_a_task_of_one_queue_run_together(make, agent) -> None:
    env = make(audit=SCHEDULED, work="Do it.")
    loops, local, threads, _ = start(env)
    try:
        assert eventually(lambda: len(agent.started) == 2), agent.started
        assert {r["task"]: r["log_tail"][-1] for r in local.running()} == {
            "audit": "log of audit\n", "work": "log of work\n",
        }
        row = env.worker()
        assert row["status"] == "busy"
        assert [(r["task"], r["scheduled"]) for r in row["running"]] == [
            ("work", False), ("audit", True),
        ]
        state = env.client.get("/api/state").json()["queues"]["main"]
        assert state["now_playing"] == "work"
        assert [r["task"] for r in state["running"]] == ["work", "audit"]

        # The task finishes and lands while the scheduled run goes on.
        agent.gate("work").set()
        assert eventually(lambda: [r["task"] for r in local.running()] == ["audit"])
        assert eventually(
            lambda: "work.txt" in git(env.workspace / "longitude", "ls-tree", "--name-only", "main")
        )
        assert [r["task"] for r in env.worker()["running"]] == ["audit"]
        agent.gate("audit").set()
        assert eventually(
            lambda: "audit.txt" in git(env.workspace / "longitude", "ls-tree", "--name-only", "main")
        )
        assert eventually(lambda: env.worker()["status"] == "idle")
        assert sorted(r["task"] for r in local.history()) == ["audit", "work"]
        assert all(r["started_at"] for r in local.history())
    finally:
        for loop in loops:
            loop.stop()
        for gate in agent.gates.values():
            gate.set()
        for thread in threads:
            thread.join(timeout=15)


def test_a_restart_waits_for_both_lanes_and_starts_nothing_new(make, agent) -> None:
    env = make(audit=SCHEDULED, first="Do it.", second="Do it too.")
    loops, local, _, cfg = start(env)
    app = create_worker_app(cfg, local, loops)

    class Server:
        should_exit = False

    with TestClient(app) as ui:
        app.state.uvicorn_server = Server()
        assert eventually(lambda: len(agent.started) == 2)
        assert ui.post("/api/restart").json()["pending"] is True
        (task,) = set(agent.started) - {"audit"}
        agent.gate(task).set()
        assert eventually(loops[0].drained)
        assert app.state.uvicorn_server.should_exit is False
        assert len(agent.started) == 2, "the queued task waits for the new process"
        agent.gate("audit").set()
        assert eventually(lambda: app.state.uvicorn_server.should_exit)


def test_each_lane_takes_only_its_own_kind(make) -> None:
    env = make(**{"10.audit": SCHEDULED, "20.audit": SCHEDULED, "30.work": "Do it."})
    env.checkin("tasks")
    assert env.poll("tasks")["task"] == "30.work"
    assert env.poll("tasks") is None, "scheduled runs never use up the task lane"
    assert env.poll("scheduled")["task"] == "10.audit"


def test_a_worker_without_lanes_still_takes_both(make) -> None:
    env = make(**{"10.audit": SCHEDULED, "20.work": "Do it."})
    env.checkin()
    assert [env.poll()["task"], env.poll()["task"]] == ["10.audit", "20.work"]


def test_a_lane_that_checks_in_gives_up_only_its_own_run(make) -> None:
    env = make(audit=SCHEDULED, work="Do it.")
    env.checkin("tasks")
    work, audit = env.poll("tasks"), env.poll("scheduled")
    env.checkin("scheduled")
    assert (env.state(work), env.state(audit)) == ("running", "expired")
    assert env.worker()["status"] == "busy"
    env.checkin()
    assert env.state(work) == "expired", "a worker without lanes has nothing in hand"


def test_a_restarted_worker_gives_up_the_runs_of_both_lanes(make) -> None:
    env = make(audit=SCHEDULED, work="Do it.")
    env.checkin("tasks")
    orders = [env.poll("tasks"), env.poll("scheduled")]
    env.checkin("tasks", pid=2)
    for order in orders:
        row = asyncio.run(env.store.get_attempt(order["lease_id"]))
        assert row["state"] == "expired" and "restarted" in row["failure_reason"]


@pytest.mark.parametrize(("action", "audit_state"), [("skip", "running"), ("stop", "aborted")])
def test_skip_ends_the_current_task_and_stop_ends_everything(make, action, audit_state) -> None:
    env = make(audit=SCHEDULED, work="Do it.")
    env.checkin("tasks")
    audit, work = env.poll("scheduled"), env.poll("tasks")
    env.client.post("/api/transport", json={"queue": "", "action": action}).raise_for_status()
    assert (env.state(work), env.state(audit)) == ("aborted", audit_state)


def test_after_holds_across_lanes(make) -> None:
    env = make(audit=SCHEDULED, work="---\nafter: audit\n---\nDo it.")
    env.checkin("tasks")
    assert env.poll("tasks") is None
    assert env.poll("scheduled")["task"] == "audit"
    assert env.poll("tasks") is None


def test_a_failed_task_is_retried_beside_scheduled_runs(make) -> None:
    failed = "---\nfailed: true\n---\nDo it."
    env = make(**{"10.audit": SCHEDULED, "20.audit": SCHEDULED, "30.work": failed})
    env.checkin("tasks")
    assert env.poll("scheduled") is not None, "one is running and one is ready"
    assert env.poll("tasks")["task"] == "30.work"


def test_the_scheduled_lane_holds_until_the_manager_knows_lanes(tmp_path: Path) -> None:
    class Client:
        lanes = False

        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        def checkin(self, _worker: str, **kw: Any) -> dict[str, Any]:
            self.calls.append(("checkin", kw["lane"]))
            return {"cadences": {"poll_seconds": 0.01}, "lanes": self.lanes}

        def poll(self, _worker: str, **kw: Any) -> dict[str, Any]:
            self.calls.append(("poll", kw["lane"]))
            return {"work": None, "lanes": self.lanes}

        def heartbeat(self, *_: Any, **__: Any) -> None: ...

    client = Client()
    cfg = WorkerConfig(workspace=tmp_path, worker_id="w1", manager_url="http://test")
    loops = create_lanes(cfg, client, LocalStore(tmp_path))  # type: ignore[arg-type]
    for loop in loops:
        loop.poll_seconds = 0.01
    threads = [threading.Thread(target=loop.run_forever, daemon=True) for loop in loops]
    for thread in threads:
        thread.start()
    try:
        assert eventually(lambda: client.calls.count(("poll", "tasks")) > 5)
        assert {lane for _, lane in client.calls} == {"tasks"}
        client.lanes = True  # the manager was updated and restarted
        assert eventually(lambda: ("poll", "scheduled") in client.calls)
    finally:
        for loop in loops:
            loop.stop()
        for thread in threads:
            thread.join(timeout=5)


def test_lanes_sync_a_shared_venv_once(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("v1")
    argv = ["sh", "-c", "echo x >> syncs; sleep 0.2"]
    results: list[preflight.PreflightResult] = []
    threads = [
        threading.Thread(target=lambda: results.append(
            preflight.ensure_env_synced(tmp_path, preflight_argv=argv)
        ))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted((r.ok, r.synced) for r in results) == [(True, False), (True, True)]
    assert (tmp_path / "syncs").read_text() == "x\n"


def test_a_run_that_crashes_does_not_stay_on_the_now_page(
    make, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make(work="Do it.")
    cfg = WorkerConfig(workspace=env.workspace, worker_id="w1", manager_url="http://test")
    local = LocalStore(env.workspace)
    loop = WorkerLoop(cfg, RecordingClient(env.client), local, lane="tasks")
    loop.checkin()

    def crash(*_: Any, **__: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("nightshift.worker.loop.execute_work_order", crash)
    with pytest.raises(RuntimeError, match="boom"):
        loop.run_once()
    assert local.running() == []
