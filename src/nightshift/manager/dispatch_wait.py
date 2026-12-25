"""Why a queued task is not running yet, in words for the operator.

Read-only, and only for display: ``worker_poll`` alone decides what is
dispatched. CI, repo and ``after:`` are read live, as the poll does, because the
reconciler records no holds for a paused queue. Each entry completes the
sentence "Waiting: ...".
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from nightshift import playlists, repos
from nightshift.lifecycle import TaskHoldKind
from nightshift.manager.registry import Registry
from nightshift.manager.scheduler import build_candidates, queue_label
from nightshift.manager.store import NightshiftStore
from nightshift.manager.work_orders import is_ci_fix_task, red_repos, task_meta
from nightshift.queue_config import apply_play_filter
from nightshift.spawn_daily import is_completed, is_disabled, is_failed, is_quarantined


_FLAGS = (
    (is_disabled, "the task is disabled"),
    (is_quarantined, "the task is quarantined"),
    (is_failed, "the task is marked failed"),
    (is_completed, "the task is marked completed"),
)


async def waiting_on(
    store: NightshiftStore, registry: Registry, workspace: Path, tasks_root: Path,
    queues: Iterable[str | None], queue: str | None, task: str,
) -> list[str]:
    """Everything holding ``task`` back; empty when the next free worker that
    can run it will take it. ``queues`` is every queue dispatch looks at."""
    label = queue_label(queue)
    queues = list(queues)
    out: list[str] = []
    if label in await store.queue_pauses():
        out.append("the queue is paused (press Play)")
    meta = task_meta(tasks_root, task, queue)
    out += [text for test, text in _FLAGS if test(meta)]
    if not apply_play_filter(tasks_root, [task], playlists.tasks_rel(queue)):
        out.append("its priority is left out by the queue's play filter")

    candidates = [c for q in queues for c in build_candidates(tasks_root, q)]
    cand = next((c for c in candidates if (c.queue, c.task) == (queue, task)), None)
    if cand is not None:
        ci_rows = await store.repo_ci()
        if cand.repo in red_repos(tasks_root, queues, ci_rows) and not is_ci_fix_task(
            tasks_root, cand, ci_rows
        ):
            out.append("CI is failing on the repo's main branch")
        if cand.repo_error:
            out.append(cand.repo_error)
        elif cand.repo and not repos.repo_available(workspace, cand.repo):
            out.append("the repo is unavailable")
        present = {c.task for c in candidates}
        out += [f"{dep} has to finish first" for dep in cand.after if dep in present]

    row = await store.get_task_state(queue, task) or {}
    if row.get("state") == TaskHoldKind.BLOCKED:
        out.append(f"the task is blocked: {row.get('blocked_reason') or 'no reason given'}")
    if any(
        b["task"] == task and queue_label(b["queue"]) == label
        for b in await store.tasks_backing_off()
    ):
        out.append("a short delay before the next retry")
    owners = (await store.queue_dedication()).get(label)
    if not any(
        w["status"] != "offline"
        and (w.get("queues") is None or label in w["queues"])
        and (not owners or w["id"] in owners)
        for w in await registry.snapshot()
    ):
        out.append("no worker for this queue is online")
    return out
