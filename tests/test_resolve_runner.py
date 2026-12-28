"""Tests for ``nightshift.resolve_runner`` — the conflict-resolve driver the
manager's out-of-process resolve job runs (extracted from the legacy runner in
Phase 9): diagnose a failed land, then re-squash or drive an agent to resolve.

Relocated from the legacy ``test_run_local.py`` suite; behavior unchanged.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import nightshift.backends as backends_mod
from _workspace import build_workspace, git, git_commit_all
from nightshift.backends import WorkerResult
from nightshift.events import TASK_RESULT, TASK_STATUS
from nightshift.git.squash import squash_failure_kind, squash_to_main
from nightshift.git.worktrees import rebase_in_progress, setup_worktree
from nightshift.repos import DEFAULT_TASKS_REPO
from nightshift.resolve_runner import attempt_repair, resolve_task, write_failure_log


REPO = "longitude"


def _full(
    tmp_path: Path,
    *,
    tasks: dict[str, str] | None = None,
    config: dict[str, object] | None = None,
) -> tuple[Path, Path, Path]:
    workspace = build_workspace(tmp_path, tasks=tasks, config=config)
    return workspace, workspace / DEFAULT_TASKS_REPO, workspace / REPO


def _commit_work_on_branch(workspace: Path, repo: str, task: str) -> Path:
    """Cut a worktree for ``task`` and add a single committed file on its branch."""
    worktree = setup_worktree(workspace, repo, task)
    (worktree / "new_file.py").write_text("print('hello')\n")
    git(worktree, "add", ".")
    git(worktree, "commit", "-m", "work")
    return worktree


def _seed_failed_land(workspace: Path, repo_root: Path) -> str:
    """Drive a real failed land: main gains a commit that add/add-conflicts with
    the branch's ``new_file.py``, so the squash refuses and preserves the branch.
    Returns the pre-conflict main sha (reset main to it to clear the blocker)."""
    _commit_work_on_branch(workspace, REPO, "10.hello")
    clean = git(repo_root, "rev-parse", "HEAD")
    (repo_root / "new_file.py").write_text("print('conflicting')\n")
    git(repo_root, "add", ".")
    git(repo_root, "commit", "-m", "conflicting main edit")

    sha, detail, recoverable = squash_to_main(workspace, REPO, "10.hello", "hello world")
    assert sha is None
    assert recoverable is False and "conflict" in detail.lower()
    return clean


def test_squash_failure_kind_classifies_conflict_vs_rejected() -> None:
    # A real 3-way conflict is a content conflict; a dirty main or a failed
    # commit is a (transient) rejection.
    assert squash_failure_kind(False, "merge conflict in foo.py") == "merge_conflict"
    assert squash_failure_kind(True, "main has uncommitted changes") == "merge_rejected"
    assert squash_failure_kind(False, "commit failed: nothing to commit") == "merge_rejected"


def test_write_failure_log_captures_error_and_diff(tmp_path: Path) -> None:
    workspace, _tasks_root, _repo_root = _full(tmp_path, tasks={"10.hello": "Do something."})

    worktree = setup_worktree(workspace, REPO, "10.hello")

    log_path = write_failure_log(
        workspace, REPO, worktree, "10.hello", "just validate failed: syntax error",
        validate_stderr="broken.py:1: SyntaxError: invalid syntax\n",
    )

    # Failure logs live under the workspace worktree area for the repo, never in
    # the target repo.
    assert str(log_path).startswith(str(workspace / ".worktrees" / REPO))
    assert log_path.exists()
    content = log_path.read_text()
    assert "10.hello" in content
    assert "just validate failed" in content
    assert "SyntaxError" in content
    lines = content.strip().splitlines()
    assert len(lines) <= 5


class _StubBackend:
    """A worker backend that runs an injected callback in the worktree instead
    of launching a real agent (used to drive the resolve agent path)."""

    def __init__(self, resolve_fn) -> None:
        self.resolve_fn = resolve_fn
        self.calls = 0

    def run(self, spec, emit_log, should_abort, on_worker_start=None) -> WorkerResult:
        self.calls += 1
        self.resolve_fn(spec.cwd)
        return WorkerResult(returncode=0)


def _seed_conflict_repo(
    tmp_path: Path,
    *,
    branch_content: str,
    main_content: str,
    max_attempts: int = 2,
) -> tuple[Path, Path, Path]:
    """Seed a workspace where the task branch and the target repo's main make
    overlapping edits to a shared file, so the squash hits a real content
    conflict. The seeded operator config disables validation friction via the
    shared builder (``validate`` resolves to a trivially-passing command), so the
    resolve path can validate cleanly. Returns ``(workspace, tasks_root,
    repo_root)``."""
    workspace, tasks_root, repo_root = _full(
        tmp_path,
        tasks={"10.hello": "Do something."},
        # S5 (declared fallbacks only): the agent-resolve path now requires a
        # declared resolve_backend/worker_backend for an agnostic model id
        # ("auto", the test default_model) — no more silent default backend.
        config={"max_resolve_attempts": max_attempts, "resolve_backend": "cursor"},
    )
    (repo_root / "shared.txt").write_text("base\n")
    git_commit_all(repo_root, "add shared.txt")

    worktree = setup_worktree(workspace, REPO, "10.hello")
    (worktree / "shared.txt").write_text(branch_content)
    git(worktree, "add", "shared.txt")
    git(worktree, "commit", "-m", "branch edit")

    (repo_root / "shared.txt").write_text(main_content)
    git(repo_root, "add", "shared.txt")
    git(repo_root, "commit", "-m", "main edit")
    return workspace, tasks_root, repo_root


def test_resolve_task_without_branch_reports_clearly(tmp_path: Path) -> None:
    workspace, tasks_root, _repo_root = _full(tmp_path, tasks={"10.hello": "Do something."})
    result = resolve_task(
        workspace, REPO, tasks_root, "10.hello", "hello world", emit=lambda _e: None
    )
    assert not result.success
    assert "nothing to resolve" in (result.error or "")
    assert result.failure_kind == "merge_rejected"


def test_resolve_task_lands_cleared_blocker_via_cheap_path(tmp_path: Path) -> None:
    """A blocker that has since cleared lands on the cheap re-squash path — no
    agent involved."""
    workspace, tasks_root, repo_root = _full(tmp_path, tasks={"10.hello": "Do something."})
    clean = _seed_failed_land(workspace, repo_root)
    git(repo_root, "reset", "--hard", clean)  # the operator clears the blocker

    result = resolve_task(
        workspace, REPO, tasks_root, "10.hello", "hello world", emit=lambda _e: None
    )
    assert result.success
    assert result.commit_sha
    assert (repo_root / "new_file.py").exists()
    assert "task-local/main/10.hello" not in git(repo_root, "branch")


def test_resolve_task_agent_resolves_content_conflict(tmp_path: Path) -> None:
    """A content conflict routes to the agent path: rebase onto main, the worker
    resolves + continues the rebase, validate passes, and the work squashes in."""
    workspace, tasks_root, repo_root = _seed_conflict_repo(
        tmp_path, branch_content="branch\n", main_content="main\n",
    )

    def _resolver(cwd: Path) -> None:
        (Path(cwd) / "shared.txt").write_text("resolved\n")
        subprocess.run(
            ["git", "add", "shared.txt"], cwd=cwd, check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "rebase", "--continue"],
            cwd=cwd, check=True, capture_output=True,
            env={**os.environ, "GIT_EDITOR": "true"},
        )

    stub = _StubBackend(_resolver)
    original = backends_mod.get_backend
    backends_mod.get_backend = lambda *_a, **_k: stub
    try:
        events: list = []
        result = resolve_task(
            workspace, REPO, tasks_root, "10.hello", "hello world", emit=events.append
        )
    finally:
        backends_mod.get_backend = original

    assert result.success, result.error
    assert stub.calls == 1
    assert (repo_root / "shared.txt").read_text() == "resolved\n"
    assert "task-local/main/10.hello" not in git(repo_root, "branch")
    phases = [e.payload.get("phase") for e in events if e.type == TASK_STATUS]
    assert "resolve" in phases


def test_resolve_task_bounded_attempts_preserves_branch(tmp_path: Path) -> None:
    """When the agent can't resolve, the run is bounded by max_resolve_attempts
    and the branch is preserved for manual resolution."""
    workspace, tasks_root, repo_root = _seed_conflict_repo(
        tmp_path, branch_content="branch\n", main_content="main\n", max_attempts=1,
    )

    def _gives_up(cwd: Path) -> None:
        # Leave the rebase conflicted — the resolver should abort and stop.
        pass

    stub = _StubBackend(_gives_up)
    original = backends_mod.get_backend
    backends_mod.get_backend = lambda *_a, **_k: stub
    try:
        result = resolve_task(
            workspace, REPO, tasks_root, "10.hello", "hello world", emit=lambda _e: None
        )
    finally:
        backends_mod.get_backend = original

    assert not result.success
    assert result.failure_kind == "merge_conflict"
    assert stub.calls == 1  # bounded by max_resolve_attempts
    assert "task-local/main/10.hello" in git(repo_root, "branch")


def test_resolve_task_unknown_provider_yields_typed_failure(tmp_path: Path) -> None:
    """A brief/config that declares an unknown provider fails cleanly with a
    typed TaskResult (S5: declared fallbacks only) — no traceback, no silent
    routing to the default backend."""
    workspace, tasks_root, repo_root = _full(
        tmp_path,
        tasks={"10.hello": "Do something."},
        config={
            "max_resolve_attempts": 1,
            "resolve_model": "bogus-provider/some-model",
        },
    )
    (repo_root / "shared.txt").write_text("base\n")
    git_commit_all(repo_root, "add shared.txt")
    worktree = setup_worktree(workspace, REPO, "10.hello")
    (worktree / "shared.txt").write_text("branch\n")
    git(worktree, "add", "shared.txt")
    git(worktree, "commit", "-m", "branch edit")
    (repo_root / "shared.txt").write_text("main\n")
    git(repo_root, "add", "shared.txt")
    git(repo_root, "commit", "-m", "main edit")

    events: list = []
    result = resolve_task(
        workspace, REPO, tasks_root, "10.hello", "hello world", emit=events.append
    )

    assert not result.success
    assert result.failure_kind == "backend_unavailable"
    assert "bogus-provider" in (result.error or "")
    task_results = [e.payload for e in events if e.type == TASK_RESULT]
    assert task_results and task_results[-1]["failure_kind"] == "backend_unavailable"


def test_resolve_deterministic_rebase_after_main_fixed(tmp_path: Path) -> None:
    """When main was broken then fixed out-of-band, deterministic resolve rebases
    the preserved branch, re-validates, and lands without an agent."""
    validate = "true"
    workspace, tasks_root, repo_root = _full(
        tmp_path,
        tasks={"10.hello": "Do something."},
        config={"validate": validate},
    )
    (repo_root / "main_ok").write_text("ok\n")
    git_commit_all(repo_root, "healthy main")

    worktree = setup_worktree(workspace, REPO, "10.hello")
    (worktree / "branch_ok").write_text("ok\n")
    git(worktree, "add", "branch_ok")
    git(worktree, "commit", "-m", "agent work")

    # Main breaks after the branch was cut (pre-existing validate failure).
    (repo_root / "main_ok").unlink()
    git(repo_root, "add", "main_ok")
    git(repo_root, "commit", "-m", "main broke")

    # Operator fixes main; the branch still holds the agent's work.
    (repo_root / "main_ok").write_text("ok\n")
    git(repo_root, "add", "main_ok")
    git(repo_root, "commit", "-m", "main fixed")

    events: list = []
    result = resolve_task(
        workspace, REPO, tasks_root, "10.hello", "hello world", emit=events.append
    )
    assert result.success, result.error
    assert (repo_root / "branch_ok").exists()
    assert (repo_root / "main_ok").exists()
    assert "task-local/main/10.hello" not in git(repo_root, "branch")
    phases = [e.payload.get("phase") for e in events if e.type == TASK_STATUS]
    assert "validate" in phases


def test_resolve_does_not_land_a_clean_merge_that_fails_validation(tmp_path: Path) -> None:
    workspace, tasks_root, repo_root = _full(
        tmp_path, tasks={"10.hello": "Do something."}, config={"validate": "false"},
    )
    worktree = setup_worktree(workspace, REPO, "10.hello")
    (worktree / "broken").write_text("x\n")
    git(worktree, "add", "broken")
    git(worktree, "commit", "-m", "agent work")
    before = git(repo_root, "rev-parse", "main")

    result = resolve_task(workspace, REPO, tasks_root, "10.hello", "hello world")

    assert not result.success
    assert result.failure_kind == "validation_error"
    assert git(repo_root, "rev-parse", "main") == before
    assert "task-local/main/10.hello" in git(repo_root, "branch")


class _RefusingBackend:
    """A backend whose declared config refuses every spawn (CONFIG_FAILED)."""

    name = "cursor"

    def __init__(self) -> None:
        self.calls = 0

    def run(self, spec, emit_log, should_abort, on_worker_start=None) -> WorkerResult:
        self.calls += 1
        return WorkerResult(
            returncode=backends_mod.CONFIG_FAILED,
            error="claude_billing=api but ANTHROPIC_API_KEY is not set",
        )


def test_resolve_config_failed_is_typed_and_not_retried(tmp_path: Path, monkeypatch) -> None:
    """A CONFIG_FAILED spawn refusal ends the resolve at once with the backend's
    own message and BACKEND_UNAVAILABLE — never max_attempts retries reported
    as 'conflicts remain'."""
    workspace, tasks_root, _repo_root = _seed_conflict_repo(
        tmp_path, branch_content="branch\n", main_content="main\n", max_attempts=3,
    )
    backend = _RefusingBackend()
    monkeypatch.setattr(backends_mod, "require_backend", lambda _name: backend)
    monkeypatch.setattr(backends_mod, "get_backend", lambda _name=None: backend)

    events: list = []
    result = resolve_task(
        workspace, REPO, tasks_root, "10.hello", "hello world", emit=events.append
    )
    assert not result.success
    assert backend.calls == 1
    assert result.failure_kind == "backend_unavailable"
    assert "claude_billing=api" in (result.error or "")
    worktree = workspace / ".worktrees" / REPO / "10.hello"
    assert not worktree.exists() or not rebase_in_progress(worktree)


class _TelemetryResolvingBackend(_StubBackend):
    def run(self, spec, emit_log, should_abort, on_worker_start=None) -> WorkerResult:
        super().run(spec, emit_log, should_abort, on_worker_start)
        return WorkerResult(
            returncode=0, billing="subscription", cost_usd=0.25, turns=3,
            input_tokens=100, output_tokens=20, usage={"input_tokens": 100},
        )


def test_resolve_result_carries_the_agent_telemetry(tmp_path: Path, monkeypatch) -> None:
    """The resolver agent's spawn-time billing and cost ride the TaskResult so
    the resolve attempt row is attributed like every other run."""
    workspace, tasks_root, _repo_root = _seed_conflict_repo(
        tmp_path, branch_content="branch\n", main_content="main\n",
    )
    def _resolver(cwd: Path) -> None:
        (Path(cwd) / "shared.txt").write_text("resolved\n")
        subprocess.run(
            ["git", "add", "shared.txt"], cwd=cwd, check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "rebase", "--continue"],
            cwd=cwd, check=True, capture_output=True,
            env={**os.environ, "GIT_EDITOR": "true"},
        )

    backend = _TelemetryResolvingBackend(_resolver)
    monkeypatch.setattr(backends_mod, "require_backend", lambda _name: backend)
    monkeypatch.setattr(backends_mod, "get_backend", lambda _name=None: backend)

    result = resolve_task(
        workspace, REPO, tasks_root, "10.hello", "hello world", emit=lambda _e: None
    )
    assert result.success, result.error
    assert result.billing == "subscription"
    assert result.cost_usd == 0.25
    assert result.turns == 3


# --------------------------------------------------------------------------- #
# Branches with nothing left to land
# --------------------------------------------------------------------------- #


def _resolve(workspace: Path, tasks_root: Path, **kw):
    return resolve_task(
        workspace, REPO, tasks_root, "10.hello", "hello world",
        emit=lambda _e: None, **kw,
    )


def _brief(tasks_root: Path) -> Path:
    return tasks_root / "main" / "10.hello.md"


def test_a_change_already_on_main_completes_the_task(tmp_path: Path) -> None:
    workspace, tasks_root, repo_root = _full(tmp_path, tasks={"10.hello": "Do it."})
    _commit_work_on_branch(workspace, REPO, "10.hello")
    (repo_root / "new_file.py").write_text("print('hello')\n")
    git_commit_all(repo_root, "someone else lands the same change")
    tip = git(repo_root, "rev-parse", "main")

    result = _resolve(workspace, tasks_root)

    assert result.success and result.commit_sha is None
    assert "already on main" in result.result_line
    assert git(repo_root, "rev-parse", "main") == tip
    assert not _brief(tasks_root).exists()
    assert "task-local/main/10.hello" not in git(repo_root, "branch")


def test_a_branch_without_changes_is_reported_and_keeps_its_brief(tmp_path: Path) -> None:
    workspace, tasks_root, repo_root = _full(tmp_path, tasks={"10.hello": "Do it."})
    setup_worktree(workspace, REPO, "10.hello")

    result = _resolve(workspace, tasks_root)

    assert not result.success
    assert "no changes of its own" in result.result_line
    assert _brief(tasks_root).exists()
    assert "task-local/main/10.hello" in git(repo_root, "branch")


def test_a_branch_whose_commits_cancel_out_is_not_called_done(tmp_path: Path) -> None:
    workspace, tasks_root, _repo_root = _full(tmp_path, tasks={"10.hello": "Do it."})
    worktree = _commit_work_on_branch(workspace, REPO, "10.hello")
    git(worktree, "rm", "new_file.py")
    git(worktree, "commit", "-m", "undo")

    assert not _resolve(workspace, tasks_root).success
    assert _brief(tasks_root).exists()


def test_a_resolver_that_drops_the_work_stops_after_one_attempt(
    tmp_path: Path, monkeypatch
) -> None:
    workspace, tasks_root, repo_root = _seed_conflict_repo(
        tmp_path, branch_content="branch\n", main_content="main\n", max_attempts=2,
    )

    def _take_main(cwd: Path) -> None:
        git(cwd, "checkout", "--ours", "shared.txt")
        git(cwd, "add", "shared.txt")
        subprocess.run(
            ["git", "-c", "core.editor=true", "rebase", "--skip"],
            cwd=cwd, check=True, capture_output=True,
        )

    stub = _StubBackend(_take_main)
    monkeypatch.setattr(backends_mod, "get_backend", lambda *_a, **_k: stub)

    result = _resolve(workspace, tasks_root)

    assert not result.success and stub.calls == 1
    assert "kept none of the task's changes" in result.result_line
    assert _brief(tasks_root).exists()


def test_repair_touches_only_the_files_the_branch_changed(tmp_path: Path) -> None:
    workspace, _tasks_root, repo_root = _full(tmp_path, tasks={"10.hello": "Do it."})
    (repo_root / "untouched.py").write_text("x = {  'a':1 }\n")
    git_commit_all(repo_root, "unformatted file on main")
    worktree = setup_worktree(workspace, REPO, "10.hello")
    (worktree / "mine.py").write_text("y = {  'b':2 }\n")
    git(worktree, "add", "mine.py")
    git(worktree, "commit", "-m", "work")
    if not (worktree / ".venv").exists():
        (worktree / ".venv" / "bin").mkdir(parents=True)
    ruff = worktree / ".venv" / "bin" / "ruff"
    if not ruff.exists():
        ruff.symlink_to(Path(sys.executable).parent / "ruff")

    attempt_repair(
        worktree, subprocess.CompletedProcess([], 1, "", ""), validate_cmd=["true"],
    )

    assert (worktree / "mine.py").read_text() == 'y = {"b": 2}\n'
    assert git(worktree, "diff", "--name-only", "main", "--", "*.py") == "mine.py"
