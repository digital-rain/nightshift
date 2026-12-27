"""Work-order assembly — the JSON contract handed to a polling worker.

Split out of ``manager/api_worker.py`` in Phase 7 (module-size seam): these
helpers are pure functions of the content store + manager config, with no
endpoint or store wiring.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from nightshift import janitor
from nightshift import playlists as playlists_mod
from nightshift.config.manager import ManagerConfig
from nightshift.docs_resolve import (
    DocsBlocked,
    render_docs_pin,
    resolve_task_docs,
)
from nightshift.manager.scheduler import (
    TaskCandidate,
    parse_required_mcps,
    queue_label,
)
from nightshift.preflight import resolve_preflight_cmd
from nightshift.queue_config import (
    ci_monitoring_enabled,
    format_validate_cmd,
    resolve_validate_cmd,
)
from nightshift.spawn_daily import (
    is_completed,
    is_disabled,
    is_failed,
    is_quarantined,
    load_queue_config,
    resolve_config,
    split_frontmatter,
)
from nightshift.task_files import (
    read_artifacts,
    resolve_title,
    split_notes,
    split_original,
)
from nightshift.workflows import (
    StepKind,
    WorkflowDef,
    resolve_prompt_text,
    step_max_turns,
)


# Internal keys stashed on a work order for ``_lease_and_build`` to consume
# and strip before returning the order to the worker. Keeps pin persistence
# out of the pure work-order builder while satisfying the "one call site
# resolves docs" invariant.
_DOCS_PIN_KEY = "_docs_pin"
_DOCS_PIN_DIRTY_KEY = "_docs_pin_dirty"


__all__ = [
    "DocsBlocked",
    "_DOCS_PIN_DIRTY_KEY",
    "_DOCS_PIN_KEY",
    "build_work_order",
    "open_ci_fix_briefs",
    "task_meta",
]


def task_meta(tasks_root: Path, task: str, queue: str | None) -> dict[str, Any]:
    """A task's frontmatter from the content store ({} for a missing brief)."""
    path = tasks_root / playlists_mod.tasks_rel(queue) / f"{task}.md"
    try:
        return split_frontmatter(path.read_text(errors="replace"))[0]
    except OSError:
        return {}


def red_repos(
    tasks_root: Path, queues: Iterable[str | None], ci_rows: dict[str, dict[str, Any]],
) -> set[str]:
    """The repos whose failing CI gates dispatch: recorded red, and monitored by
    at least one queue right now."""
    monitored: set[str] = set()
    for queue in queues:
        config = load_queue_config(tasks_root, playlists_mod.tasks_rel(queue))
        if ci_monitoring_enabled(config) and config.get("repo"):
            monitored.add(config["repo"])
    return {r for r, row in ci_rows.items() if row.get("state") == "red" and r in monitored}


def is_ci_fix_task(
    tasks_root: Path, cand: TaskCandidate, ci_rows: dict[str, dict[str, Any]]
) -> bool:
    """Is ``cand`` the CI-resolution brief its repo's gate must let through?

    Matching on the task name alone would also exempt a same-stem brief in a
    *different* queue bound to the same red repo, so the brief's own
    ``kind: ci_resolution`` tag (written by :func:`_tag_ci_resolution` at spawn
    time, in the spawn queue only) is what settles it.
    """
    row = ci_rows.get(cand.repo or "") or {}
    if not cand.repo or not row.get("fix_task") or cand.task != row["fix_task"]:
        return False
    meta = task_meta(tasks_root, cand.task, cand.queue)
    return meta.get("kind") == "ci_resolution" and meta.get("repo") == cand.repo


def open_ci_fix_briefs(
    tasks_root: Path, repo: str, queues: Iterable[str | None]
) -> list[tuple[str, str | None]]:
    """Every *outstanding* CI-resolution brief for ``repo``, as (task, queue).

    "Outstanding" means the brief is on disk and could still be dispatched:
    completed, quarantined, failed and disabled briefs are excluded, because a
    brief in any of those states will never run and treating it as outstanding
    would wedge the gate shut — a red repo with a quarantined fix brief would
    suppress every future spawn and could never go green again.

    Identity is the brief's own ``kind: ci_resolution`` + ``repo:`` frontmatter
    (written by the reconciler at spawn time), not its stem: the stem carries a
    sha, and the whole point of this scan is to find fixes filed against a
    *different* sha than the one currently red.

    Sorted by (queue, task) so callers that adopt "the" open brief are
    deterministic.
    """
    out: list[tuple[str, str | None]] = []
    for queue in queues:
        tasks_dir = tasks_root / playlists_mod.tasks_rel(queue)
        if not tasks_dir.is_dir():
            continue
        for path in tasks_dir.glob("*.md"):
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            meta = split_frontmatter(text)[0] if text.startswith("---") else {}
            if meta.get("kind") != "ci_resolution" or meta.get("repo") != repo:
                continue
            if (
                is_completed(meta)
                or is_quarantined(meta)
                or is_failed(meta)
                or is_disabled(meta)
            ):
                continue
            out.append((path.stem, queue))
    return sorted(out, key=lambda pair: (queue_label(pair[1]), pair[0]))


def build_work_order(
    workspace: Path,
    tasks_root: Path,
    task: str,
    queue: str | None,
    repo: str,
    lease_id: str,
    run_id: str,
    base_ref: str | None,
    cfg: ManagerConfig,
    workflow_defs: dict[str, WorkflowDef] | None = None,
) -> dict[str, Any]:
    """Assemble the JSON work order handed to a worker.

    The brief is read from the content store (``tasks_root``) and its body is
    embedded (frontmatter stripped) so the brief never enters the target repo.
    Every path is **workspace-relative**: ``repo`` is a bare child name and
    ``task_path`` is ``<tasks_repo>/<queue>/<task>.md``. ``base_ref`` is the
    target repo's canonical HEAD. Landing policy (landing/automerge/draft) and
    backend choice are intentionally *not* included — landing is manager-side,
    backend is worker-owned.
    """
    tasks_rel = playlists_mod.tasks_rel(queue)
    tasks_repo = tasks_root.name
    path = tasks_root / tasks_rel / f"{task}.md"
    text = path.read_text(errors="replace") if path.exists() else ""
    meta, body = split_frontmatter(text)
    # Workers only ever see the effective brief: notes and the preserved
    # pre-enhancement original are operator-side context, not spec.
    body, _original = split_original(body)
    body, notes = split_notes(body)
    merged = resolve_config(workspace, tasks_root, tasks_rel)

    model = meta.get("model") or cfg.default_model
    raw_turns = meta.get("turns", merged.get("max_turns"))
    validate_argv = resolve_validate_cmd(merged)
    preflight_argv = resolve_preflight_cmd(merged)
    config_blob = {
        "model": str(model).strip() or cfg.default_model,
        "validate": merged.get("validate"),
        "validate_cmd": format_validate_cmd(validate_argv),
        # Environment preflight (default `uv sync --frozen`); empty string in a
        # queue's config opts out. Formatted like validate_cmd for the worker.
        "preflight": merged.get("preflight"),
        "preflight_cmd": format_validate_cmd(preflight_argv),
        "diff_cap_lines": merged.get("diff_cap_lines"),
        "forbidden_paths": merged.get("forbidden_paths"),
        "max_turns": int(raw_turns) if raw_turns is not None else None,
        # MCP connectors the brief declares (informational for the worker; the
        # manager already routed to a worker that advertises this superset).
        "required_mcps": list(parse_required_mcps(meta)),
        # WIP namespace the worker publishes its cross-machine branch under. The
        # worker never reads the centralized config, so the manager hands it the
        # operator-configured prefix here (co-located workers ignore it).
        "wip_ref_prefix": cfg.wip_ref_prefix,
        # Ralph-loop mode: when true, the worker uses the iterative ralph-loop
        # prompt instead of the standard single-pass nightshift-local prompt.
        "loop": bool(meta.get("loop", False)),
        "loop_max_iterations": int(meta.get("loop_max_iterations", 0)),
        # Split (decomposition) mode: the worker writes subtask briefs into a
        # dedicated split output directory instead of implementing directly.
        "split": bool(meta.get("split", False)),
    }

    # Workflow block (§6.2): a workflow task's work order embeds the current
    # step's routing metadata + this step's declared input artifacts, and the
    # step's model/max_turns override the blob's.
    wf_name = str(meta.get("workflow") or "").strip()
    if workflow_defs and wf_name and wf_name in workflow_defs:
        wf = workflow_defs[wf_name]
        step_id = str(meta.get("workflow_step") or "").strip() or wf.first.id
        if wf.has_step(step_id):
            step = wf.step(step_id)
            artifacts = read_artifacts(
                tasks_root, task, step.inputs, tasks_rel=tasks_rel,
            )
            wf_block: dict[str, Any] = {
                "name": wf_name,
                "step": step.id,
                "kind": step.kind.value,
                "role": step.role,
                "artifacts": artifacts,
                "signals": list(step.signals.keys()),
            }
            if step.kind is StepKind.DOC:
                wf_block["prompt"] = step.prompt
                wf_block["output"] = step.output
                # Prompt custody (workflow-editor spec §4): the body is
                # resolved manager-side (operator file wins over the shipped
                # asset) and rides the order, so remote workers never need a
                # view of the manager's ``.nightshift/``. When resolution
                # fails the key is omitted and the worker falls back to its
                # own asset() read.
                prompt_text = resolve_prompt_text(workspace, step.prompt or "")
                if prompt_text is not None:
                    wf_block["prompt_text"] = prompt_text
            config_blob["workflow"] = wf_block
            # A split step reuses the worker's decomposition path.
            if step.kind is StepKind.SPLIT:
                config_blob["split"] = True
            # The step's max_turns overrides the inherited blob value.
            config_blob["max_turns"] = step_max_turns(step, config_blob["max_turns"])

    # Janitor or Quant review run: the manager picks what to review and says what is already
    # filed. The standing instructions ride along, like a workflow prompt, so an
    # operator's copy reaches every worker.
    if reviewer := janitor.reviewer_of_run(meta):
        config_blob["model"] = janitor.run_models(cfg)[reviewer.id]
        config_blob["janitor"] = janitor.work_block(
            tasks_root, tasks_rel, repo,
            resolve_prompt_text(workspace, reviewer.prompt) or "",
            survey=meta.get(janitor.SURVEY_KEY) is True,
            review_texts={
                review: resolve_prompt_text(workspace, f"janitor-{review}.md") or ""
                for review in reviewer.reviews
            },
            reviewer=reviewer,
        )

    # Docs resolution pass (spec §3.1 / plan phase 2). A task with neither
    # ``docs:`` nor ``attachments:`` in frontmatter must produce a work order
    # byte-identical to today — ``resolve_task_docs`` returns an empty result
    # for that case and we skip touching ``config_blob``. On authoring or
    # environment errors ``DocsBlocked`` is raised so ``_lease_and_build`` can
    # hold the task and never issue a lease. On success, pin-only entries land
    # in ``config_blob["docs"]`` and pin-update state is stashed on the order
    # for the caller to persist through the tasks-repo executor.
    workflow_step_id: str | None = None
    if isinstance(config_blob.get("workflow"), dict):
        workflow_step_id = config_blob["workflow"].get("step") or None
    docs_result = resolve_task_docs(
        workspace=workspace,
        tasks_root=tasks_root,
        task=task,
        queue=queue,
        repo=repo,
        base_ref=base_ref,
        meta=meta,
        merged_config=merged,
        workflow_step_id=workflow_step_id,
        task_file_text=text,
    )
    if docs_result.blocked_reason is not None:
        raise DocsBlocked(docs_result.blocked_reason)
    if docs_result.entries:
        config_blob["docs"] = list(docs_result.entries)

    order = {
        "lease_id": lease_id,
        "run_id": run_id,
        "task": task,
        "queue": queue_label(queue),
        "priority": int(meta.get("priority", 5)) if str(meta.get("priority", "")).strip() != "" else 5,
        "title": resolve_title(task, meta),
        "body": body.strip(),
        "notes": notes.strip() or None,
        # Whether this brief went through the enhance-on-create pass; carried
        # onto the attempt row so outcomes can be compared enhanced-vs-raw.
        "enhanced": bool(meta.get("enhanced", False)),
        # The brief's classification ("ci_resolution" for the CI gate's
        # auto-spawned fixes, else None). The manager reads this straight off
        # the same frontmatter when it opens the attempt; it rides the order so
        # the worker can stamp its *local* history row too -- without it the
        # worker UI's Stats page cannot tell reactive fix work from ordinary
        # throughput, and its CI cards stay empty.
        "kind": (str(meta.get("kind")).strip() or None) if meta.get("kind") else None,
        "repo": repo,
        "task_path": f"{tasks_repo}/{tasks_rel}/{task}.md",
        "base_ref": base_ref,
        "config": config_blob,
    }
    # Stash pin state for the caller to persist and strip. Only present when a
    # rewrite is required (or a full clear is needed — e.g. the operator
    # removed the last docs entry so the map should be empty).
    if docs_result.pin_dirty or (
        docs_result.pin and "docs_pin" not in meta
    ):
        order[_DOCS_PIN_KEY] = render_docs_pin(docs_result.pin) if docs_result.pin else None
        order[_DOCS_PIN_DIRTY_KEY] = True
    return order
