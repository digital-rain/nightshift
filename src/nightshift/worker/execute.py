"""Per-task execution — the worker half of the old ``engine.run_task``.

Composes the engine's existing primitives (worktree setup, backend dispatch,
validate) but **stops before landing**: a successful run leaves a committed task
branch for the manager to squash. The worker's single outward action is to
submit; it never squashes to ``main`` itself.

Outcomes (the unified :class:`nightshift.lifecycle.Outcome`):

* ``completed`` + ``landable=True``  — validated commit(s) on the branch (kept).
* ``completed`` + ``landable=False`` — worker produced no commit (nothing to land).
* ``blocked``                        — the agent emitted ``NIGHTSHIFT_BLOCKED:``
  and made no commits (an honest hold for the manager to record + a human/agent
  to resolve). No ``.BLOCKED`` file is written anywhere.
* ``aborted``                        — ``should_abort`` fired (the operator aborted
  the run): the child process is killed and the worktree and branch discarded.
* ``error``                          — worker/launch/validation failure (branch
  kept on validation failure so the work can be resolved).
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nightshift import janitor, playlists, repos
from nightshift.docs_resolve import DocumentUnavailable
from nightshift.git import GitError, GitRunner
from nightshift.git.transport import prepare_worktree_base, publish_task_branch
from nightshift.git.worktrees import has_commits as worktree_has_commits
from nightshift.git.worktrees import (
    link_worktree_artifacts,
    setup_worktree,
    teardown_worktree,
)
from nightshift.lifecycle import FailureKind, Outcome, RunStatus
from nightshift.model_id import split_model
from nightshift.preflight import (
    ensure_env_synced,
    ensure_node_modules_synced,
    preflight_cmd_from_blob,
    run_interruptible,
)
from nightshift.prompts import (
    build_doc_prompt,
    build_janitor_prompt,
    build_prompt,
    extract_blocked_reason,
    extract_result_line,
    extract_signal,
    worker_env,
)
from nightshift.queue_config import DEFAULT_VALIDATE_CMD, validate_cmd_from_blob
from nightshift.task_files import (
    materialize_artifacts,
    materialize_brief,
    materialize_docs,
    split_output_dir,
)
from nightshift.worker.config import WorkerConfig


# Phase callback: (phase) -> None, lets the loop mirror phase into local status.
PhaseCb = Callable[[str], None]
# Log callback: (line) -> None, streamed to the manager + local tail.
LogCb = Callable[[str], None]
# Abort check: () -> a reason once the run should stop, else None.
AbortCb = Callable[[], "str | None"]


def _materialize_order_docs(
    cfg: WorkerConfig,
    order: dict[str, Any],
    repo: str,
    task: str,
    queue: str | None,
) -> list[dict]:
    """Materialize the work order's ``config.docs`` pin-only entries.

    Returns the ``doc_files`` list the prompt header builder consumes: one
    dict per entry with ``label``/``path``/``media``/``range``. An empty
    ``config.docs`` (or no docs key) yields an empty list.

    Raises :class:`~nightshift.docs_resolve.DocumentUnavailable` when the
    caller must surface :class:`FailureKind.DOCUMENT_UNAVAILABLE`.
    """
    entries = list(order.get("config", {}).get("docs") or [])
    if not entries:
        return []
    # ``task_path`` is ``<tasks_repo>/<queue>/<task>.md`` — derive the tasks
    # repo checkout so path docs read via ``git cat-file`` from the target
    # repo object store, attachments from the tasks repo.
    tasks_repo = (order.get("task_path") or "").split("/", 1)[0]
    tasks_root = cfg.workspace / tasks_repo if tasks_repo else None
    materialised = materialize_docs(
        cfg.workspace, repo, task, entries,
        queue=queue,
        tasks_root=tasks_root,
        target_repo_root=cfg.workspace / repo,
    )
    doc_files: list[dict] = []
    for entry in entries:
        name = entry.get("name") or ""
        path = materialised.get(name)
        if path is None:
            continue
        doc_files.append({
            "label": entry.get("label") or name,
            "path": str(path),
            "media": entry.get("media") or "application/octet-stream",
            "range": entry.get("range"),
        })
    return doc_files


def _finish_landable(
    cfg: WorkerConfig,
    repo: str,
    task: str,
    queue: str | None,
    *,
    model: str,
    backend: str,
    result_line: str,
    tele: dict[str, Any],
    on_log: LogCb,
    wip_ref_prefix: str | None = None,
    validate_cmd: str | None = None,
    worktree: str | None = None,
    signal: str | None = None,
) -> Outcome:
    """Finalize a validated (landable) run.

    Cross-machine (a rendezvous remote is configured): publish the task branch to
    it and report ``(branch_ref, head_sha)`` so the manager can fetch + verify +
    land. A push failure lands nothing (``status="error"``, ``publish_failed``)
    and the caller keeps the worktree for a retry. Co-located (no remote):
    publish nothing and leave the branch for the manager to squash from the
    shared workspace — today's behavior.
    """
    if not cfg.rendezvous_remote:
        return Outcome(
            status=RunStatus.COMPLETED,
            result_line=result_line,
            landable=True,
            model=model,
            backend=backend,
            validate_cmd=validate_cmd,
            worktree=worktree,
            signal=signal,
            **tele,
        )
    try:
        branch_ref, head_sha = publish_task_branch(
            cfg.workspace,
            repo,
            task,
            cfg.rendezvous_remote,
            queue=queue,
            prefix=wip_ref_prefix,
        )
    except RuntimeError as exc:
        on_log(f"  publish to rendezvous remote failed: {exc}\n")
        return Outcome(
            status=RunStatus.ERROR,
            result_line="publish failed",
            landable=False,
            model=model,
            backend=backend,
            failure_kind=FailureKind.PUBLISH_FAILED,
            failure_reason=str(exc),
            validate_cmd=validate_cmd,
            worktree=worktree,
            **tele,
        )
    on_log(f"  published {branch_ref} ({head_sha[:8]}) to {cfg.rendezvous_remote}\n")
    return Outcome(
        status=RunStatus.COMPLETED,
        result_line=result_line,
        landable=True,
        model=model,
        backend=backend,
        branch_ref=branch_ref,
        head_sha=head_sha,
        validate_cmd=validate_cmd,
        worktree=worktree,
        signal=signal,
        **tele,
    )


@dataclass(frozen=True)
class _ReadOnlyRun:
    """What differs between the runs that return a document instead of commits."""

    what: str                 # names the run in log and error lines
    files: dict[str, str]     # texts the agent gets beside its brief
    output: str               # suffix of the output path; a directory if no "."
    prompt: Callable[..., str]
    # (output path, commit, signal) -> Outcome fields; ValueError if unusable.
    read: Callable[[Path, str, str | None], dict[str, Any]]


def _doc_step(task: str, workflow: dict[str, Any]) -> _ReadOnlyRun:
    """A workflow doc step (spec §7.1): one markdown document."""
    def prompt(*, task_file: str, files: dict[str, str], output: str, doc_files: Any) -> str:
        return build_doc_prompt(
            task,
            prompt_asset=workflow["prompt"],
            task_file=task_file,
            artifact_files=files,
            output_file=output,
            prompt_text=workflow.get("prompt_text"),
            doc_files=doc_files,
        )

    def read(path: Path, commit: str, signal: str | None) -> dict[str, Any]:
        document = path.read_text(errors="replace") if path.is_file() else ""
        if not document.strip():
            raise ValueError("doc step produced no document")
        line = f"doc step '{workflow.get('step', '')}' produced '{workflow.get('output', '')}'"
        if signal:
            line += f" (signal: {signal})"
        return {"result_line": line, "document": document, "signal": signal}

    return _ReadOnlyRun(
        "doc step", workflow.get("artifacts") or {}, "output.md", prompt, read
    )


def _janitor_run(block: dict[str, Any]) -> _ReadOnlyRun:
    """A Janitor run: a report and its findings, in a directory. It is checked
    here as well as by the manager, so a mistake shows in this run's log."""
    filed = "\n".join(
        f"- [{item['state']}] {item['title']}"
        + (f" ({', '.join(item['locations'])})" if item["locations"] else "")
        for item in block["filed"]
    )

    def prompt(*, task_file: str, files: dict[str, str], output: str, doc_files: Any) -> str:
        return build_janitor_prompt(
            block, files=files, output_dir=output, doc_files=doc_files
        )

    def read(path: Path, commit: str, signal: str | None) -> dict[str, Any]:
        report = {**janitor.read_report(path), "commit": commit}
        checked = janitor.check_report(report, block)
        shutil.rmtree(path, ignore_errors=True)
        found = len(report["findings"])
        by_review = ", ".join(
            f"{count} {review}" for review in janitor.REVIEWS
            if (count := sum(f.review == review for f in checked.findings))
        )
        line = (
            f"survey: {len(report.get('add') or [])} "
            f"{'new ' if block.get('rescan') else ''}rows" if block["survey"]
            else f"reviewed {', '.join(r['name'] for r in block['rows'])}: "
            f"{found} finding{'' if found == 1 else 's'}"
            + (f" ({by_review})" if by_review else "")
        )
        return {"result_line": line, "janitor": report}

    return _ReadOnlyRun(
        "janitor run", {"filed": filed or "Nothing."}, "output", prompt, read
    )


def _execute_read_only(
    cfg: WorkerConfig,
    order: dict[str, Any],
    run: _ReadOnlyRun,
    *,
    repo: str,
    task: str,
    queue: str | None,
    model: str,
    provider: str,
    backend: Any,
    bare_model: str,
    wt_path: str,
    config_blob: dict[str, Any],
    on_phase: PhaseCb,
    on_log: LogCb,
    fail: Callable[..., Outcome],
    should_abort: AbortCb,
    abort_outcome: Callable[[], Outcome | None],
    on_session: Callable[[str], None] | None = None,
) -> Outcome:
    """Run a workflow doc step or a Janitor run: a throwaway read-only worktree
    at ``base_ref``, torn down **unconditionally**. The agent explores and writes
    its result to the output path; nothing is validated, published, or landed.
    Returns a completed Outcome carrying the result, or a typed failure."""
    from nightshift.backends import CONFIG_FAILED, LAUNCH_FAILED, WorkerSpec

    workspace = cfg.workspace

    # Tool-capable backends only — the run needs an agent that explores a
    # worktree and writes a file (spec §7.1). A tool-less backend is an
    # environment failure (RETRY_ELSEWHERE), not a burned attempt.
    if not getattr(backend, "tool_capable", False):
        return fail(
            FailureKind.BACKEND_UNAVAILABLE,
            f"{run.what} requires a tool-capable backend",
        )

    on_phase("worker")
    scratch = materialize_brief(workspace, repo, task, order["body"], queue=queue)
    artifact_files = {
        name: str(path)
        for name, path in materialize_artifacts(
            workspace, repo, task, run.files, queue=queue
        ).items()
    }
    # The output is a run-scratch sibling of the worktree (outside it).
    from nightshift.git.worktrees import queue_slug

    output_path = (
        workspace / ".worktrees" / repo
        / f"task-local-{queue_slug(queue)}-{task}.{run.output}"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.is_dir():
        shutil.rmtree(output_path)
    output_path.unlink(missing_ok=True)
    if "." not in run.output:
        output_path.mkdir()

    # Cut the worktree exactly as the code path does, but tear it down
    # unconditionally (no preserve flag on this path).
    base: str | None = None
    if cfg.rendezvous_remote:
        base = prepare_worktree_base(
            workspace, repo, cfg.rendezvous_remote, order.get("base_ref")
        )
    try:
        wt_dir = setup_worktree(workspace, repo, task, queue=queue, base=base)
    except GitError as exc:
        return fail(
            FailureKind.WORKTREE_FAILED, str(exc), line="worktree setup failed",
        )

    # Reference docs (spec §3.2) materialize from the target repo's object
    # store (path docs; ``prepare_worktree_base`` has fetched them) and the
    # tasks repo checkout (attachments). Sha-verify failure surfaces as a
    # DOCUMENT_UNAVAILABLE (environment) failure.
    try:
        doc_files = _materialize_order_docs(cfg, order, repo, task, queue)
    except DocumentUnavailable as exc:
        teardown_worktree(workspace, repo, task, queue=queue)
        return fail(FailureKind.DOCUMENT_UNAVAILABLE, str(exc))

    commit = GitRunner(Path(wt_dir)).out("rev-parse", "HEAD") or ""
    captured: list[str] = []

    def capture_log(line: str) -> None:
        captured.append(line)
        on_log(line)

    try:
        prompt = run.prompt(
            task_file=str(scratch), files=artifact_files,
            output=str(output_path), doc_files=doc_files or None,
        )
        env = worker_env(wt_dir)
        max_turns = config_blob.get("max_turns")
        spec = WorkerSpec(
            task=task,
            prompt=prompt,
            model=bare_model,
            max_turns=int(max_turns) if max_turns is not None else None,
            cwd=wt_dir,
            env=env,
            config=config_blob,
            timeout=cfg.model_timeout_seconds or None,
        )
        on_log(f"  running {run.what} [{provider}] ({bare_model})...\n")
        result = backend.run(spec, capture_log, should_abort)
        if on_session and result.session_id:
            on_session(result.session_id)

        tele: dict[str, Any] = {
            "turns": result.turns,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "cache_read_input_tokens": result.cache_read_input_tokens,
            "cache_creation_input_tokens": result.cache_creation_input_tokens,
            "usage": result.usage,
            "cost_usd": result.cost_usd,
            "billing": result.billing,
        }

        if (stopped := abort_outcome()) is not None:
            return stopped.model_copy(update=tele)
        if result.returncode == LAUNCH_FAILED:
            return fail(
                FailureKind.WORKER_LAUNCH, result.error,
                line="worker executable not found",
            )
        if result.returncode == CONFIG_FAILED:
            # This box's declared config refused the run before any spawn — an
            # environment fault, retried elsewhere, never counted on the task.
            return fail(
                FailureKind.BACKEND_UNAVAILABLE, result.error,
                line="backend configuration error",
            )

        captured_text = "".join(captured)
        step_signal = extract_signal(captured_text)
        blocked_reason = extract_blocked_reason(captured_text)
        if blocked_reason:
            return Outcome(
                status=RunStatus.BLOCKED,
                result_line=f"blocked: {blocked_reason}",
                landable=False,
                model=model,
                backend=provider,
                failure_kind=FailureKind.BLOCKED,
                failure_reason=blocked_reason,
                worktree=wt_path,
                **tele,
            )

        if result.returncode != 0:
            reason = result.error or f"{run.what} [{provider}] exited {result.returncode}"
            return Outcome(
                status=RunStatus.ERROR,
                result_line=reason.splitlines()[0][:120] if reason else f"{run.what} failed",
                landable=False,
                model=model,
                backend=provider,
                failure_kind=FailureKind.WORKER_ERROR,
                failure_reason=reason,
                worktree=wt_path,
                **tele,
            )

        try:
            fields = run.read(output_path, commit, step_signal)
        except (ValueError, OSError) as exc:
            return fail(FailureKind.WORKER_ERROR, str(exc)).model_copy(update=tele)
        return Outcome(
            status=RunStatus.COMPLETED,
            landable=False,
            model=model,
            backend=provider,
            worktree=wt_path,
            **fields,
            **tele,
        )
    finally:
        # Unconditional teardown — the run is read-only; nothing is preserved.
        teardown_worktree(workspace, repo, task, queue=queue)


def execute_work_order(
    cfg: WorkerConfig,
    order: dict[str, Any],
    *,
    on_phase: PhaseCb,
    on_log: LogCb,
    on_session: Callable[[str], None] | None = None,
    should_abort: AbortCb = lambda: None,
) -> Outcome:
    """Run one work order to a landable (or failed) state. Never touches main.

    ``on_session`` (optional) receives the backend's session id when one is
    parseable — the worker-local resume hint (spec §7.5). It never rides the
    outcome (nothing crosses the wire). ``should_abort`` stops the run at any
    point; it is checked before a phase's result is read, because a killed phase
    looks like a failed one, or like a finished one."""
    from nightshift.backends import (
        CONFIG_FAILED,
        LAUNCH_FAILED,
        WorkerSpec,
        require_backend,
    )
    from nightshift.git.worktrees import worktree_dir

    workspace = cfg.workspace
    task = order["task"]
    repo = order["repo"]
    # The work order carries the queue *label* ("main"/<name>); the engine's
    # worktree/brief helpers take the internal queue arg (main -> None).
    queue = playlists.queue_from_tasks_rel(order.get("queue") or "main")
    # This box owns its own claude CLI auth state, so the worker's declared
    # claude_billing is stamped over whatever the order's config carries: the
    # backend reads the mode from spec.config (see ClaudeCodeBackend).
    config_blob = {**order.get("config", {}), "claude_billing": cfg.claude_billing}
    validate_argv, validate_display = validate_cmd_from_blob(config_blob)
    prompt_validate = validate_display or DEFAULT_VALIDATE_CMD
    preflight_argv, preflight_display = preflight_cmd_from_blob(config_blob)

    # Resolve the worktree path early (deterministic from task/queue/repo) so
    # every outcome carries it — even early failures that never cut the worktree.
    wt_path = str(worktree_dir(workspace, repo, task, queue))

    # Progress snapshot the ``fail`` closure reads: refined as resolution and
    # execution advance so every failure carries whatever is known by then.
    model = str(config_blob.get("model") or "auto")
    provider = ""
    tele: dict[str, Any] = {}
    validate_ran: str | None = None

    def fail(kind: FailureKind, reason: str | None, *, line: str | None = None) -> Outcome:
        """The one failure constructor: status=error, nothing landable, and the
        current model/backend/telemetry/worktree snapshot attached."""
        return Outcome(
            status=RunStatus.ERROR,
            result_line=line if line is not None else (reason or ""),
            landable=False,
            model=model,
            backend=provider,
            failure_kind=kind,
            failure_reason=reason,
            validate_cmd=validate_ran,
            worktree=wt_path,
            **tele,
        )

    def abort_outcome() -> Outcome | None:
        if should_abort() is None:
            return None
        on_log("\n── aborted by operator ──\n")
        return Outcome(
            status=RunStatus.ABORTED,
            result_line="aborted by operator",
            landable=False,
            model=model,
            backend=provider,
            validate_cmd=validate_ran,
            worktree=wt_path,
            **tele,
        )

    resolved_model, model_error = cfg.resolve_model(config_blob.get("model"))
    if model_error:
        return fail(FailureKind.MODEL_UNAVAILABLE, model_error)
    assert resolved_model is not None
    model = resolved_model

    provider_name, bare_model = split_model(model)
    if provider_name is None:
        return fail(
            FailureKind.MODEL_UNAVAILABLE,
            f"model '{model}' is not provider-qualified (expected provider/model)",
        )
    provider = provider_name

    # Defensive availability guard.
    if not repos.repo_available(workspace, repo):
        return fail(
            FailureKind.REPO_UNAVAILABLE,
            f"repo '{repo}' is not available in the workspace",
        )

    try:
        backend = require_backend(provider)
    except KeyError:
        return fail(
            FailureKind.BACKEND_UNAVAILABLE,
            f"unknown provider '{provider}' in model '{model}'",
        )
    if not backend.available(config_blob):
        return fail(
            FailureKind.BACKEND_UNAVAILABLE,
            f"backend '{provider}' is not available on this worker",
        )

    workflow = config_blob.get("workflow") or {}
    sweep = config_blob.get("janitor")
    if sweep or workflow.get("kind") == "doc":
        return _execute_read_only(
            cfg, order, _janitor_run(sweep) if sweep else _doc_step(task, workflow),
            repo=repo, task=task, queue=queue,
            model=model, provider=provider, backend=backend, bare_model=bare_model,
            wt_path=wt_path, config_blob=config_blob,
            on_phase=on_phase, on_log=on_log, fail=fail,
            should_abort=should_abort, abort_outcome=abort_outcome,
            on_session=on_session,
        )

    on_phase("worker")
    scratch = materialize_brief(workspace, repo, task, order["body"], queue=queue)
    # Code/split steps materialize their declared input artifacts next to the
    # brief scratch and name them in the prompt header (spec §7.2).
    wf_artifacts = (config_blob.get("workflow") or {}).get("artifacts") or {}
    artifact_files: dict[str, str] = {}
    if wf_artifacts:
        artifact_files = {
            name: str(path)
            for name, path in materialize_artifacts(
                workspace, repo, task, wf_artifacts, queue=queue
            ).items()
        }
    is_split = bool(config_blob.get("split", False))
    sdir: str | None = None
    if is_split:
        sdir_path = split_output_dir(workspace, repo, task, queue=queue)
        sdir_path.mkdir(parents=True, exist_ok=True)
        sdir = str(sdir_path)
    # None → setup_worktree cuts from canonical main (not a possibly-behind HEAD).
    base: str | None = None
    if cfg.rendezvous_remote:
        base = prepare_worktree_base(
            workspace, repo, cfg.rendezvous_remote, order.get("base_ref")
        )
    try:
        wt_dir = setup_worktree(workspace, repo, task, queue=queue, base=base)
    except GitError as exc:
        # A failed `worktree add` is task-fatal but typed — never a raw traceback.
        return fail(
            FailureKind.WORKTREE_FAILED,
            str(exc),
            line="worktree setup failed",
        )
    cut_at = GitRunner(Path(wt_dir)).out("rev-parse", "HEAD")
    # Reference docs (spec §3.2). Materialise *after* the worktree is cut so
    # the target repo's object store is populated by ``prepare_worktree_base``
    # (fetch on remote workers; a no-op on co-located).
    try:
        doc_files = _materialize_order_docs(cfg, order, repo, task, queue)
    except DocumentUnavailable as exc:
        teardown_worktree(workspace, repo, task, queue=queue)
        return fail(FailureKind.DOCUMENT_UNAVAILABLE, str(exc))
    preserve = False
    captured: list[str] = []

    def capture_log(line: str) -> None:
        captured.append(line)
        on_log(line)

    try:
        prompt = build_prompt(
            task,
            task_file=str(scratch),
            validate_cmd=prompt_validate,
            loop=bool(config_blob.get("loop", False)),
            loop_max_iterations=int(config_blob.get("loop_max_iterations", 0)),
            split=is_split,
            split_dir=sdir,
            artifact_files=artifact_files or None,
            doc_files=doc_files or None,
        )
        env = worker_env(wt_dir)

        # Environment preflight — before any model spend. Keep the worker's
        # shared venv in step with the committed lockfile so a dependency that
        # landed on another machine but is missing here fails cheaply *now*,
        # instead of after the agent runs, at validate time, as an import error.
        # Fast path is a fingerprint compare; a real change/miss self-heals via
        # ``uv sync --frozen`` (lockfile-exact). Runs against the repo root,
        # where the physical ``.venv`` lives (the worktree only symlinks it).
        if preflight_argv is not None:
            on_phase("preflight")
            on_log(f"  preflight: {preflight_display}...\n")
            pre = ensure_env_synced(
                workspace / repo,
                preflight_argv=preflight_argv,
                preflight_display=preflight_display,
                env=env,
                should_abort=should_abort,
            )
            if (stopped := abort_outcome()) is not None:
                return stopped
            if pre.synced:
                on_log("  preflight: environment synced to lockfile\n")
            if not pre.ok:
                return fail(
                    FailureKind.PREFLIGHT_FAILED,
                    pre.detail or f"{preflight_display} failed",
                    line="preflight failed (environment not provisioned)",
                )
            node = ensure_node_modules_synced(
                workspace / repo, Path(wt_dir), env=env, should_abort=should_abort
            )
            if (stopped := abort_outcome()) is not None:
                return stopped
            if not node.ok:
                return fail(
                    FailureKind.PREFLIGHT_FAILED,
                    node.detail,
                    line="preflight failed (node_modules not installed)",
                )
            if node.detail:
                on_log(f"  preflight: node_modules not checked: {node.detail}\n")
            if node.synced:
                on_log("  preflight: node_modules installed from package-lock.json\n")
                # A first install: the worktree was cut with nothing to link to.
                link_worktree_artifacts(workspace / repo, Path(wt_dir))
            # Back to the worker phase: without this the agent run below would
            # be shown (and timed — Outcome.timings) as "preflight".
            on_phase("worker")

        max_turns = config_blob.get("max_turns")
        spec = WorkerSpec(
            task=task,
            prompt=prompt,
            model=bare_model,
            max_turns=int(max_turns) if max_turns is not None else None,
            cwd=wt_dir,
            env=env,
            config=config_blob,
            timeout=cfg.model_timeout_seconds or None,
        )
        on_log(f"  running worker [{provider}] ({bare_model})...\n")
        result = backend.run(spec, capture_log, should_abort)
        if on_session and result.session_id:
            on_session(result.session_id)

        tele = {
            "turns": result.turns,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "cache_read_input_tokens": result.cache_read_input_tokens,
            "cache_creation_input_tokens": result.cache_creation_input_tokens,
            "usage": result.usage,
            "cost_usd": result.cost_usd,
            "billing": result.billing,
        }

        if (stopped := abort_outcome()) is not None:
            return stopped
        if result.returncode == LAUNCH_FAILED:
            return fail(
                FailureKind.WORKER_LAUNCH,
                result.error,
                line="worker executable not found",
            )
        if result.returncode == CONFIG_FAILED:
            # This box's declared config refused the run before any spawn — an
            # environment fault, retried elsewhere, never counted on the task.
            return fail(
                FailureKind.BACKEND_UNAVAILABLE, result.error,
                line="backend configuration error",
            )

        has_commits = worktree_has_commits(
            workspace, repo, task, queue=queue, base=cut_at,
        )

        captured_text = "".join(captured)
        step_signal = extract_signal(captured_text)
        blocked_reason = extract_blocked_reason(captured_text)
        if blocked_reason and not has_commits:
            return Outcome(
                status=RunStatus.BLOCKED,
                result_line=f"blocked: {blocked_reason}",
                landable=False,
                model=model,
                backend=provider,
                failure_kind=FailureKind.BLOCKED,
                failure_reason=blocked_reason,
                worktree=wt_path,
                **tele,
            )

        if result.returncode != 0:
            reason = (
                result.error or f"worker [{provider}] exited {result.returncode}"
            )
            return fail(
                FailureKind.WORKER_ERROR, reason, line=reason.splitlines()[0][:120]
            )

        if is_split:
            return Outcome(
                status=RunStatus.COMPLETED,
                result_line="decomposition run",
                landable=False,
                model=model,
                backend=provider,
                worktree=wt_path,
                signal=step_signal,
                **tele,
            )

        if not has_commits:
            # Whether the agent actually landed on main directly is the
            # manager's call (land()'s adopt phase) — the worker just reports
            # a completed run with nothing on its branch.
            return Outcome(
                status=RunStatus.COMPLETED,
                result_line="no changes produced (worker emitted output only)",
                landable=False,
                model=model,
                backend=provider,
                worktree=wt_path,
                signal=step_signal,
                **tele,
            )

        if validate_argv is None:
            preserve = True
            return _finish_landable(
                cfg,
                repo,
                task,
                queue,
                model=model,
                backend=provider,
                result_line="validation skipped (no validate command)",
                tele=tele,
                on_log=on_log,
                wip_ref_prefix=config_blob.get("wip_ref_prefix"),
                validate_cmd=None,
                worktree=wt_path,
                signal=step_signal,
            )
        on_phase("validate")
        on_log(f"  running {validate_display}...\n")
        validate_ran = validate_display
        validate = run_interruptible(
            validate_argv,
            cwd=wt_dir,
            env=env,
            should_abort=should_abort,
        )
        if (stopped := abort_outcome()) is not None:
            return stopped
        if validate.returncode != 0:
            preserve = True
            tail = (validate.stdout[-1500:] + "\n" + validate.stderr[-500:]).strip()
            on_log(f"\n── validate failed (exit {validate.returncode}) ──\n")
            if validate.stdout:
                on_log(validate.stdout[-3000:])
            if validate.stderr:
                on_log(validate.stderr[-1500:])
            on_log("\n── end validate output ──\n")
            result_line = extract_result_line(
                validate.stdout, validate.stderr,
            ) or "validate failed"
            return fail(FailureKind.VALIDATION_ERROR, tail, line=result_line)

        preserve = True
        return _finish_landable(
            cfg,
            repo,
            task,
            queue,
            model=model,
            backend=provider,
            result_line="validated",
            tele=tele,
            on_log=on_log,
            wip_ref_prefix=config_blob.get("wip_ref_prefix"),
            validate_cmd=validate_display,
            worktree=wt_path,
            signal=step_signal,
        )
    finally:
        if not preserve:
            teardown_worktree(workspace, repo, task, queue=queue)
