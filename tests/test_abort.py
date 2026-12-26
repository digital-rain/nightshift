"""An operator aborts a running task, and its worker really stops."""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from _workspace import build_workspace
from nightshift import backends
from nightshift.backends import WorkerResult
from nightshift.lifecycle import FailureKind, RunStatus
from nightshift.worker.client import ManagerClient
from nightshift.worker.config import WorkerConfig
from nightshift.worker.execute import execute_work_order
from nightshift.worker.loop import WorkerLoop
from test_nightshift_worker import _doc_order
from test_worker_lanes import SCHEDULED, eventually, make, start


__all__ = ["make"]  # the fixture


class ChildAgent:
    """Runs a real child process that would take a minute."""

    name = "claude-code"
    agentic = True
    tool_capable = True

    def __init__(self, tmp_path: Path) -> None:
        self.pids = tmp_path / "pids"
        self.pids.mkdir()

    def available(self, config: Any = None) -> bool:
        return True

    def run(self, spec: Any, emit_log: Any, should_abort: Any, *_: Any) -> WorkerResult:
        code = (
            "import os, pathlib, time;"
            f"pathlib.Path({str(self.pids / spec.task)!r}).write_text(str(os.getpid()));"
            "time.sleep(60)"
        )
        return backends._stream_subprocess(
            [sys.executable, "-c", code], cwd=spec.cwd, env=spec.env,
            emit_log=emit_log, should_abort=should_abort,
        )

    def pid(self, task: str) -> int | None:
        path = self.pids / task
        return int(path.read_text() or 0) or None if path.exists() else None


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def abort(env: Any, run_id: str) -> httpx.Response:
    return env.client.post(f"/api/runs/{run_id}/abort")


def test_abort_kills_the_agent_and_leaves_the_other_lane_running(
    make: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent = ChildAgent(tmp_path)
    monkeypatch.setattr(backends, "require_backend", lambda _provider: agent)
    env = make(audit=SCHEDULED, work="Do it.")
    checkin = WorkerLoop.checkin

    def fast_checkin(loop: WorkerLoop) -> None:
        checkin(loop)
        loop.poll_seconds = loop.heartbeat_seconds = 0.05

    monkeypatch.setattr(WorkerLoop, "checkin", fast_checkin)
    loops, local, threads, _ = start(env)
    try:
        assert eventually(lambda: agent.pid("work") and agent.pid("audit"))
        work, audit = agent.pid("work"), agent.pid("audit")
        (run,) = [r for r in local.running() if r["task"] == "work"]
        assert abort(env, run["run_id"]).status_code == 200
        assert eventually(lambda: not alive(work), timeout=20)
        assert eventually(lambda: [r["task"] for r in local.history()] == ["work"])
        assert local.history()[0]["status"] == "aborted"
        assert not (env.workspace / ".worktrees/longitude/task-local-main-work").exists()
        time.sleep(0.3)  # several polls
        assert [r["task"] for r in local.running()] == ["audit"] and alive(audit)
        (row,) = [b for b in env.client.get("/api/blocked").json() if b["task"] == "work"]
        assert row["blocked_reason"] == "aborted by operator"
        assert loops[0].client.submitted == []  # type: ignore[attr-defined]
    finally:
        for loop in loops:
            loop.stop()
        for r in local.running():
            abort(env, r["run_id"])
        for thread in threads:
            thread.join(timeout=20)


def heartbeat(env: Any, order: dict[str, Any]) -> dict[str, Any]:
    return env.client.post("/api/worker/heartbeat", json={
        "worker_id": "w1", "lease_id": order["lease_id"],
    }).json()


def test_the_heartbeat_of_the_aborted_run_alone_says_so(make: Any) -> None:
    env = make(audit=SCHEDULED, work="Do it.")
    env.checkin("tasks")
    work, audit = env.poll("tasks"), env.poll("scheduled")
    assert heartbeat(env, work) == {"ok": True}
    assert abort(env, work["run_id"]).json() == {"id": work["run_id"], "status": "aborted"}
    assert heartbeat(env, work) == {"ok": True, "aborted": True}
    assert heartbeat(env, audit) == {"ok": True}


@pytest.mark.parametrize("brief", ["Do it.", "---\nfailed: true\n---\nDo it."])
def test_an_aborted_task_waits_for_reset(make: Any, brief: str) -> None:
    env = make(work=brief)
    env.checkin()
    order = env.poll()
    abort(env, order["run_id"]).raise_for_status()
    assert env.poll() is None
    env.client.post("/api/tasks/work/reset").raise_for_status()
    assert env.poll()["task"] == "work"


def test_skip_goes_on_to_the_next_task(make: Any) -> None:
    env = make(**{"10.first": "Do it.", "20.second": "Do it."})
    env.checkin()
    env.poll()
    env.client.post("/api/transport", json={"queue": "", "action": "skip"}).raise_for_status()
    assert env.poll()["task"] == "20.second"


def test_stop_holds_the_queue_until_play(make: Any) -> None:
    env = make(work="Do it.")
    env.checkin()
    order = env.poll()
    state = env.client.post("/api/transport", json={"queue": "", "action": "stop"}).json()
    assert (state["state"], state["now_playing"]) == ("paused", None)
    assert heartbeat(env, order)["aborted"] is True
    assert env.poll() is None
    env.client.post("/api/transport", json={"queue": "", "action": "play"}).raise_for_status()
    assert env.poll()["task"] == "work"


def test_only_a_running_run_can_be_aborted(make: Any) -> None:
    env = make(work="Do it.")
    env.checkin()
    order = env.poll()
    assert abort(env, "nope").status_code == 404
    env.client.portal.call(lambda: env.store.update_attempt(order["run_id"], state="landing"))
    resp = abort(env, order["run_id"])
    assert resp.status_code == 409 and "landing" in resp.json()["error"]
    assert env.state(order) == "landing"
    env.client.portal.call(lambda: env.store.update_attempt(order["run_id"], state="landed"))
    assert "finished" in abort(env, order["run_id"]).json()["error"]
    assert env.client.get("/api/blocked").json() == []


# --------------------------------------------------------------------------- #
# The worker's execution, phase by phase
# --------------------------------------------------------------------------- #


def _execute(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, order: dict[str, Any],
    run: Callable[[Any], WorkerResult], fired: threading.Event,
) -> Any:
    class Agent:
        name = "claude-code"
        agentic = tool_capable = True

        def available(self, config: Any = None) -> bool:
            return True

        def run(self, spec: Any, *_: Any) -> WorkerResult:
            return run(spec)

    monkeypatch.setattr(backends, "require_backend", lambda _p: Agent())
    cfg = WorkerConfig(
        workspace=workspace, worker_id="w", manager_url="http://x",
        models=["claude-code/claude-sonnet-4-6"],
    )
    return execute_work_order(
        cfg, order, on_phase=lambda _p: None, on_log=lambda _l: None,
        should_abort=lambda: "operator" if fired.is_set() else None,
    )


def _code_order(**config: Any) -> dict[str, Any]:
    order = _doc_order()
    order["config"] = {"model": order["config"]["model"], "preflight": "", **config}
    return order


def _commit(spec: Any) -> WorkerResult:
    from _workspace import git

    (Path(spec.cwd) / "x.txt").write_text("x\n")
    git(Path(spec.cwd), "add", "-A")
    git(Path(spec.cwd), "commit", "-m", "x")
    return WorkerResult(returncode=0)


def _no_worktree(workspace: Path) -> bool:
    return not [p for p in (workspace / ".worktrees").rglob("task-local-*") if p.is_dir()]


@pytest.mark.parametrize("returncode", [0, -15])
@pytest.mark.parametrize("make_order", [_code_order, _doc_order])
def test_a_run_aborted_in_the_agent_is_aborted_whatever_it_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_order: Any, returncode: int
) -> None:
    workspace, fired = build_workspace(tmp_path, tasks={"10.wf": "Do it."}), threading.Event()

    def run(spec: Any) -> WorkerResult:
        _commit(spec)
        fired.set()
        return WorkerResult(returncode=returncode, aborted="operator")

    outcome = _execute(workspace, monkeypatch, make_order(), run, fired)
    assert outcome.status is RunStatus.ABORTED and outcome.failure_kind is None
    assert _no_worktree(workspace)


def test_abort_during_validate_kills_it_and_keeps_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, fired = build_workspace(tmp_path, tasks={"10.wf": "Do it."}), threading.Event()
    timer = threading.Timer(1.0, fired.set)

    def run(spec: Any) -> WorkerResult:
        timer.start()
        return _commit(spec)

    began = time.monotonic()
    outcome = _execute(workspace, monkeypatch, _code_order(validate="sleep 30"), run, fired)
    assert time.monotonic() - began < 15
    assert outcome.status is RunStatus.ABORTED and outcome.validate_cmd == "sleep 30"
    assert _no_worktree(workspace)


def test_a_timeout_is_still_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = build_workspace(tmp_path, tasks={"10.wf": "Do it."})
    outcome = _execute(
        workspace, monkeypatch, _code_order(),
        lambda _s: WorkerResult(returncode=-15, aborted="timeout"), threading.Event(),
    )
    assert outcome.status is RunStatus.ERROR
    assert outcome.failure_kind is FailureKind.WORKER_ERROR


@pytest.mark.parametrize(("reply", "aborted"), [
    (httpx.Response(200, json={"ok": True, "aborted": True}), True),
    (httpx.Response(200, json={"ok": True}), False),
    (httpx.Response(502, text="<html>bad gateway"), False),
    (httpx.Response(200, text="not json"), False),
])
def test_only_a_clear_answer_aborts(reply: httpx.Response, aborted: bool) -> None:
    client = ManagerClient("http://test")
    client._http = httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(lambda _r: reply)
    )
    assert client.heartbeat("w1", lease_id="l1") is aborted
