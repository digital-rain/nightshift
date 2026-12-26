"""Local run history + live status for the worker's own minimal UI.

The manager owns durable cross-worker history (Postgres); this is just the
*local* view a single worker shows on its Now / History screens. Records append
to a small JSONL file under the worker's ``--workspace``; live "now playing"
state (one entry per running task) is held in memory and read by the worker UI's status API.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


LOCAL_DIR = ".nightshift-worker"
RUNS_FILE = "runs.jsonl"
MAX_LOG_TAIL = 400


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class NowPlaying:
    run_id: str
    task: str
    queue: str
    title: str
    model: str
    backend: str
    repo: str = ""
    branch: str | None = None
    worktree: str | None = None
    phase: str = "worker"
    started_at: str = field(default_factory=_now_iso)
    log_tail: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_LOG_TAIL))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["log_tail"] = list(self.log_tail)
        return d


class LocalStore:
    def __init__(self, workspace: Path) -> None:
        self._dir = workspace / LOCAL_DIR
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / RUNS_FILE
        self._lock = threading.Lock()
        # Running tasks by run id: each of the worker's lanes can have one.
        self._running: dict[str, NowPlaying] = {}
        # Session-resume hints (spec §7.5): ``(task, role) -> session_id`` for
        # the last completed step. In memory only — dropped on task end or
        # process restart (this dict is reborn empty each launch); nothing
        # crosses the wire, the manager is unaware.
        self._sessions: dict[tuple[str, str], str] = {}

    # ---- session resume (worker-local, in memory) ------------------------- #

    def remember_session(self, task: str, role: str, session_id: str) -> None:
        with self._lock:
            self._sessions[(task, role)] = session_id

    def session_for(self, task: str, role: str) -> str | None:
        with self._lock:
            return self._sessions.get((task, role))

    def drop_sessions(self, task: str) -> None:
        """Forget every remembered session for a task (its workflow ended, or
        the operator retired it) — the §7.5 within-one-task-only rule."""
        with self._lock:
            for key in [k for k in self._sessions if k[0] == task]:
                del self._sessions[key]

    # ---- live "now" ------------------------------------------------------- #

    def begin(
        self,
        *,
        run_id: str,
        task: str,
        queue: str,
        title: str,
        model: str,
        backend: str,
        repo: str = "",
        branch: str | None = None,
        worktree: str | None = None,
    ) -> None:
        with self._lock:
            self._running[run_id] = NowPlaying(
                run_id=run_id,
                task=task,
                queue=queue,
                title=title,
                model=model,
                backend=backend,
                repo=repo,
                branch=branch,
                worktree=worktree,
            )

    def set_phase(self, run_id: str, phase: str) -> None:
        with self._lock:
            if run_id in self._running:
                self._running[run_id].phase = phase

    def log(self, run_id: str, line: str) -> None:
        with self._lock:
            if run_id in self._running:
                self._running[run_id].log_tail.append(line)

    def running(self) -> list[dict[str, Any]]:
        """Every task running now, the longest-running first."""
        with self._lock:
            return [now.to_dict() for now in self._running.values()]

    def forget(self, run_id: str) -> None:
        """Drop a run that ended without a result, so it does not look alive."""
        with self._lock:
            self._running.pop(run_id, None)

    def finish(self, record: dict[str, Any]) -> None:
        with self._lock:
            extras: dict[str, Any] = {"finished_at": _now_iso()}
            now = self._running.pop(record.get("run_id") or "", None)
            if now is not None:
                extras["started_at"] = now.started_at
            record = {**record, **extras}
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")

    # ---- history ---------------------------------------------------------- #

    def history(self, limit: int = 200) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in self._path.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        rows.reverse()
        return rows[:limit]

    def stats(self) -> dict[str, Any]:
        """The worker's own headline rollup over every local record.

        Spend is split by the record's ``billing`` stamp on the same rule the
        manager's stats views use: ``"subscription"`` is notional list price
        (the CLI reports a dollar figure either way, but a subscription run
        spends no money), everything else — an ``"api"`` stamp or none at all —
        is actual. Absent-is-actual is the conservative reading: an
        unattributed dollar can only overstate the actual figure.
        ``unattributed_runs`` counts the records carrying a cost with no stamp,
        so how much of "actual" is really just unknown stays visible.
        """
        rows = self.history(limit=100000)
        completed = [r for r in rows if r.get("status") == "completed"]
        actual = notional = 0.0
        unattributed = 0
        for r in rows:
            cost = r.get("cost_usd")
            if cost is None:
                continue
            cost = float(cost)
            if r.get("billing") == "subscription":
                notional += cost
            else:
                actual += cost
                if not r.get("billing"):
                    unattributed += 1
        return {
            "total_runs": len(rows),
            "completed": len(completed),
            "errored": sum(1 for r in rows if r.get("status") == "error"),
            "total_loc": sum(int(r.get("loc") or 0) for r in completed),
            "actual_cost_usd": actual,
            "notional_cost_usd": notional,
            "unattributed_runs": unattributed,
        }
