"""Task brief files — queue scans, CRUD on ``<tasks_root>/<queue>/*.md``,
run-scratch brief materialisation, and split (decomposition) harvest.

Moved verbatim from ``engine.py`` in Phase 3 of the rebuild-in-place migration.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from nightshift import playlists
from nightshift._paths import asset
from nightshift.git.store import commit_dispatch, commit_tasks
from nightshift.git.worktrees import queue_slug
from nightshift.prompts import QUANT, REVIEWS
from nightshift.queue_config import (
    apply_play_filter,
    load_order,
    order_stems,
    save_order,
)
from nightshift.spawn_daily import (
    find_autosplit_sources,
    is_completed,
    is_disabled,
    is_failed,
    is_quarantined,
    resolve_config,
    resolve_frontmatter,
    slugify,
    spawn_all,
    spawn_source,
    split_frontmatter,
    task_priority,
)


def resolve_title(task: str, meta: dict) -> str:
    """Resolve the display title from frontmatter or task name."""
    if "title" in meta:
        return meta["title"]
    return task


def review_of(meta: dict) -> str | None:
    """Which of :data:`REVIEWS`, or :data:`QUANT`, a finding or the task it
    became is from. None for the Janitor's first review."""
    return next((r for r in (QUANT, *REVIEWS) if meta.get(r) is True), None)


# Delimits the operator's original (pre-enhancement) brief at the END of a
# task file's body. Everything after this line, to EOF, is the original text
# as typed; everything before it is the effective brief the worker runs.
# Workers never see the original: build_work_order strips it from the body.
NOTES_MARKER = "<!-- nightshift:notes -->"
ORIGINAL_BRIEF_MARKER = "<!-- nightshift:original-brief -->"


def split_original(body: str) -> tuple[str, str]:
    """Split a brief body into ``(effective_brief, original_brief)``.

    The original-brief section is the tail of the body after
    :data:`ORIGINAL_BRIEF_MARKER`; a body without the marker has no original
    (``("", ...)`` empty second half). Both halves come back stripped.
    """
    if ORIGINAL_BRIEF_MARKER not in body:
        return body.strip(), ""
    brief, original = body.split(ORIGINAL_BRIEF_MARKER, 1)
    return brief.strip(), original.strip()


def split_notes(body: str) -> tuple[str, str]:
    """Split a brief body into ``(brief, notes)``.

    The notes section is the tail of the body after :data:`NOTES_MARKER`;
    a body without the marker has no notes (empty second half). Both halves
    come back stripped.
    """
    if NOTES_MARKER not in body:
        return body.strip(), ""
    brief, notes = body.split(NOTES_MARKER, 1)
    return brief.strip(), notes.strip()


def join_notes(body: str, notes: str) -> str:
    """Reassemble a brief body with its notes section.

    An empty ``notes`` yields just the body (no marker is written).
    """
    body = body.strip()
    notes = notes.strip()
    if not notes:
        return body
    return f"{body}\n\n{NOTES_MARKER}\n{notes}"


def join_original(body: str, original: str) -> str:
    """Reassemble a brief body with its original-brief tail section.

    An empty ``original`` yields just the body (no marker is written).
    """
    body = body.strip()
    original = original.strip()
    if not original:
        return body
    return f"{body}\n\n{ORIGINAL_BRIEF_MARKER}\n{original}"


def build_task_list(
    tasks_root: Path, task_arg: str, tasks_rel: str = "main"
) -> list[str]:
    """Build the ordered list of tasks to run for a queue.

    Autosplit dispatch (spawning subtasks, committing the daily queue to the
    content store) applies only to the default ``main`` queue; an alternate
    queue is a plain ordered set of its own `*.md` files.
    """
    is_main = tasks_rel == playlists.DEFAULT_QUEUE

    if task_arg != "all":
        if is_main:
            autosplit_sources = set(find_autosplit_sources(tasks_root, tasks_rel))
            if task_arg in autosplit_sources:
                result = spawn_source(
                    tasks_root, task_arg, write=True, tasks_rel=tasks_rel
                )
                if result and result.spawned:
                    commit_dispatch(tasks_root, tasks_rel)
                    return [t.name for t in result.spawned]
                return []
        return [task_arg]

    results = []
    if is_main:
        results = spawn_all(tasks_root, write=True, tasks_rel=tasks_rel)
        if results:
            commit_dispatch(tasks_root, tasks_rel)

    queue_names = live_ordered_queue(tasks_root, tasks_rel)
    spawned_names = [t.name for r in results for t in r.spawned]
    ordered = order_stems(
        tasks_root, list(set(queue_names) | set(spawned_names)), tasks_rel
    )
    # Re-apply the play-priority filter so freshly-spawned autosplit subtasks
    # (folded in via the union above) also respect the active filter.
    return apply_play_filter(tasks_root, ordered, tasks_rel)


def live_ordered_queue(tasks_root: Path, tasks_rel: str = "main") -> list[str]:
    """Read-only ordered scan of a queue's runnable task stems.

    Globs ``<tasks_root>/<tasks_rel>/*.md``, skips autosplit-source and disabled
    files, and returns the stems in the queue's configured order. This is the
    side-effect-free core of :func:`build_task_list` ("all") — no spawning, no
    commits — and is reused by the live re-scan in :func:`run_queue` (which calls
    it every iteration, so it must stay quiet and cheap).
    """
    tasks_dir = tasks_root / tasks_rel
    if not tasks_dir.exists():
        return []
    autosplit = find_autosplit_tasks(tasks_dir)
    queue_names: list[str] = []
    priorities: dict[str, int] = {}
    for p in tasks_dir.glob("*.md"):
        if p.stem in autosplit:
            continue
        text = p.read_text(errors="replace")
        meta = split_frontmatter(text)[0] if text.startswith("---") else {}
        if is_disabled(meta) or is_quarantined(meta) or is_completed(meta):
            continue
        queue_names.append(p.stem)
        priorities[p.stem] = task_priority(meta)
    ordered = order_stems(tasks_root, queue_names, tasks_rel, priorities=priorities)
    return apply_play_filter(tasks_root, ordered, tasks_rel, priorities=priorities)


def frontmatter_held_tasks(
    tasks_root: Path,
    tasks_rel: str = "main",
) -> list[dict[str, str]]:
    """Return quarantined and failed tasks from frontmatter for a queue.

    Used by ``/api/blocked`` to surface these tasks in the "needs attention"
    list without relying on the DB overlay.
    """
    tasks_dir = tasks_root / tasks_rel
    if not tasks_dir.exists():
        return []
    from nightshift import playlists

    queue = playlists.queue_from_tasks_rel(tasks_rel)
    queue_key = queue or ""
    out: list[dict[str, str]] = []
    for p in tasks_dir.glob("*.md"):
        text = p.read_text(errors="replace")
        meta = split_frontmatter(text)[0] if text.startswith("---") else {}
        if is_quarantined(meta):
            out.append(
                {
                    "queue": queue_key,
                    "task": p.stem,
                    "state": "quarantined",
                    "blocked_reason": meta.get("quarantine_reason", ""),
                }
            )
        elif is_failed(meta):
            out.append(
                {
                    "queue": queue_key,
                    "task": p.stem,
                    "state": "failed",
                    "blocked_reason": meta.get("failed_reason", ""),
                }
            )
    return out


def failed_tasks(tasks_root: Path, tasks_rel: str = "main") -> list[dict[str, str]]:
    """Return frontmatter-failed tasks for a queue as dicts with queue/task keys.

    Used by the Phase B retry logic to find tasks eligible for retry without
    relying on the DB overlay (frontmatter is the source of truth for failed).
    Sorted by stem so pick_retry gets a deterministic tiebreaker.
    """
    tasks_dir = tasks_root / tasks_rel
    if not tasks_dir.exists():
        return []
    from nightshift import playlists

    queue = playlists.queue_from_tasks_rel(tasks_rel)
    queue_key = queue or ""
    out: list[dict[str, str]] = []
    for p in sorted(tasks_dir.glob("*.md"), key=lambda p: p.stem):
        text = p.read_text(errors="replace")
        meta = split_frontmatter(text)[0] if text.startswith("---") else {}
        if is_failed(meta) and not is_quarantined(meta) and not is_completed(meta):
            out.append({"queue": queue_key, "task": p.stem, "state": "failed"})
    return out


def find_autosplit_tasks(tasks_dir: Path) -> set[str]:
    """Return stems of task files that have autosplit: true in frontmatter."""
    result: set[str] = set()
    for p in tasks_dir.glob("*.md"):
        text = p.read_text(errors="replace")
        if not text.startswith("---"):
            continue
        meta, _ = split_frontmatter(text)
        if meta.get("autosplit"):
            result.add(p.stem)
    return result


TASK_TEMPLATE = asset("templates", "task.md")


def render_new_brief(title: str, text: str, original: str | None = None) -> str:
    """The content of a new task file, from the template."""
    title_clean = title.strip()
    if not title_clean:
        raise ValueError("title is required")
    body = join_original(text.strip() or title_clean, original or "")
    content = TASK_TEMPLATE.read_text().replace(
        "title: short descriptive title for the PR", f"title: {title_clean}", 1
    )
    return content.replace("Task description goes here.", body, 1)


def create_task(
    tasks_root: Path,
    title: str,
    text: str,
    tasks_rel: str = "main",
    original: str | None = None,
) -> dict:
    """Create a new task file `<tasks_rel>/<slug(title)>.md` from the template.

    Tasks are no longer numbered: the filename is the slugified title and the
    new task is appended to the queue's `config.json` execution order (so it
    lands at the end of the queue, where the operator can drag it into place).

    ``original`` (the operator's pre-enhancement brief) is preserved verbatim
    below :data:`ORIGINAL_BRIEF_MARKER` at the end of the body; ``None``/empty
    writes no marker section (the pre-enhancement behavior, byte-for-byte).

    Raises ``ValueError`` for an empty title and ``FileExistsError`` if the
    target name is already taken.
    """
    content = render_new_brief(title, text, original)
    title_clean = title.strip()

    tasks_dir = tasks_root / tasks_rel
    tasks_dir.mkdir(parents=True, exist_ok=True)
    name = slugify(title_clean)
    dest = tasks_dir / f"{name}.md"
    if dest.exists():
        raise FileExistsError(name)

    dest.write_text(content)
    save_order(tasks_root, [*load_order(tasks_root, tasks_rel), name], tasks_rel)
    return {"task": name, "title": title_clean}


def delete_task(tasks_root: Path, task: str, tasks_rel: str = "main") -> dict:
    """Delete a queue task file ``<tasks_rel>/<task>.md``.

    Guards against path traversal: ``task`` must resolve to a direct child of
    the queue's tasks dir. Raises ``FileNotFoundError`` if there's no such task.
    Also removes the task's ``<task>.artifacts/`` directory if present (spec §5:
    workflow artifacts are deleted with the brief on operator delete — this
    endpoint does not go through :func:`drop_completed_task`).
    """
    tasks_dir = (tasks_root / tasks_rel).resolve()
    dest = (tasks_dir / f"{task}.md").resolve()
    if dest.parent != tasks_dir or not dest.is_file():
        raise FileNotFoundError(task)
    dest.unlink()
    _remove_artifacts_dir(tasks_root, task, tasks_rel)
    _remove_attachments_dir(tasks_root, task, tasks_rel)
    order = load_order(tasks_root, tasks_rel)
    if task in order:
        save_order(tasks_root, [name for name in order if name != task], tasks_rel)
    return {"task": task, "deleted": True}


# --------------------------------------------------------------------------- #
# Workflow artifacts (spec §5) — committed into the tasks repo by the manager.
# --------------------------------------------------------------------------- #

# Engine-owned frontmatter keys (spec §4). Written through :func:`set_engine_meta`
# only — deliberately NOT added to :data:`_EDITABLE_META_KEYS` (operator UI
# renders them read-only).
ENGINE_META_KEYS = {"workflow_step", "workflow_visits", "docs_pin"}


def artifacts_dir(tasks_root: Path, task: str, tasks_rel: str = "main") -> Path:
    """The directory holding a workflow task's committed artifacts:
    ``<tasks_root>/<tasks_rel>/<task>.artifacts/``."""
    return (tasks_root / tasks_rel).resolve() / f"{task}.artifacts"


def write_artifact(
    tasks_root: Path,
    task: str,
    name: str,
    text: str,
    tasks_rel: str = "main",
) -> Path:
    """Write ``<name>.md`` into the task's artifacts dir and commit it (one
    commit per artifact write). Re-using a name overwrites in place — superseded
    versions live in the tasks repo's git history (spec §5)."""
    adir = artifacts_dir(tasks_root, task, tasks_rel)
    adir.mkdir(parents=True, exist_ok=True)
    dest = adir / f"{name}.md"
    dest.write_text(text if text.endswith("\n") else f"{text}\n")
    commit_tasks(
        tasks_root,
        f"nightshift: write artifact {task}/{name}",
        pathspecs=(tasks_rel,),
    )
    return dest


def read_artifacts(
    tasks_root: Path,
    task: str,
    names: Sequence[str],
    tasks_rel: str = "main",
) -> dict[str, str]:
    """Read the named artifacts (``<name>.md``) for a task. ``"brief"`` is
    resolved from the task file's body, not the artifacts dir. Missing artifacts
    are omitted from the result."""
    adir = artifacts_dir(tasks_root, task, tasks_rel)
    out: dict[str, str] = {}
    for name in names:
        if name == "brief":
            try:
                out["brief"] = read_task(tasks_root, task, tasks_rel).get("body", "")
            except FileNotFoundError:
                continue
            continue
        path = adir / f"{name}.md"
        if path.is_file():
            out[name] = path.read_text(errors="replace")
    return out


def delete_artifacts(
    tasks_root: Path,
    task: str,
    tasks_rel: str = "main",
    *,
    commit: bool = True,
) -> bool:
    """Remove a task's ``<task>.artifacts/`` directory. Returns ``True`` when it
    removed something. Commits the removal when ``commit`` is set (the default);
    callers folding the removal into a larger commit pass ``commit=False``."""
    adir = artifacts_dir(tasks_root, task, tasks_rel)
    if not adir.exists():
        return False
    import shutil

    shutil.rmtree(adir, ignore_errors=True)
    if commit:
        commit_tasks(
            tasks_root,
            f"nightshift: delete artifacts {task}",
            pathspecs=(tasks_rel,),
        )
    return True


def _remove_artifacts_dir(tasks_root: Path, task: str, tasks_rel: str) -> bool:
    """Delete the artifacts dir without its own commit — for folding into a
    caller's commit (:func:`delete_task`, :func:`drop_completed_task`)."""
    return delete_artifacts(tasks_root, task, tasks_rel, commit=False)


def set_engine_meta(
    tasks_root: Path,
    task: str,
    changes: dict[str, object | None],
    tasks_rel: str = "main",
) -> dict:
    """Engine-owned frontmatter lane (spec §4). Same rewrite mechanics as
    :func:`set_task_meta` but keyed to :data:`ENGINE_META_KEYS`; a value of
    ``None`` clears the key. These keys are NOT operator-editable."""
    bad = set(changes) - ENGINE_META_KEYS
    if bad:
        raise ValueError(f"non-engine keys: {', '.join(sorted(bad))}")

    tasks_dir = (tasks_root / tasks_rel).resolve()
    dest = (tasks_dir / f"{task}.md").resolve()
    if dest.parent != tasks_dir or not dest.is_file():
        raise FileNotFoundError(task)

    dest.write_text(
        set_frontmatter_text(dest.read_text(errors="replace"), changes)
    )
    return read_task(tasks_root, task, tasks_rel)


def materialize_artifacts(
    workspace: Path,
    repo: str,
    task: str,
    artifacts: dict[str, str],
    *,
    queue: str | None = None,
) -> dict[str, Path]:
    """Write each artifact's text to a run-scratch sibling of the worktree dir
    (``task-local-<queue>-<task>.artifact-<name>.md``) — read-only files outside
    any worktree — and return ``{name: path}`` (spec §5)."""
    base = workspace / ".worktrees" / repo
    base.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}
    for name, text in artifacts.items():
        scratch = base / f"task-local-{queue_slug(queue)}-{task}.artifact-{name}.md"
        scratch.write_text(text if text.endswith("\n") else f"{text}\n")
        out[name] = scratch
    return out


# --------------------------------------------------------------------------- #
# Task document attachments — byte-native sibling of workflow artifacts.
# --------------------------------------------------------------------------- #


def attachments_dir(tasks_root: Path, task: str, tasks_rel: str = "main") -> Path:
    """``<tasks_root>/<tasks_rel>/<task>.docs/``."""
    return (tasks_root / tasks_rel).resolve() / f"{task}.docs"


def write_attachment(
    tasks_root: Path,
    task: str,
    name: str,
    data: bytes,
    tasks_rel: str = "main",
) -> Path:
    """Write opaque bytes into the task's attachments dir and commit."""
    adir = attachments_dir(tasks_root, task, tasks_rel)
    adir.mkdir(parents=True, exist_ok=True)
    dest = adir / name
    dest.write_bytes(data)
    commit_tasks(
        tasks_root,
        f"nightshift: write attachment {task}/{name}",
        pathspecs=(tasks_rel,),
    )
    return dest


def read_attachment(
    tasks_root: Path, task: str, name: str, tasks_rel: str = "main"
) -> bytes:
    """Read an attachment's raw bytes."""
    path = attachments_dir(tasks_root, task, tasks_rel) / name
    return path.read_bytes()


def delete_attachment(
    tasks_root: Path,
    task: str,
    name: str,
    tasks_rel: str = "main",
    *,
    commit: bool = True,
) -> bool:
    """Remove a single attachment file. Returns True when it removed something."""
    path = attachments_dir(tasks_root, task, tasks_rel) / name
    if not path.is_file():
        return False
    path.unlink()
    adir = attachments_dir(tasks_root, task, tasks_rel)
    if adir.exists() and not any(adir.iterdir()):
        adir.rmdir()
    if commit:
        commit_tasks(
            tasks_root,
            f"nightshift: delete attachment {task}/{name}",
            pathspecs=(tasks_rel,),
        )
    return True


def list_attachments(tasks_root: Path, task: str, tasks_rel: str = "main") -> list[str]:
    """List attachment filenames for a task."""
    adir = attachments_dir(tasks_root, task, tasks_rel)
    if not adir.is_dir():
        return []
    return sorted(p.name for p in adir.iterdir() if p.is_file())


def delete_attachments(
    tasks_root: Path,
    task: str,
    tasks_rel: str = "main",
    *,
    commit: bool = True,
) -> bool:
    """Remove a task's ``<task>.docs/`` directory."""
    adir = attachments_dir(tasks_root, task, tasks_rel)
    if not adir.exists():
        return False
    import shutil

    shutil.rmtree(adir, ignore_errors=True)
    if commit:
        commit_tasks(
            tasks_root,
            f"nightshift: delete attachments {task}",
            pathspecs=(tasks_rel,),
        )
    return True


def _remove_attachments_dir(tasks_root: Path, task: str, tasks_rel: str) -> bool:
    """Delete the attachments dir without its own commit."""
    return delete_attachments(tasks_root, task, tasks_rel, commit=False)


def materialize_docs(
    workspace: Path,
    repo: str,
    task: str,
    docs: Sequence[dict],
    *,
    queue: str | None = None,
    tasks_root: Path | None = None,
    target_repo_root: Path | None = None,
) -> dict[str, Path]:
    """Byte-native sibling of :func:`materialize_artifacts`.

    Reads each doc entry's bytes via ``git cat-file blob <sha>`` from the
    appropriate object store (target repo for path docs, tasks repo for
    attachments), verifies the git blob sha matches, applies text range if
    present, writes a read-only scratch file with the real extension, and
    returns ``{entry_name: scratch_path}``.

    The sha in each entry is a **git blob object id** — ``hashlib.sha1(b"blob
    {len}\\0" + data).hexdigest()``.  Mismatch raises
    :class:`~nightshift.docs_resolve.DocumentUnavailable`.
    """
    import hashlib
    import os
    import stat

    from nightshift.docs_resolve import (
        DocumentUnavailable,
        extension_for_media,
        media_is_binary,
    )
    from nightshift.git.runner import GitRunner

    base = workspace / ".worktrees" / repo
    base.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}

    for entry in docs:
        sha = entry["sha"]
        media = entry.get("media", "application/octet-stream")
        name = entry.get("name", "doc")
        rng = entry.get("range")
        kind = entry.get("kind", "path")
        stem = name.rsplit(".", 1)[0] if "." in name else name
        ext = extension_for_media(media, name)

        if kind == "attach" and tasks_root is not None:
            git_dir = tasks_root
        elif target_repo_root is not None:
            git_dir = target_repo_root
        else:
            git_dir = workspace / repo

        git = GitRunner(git_dir)
        rc, data = git.run_bytes("cat-file", "blob", sha)

        if rc != 0:
            raise DocumentUnavailable(
                f"blob {sha} for '{name}' not found in object store"
            )

        blob_header = f"blob {len(data)}\0".encode()
        computed_sha = hashlib.sha1(blob_header + data).hexdigest()  # noqa: S324
        if computed_sha != sha:
            raise DocumentUnavailable(
                f"sha mismatch for '{name}': expected {sha}, got {computed_sha}"
            )

        if rng and not media_is_binary(media):
            lines = data.decode(errors="replace").splitlines(keepends=True)
            parts = rng.split("-", 1)
            start = int(parts[0]) - 1
            end = int(parts[1]) if len(parts) > 1 else start + 1
            data = "".join(lines[start:end]).encode()

        scratch = base / f"task-local-{queue_slug(queue)}-{task}.doc-{stem}{ext}"
        scratch.write_bytes(data)
        os.chmod(scratch, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        result[name] = scratch

    return result


def task_is_evergreen(meta: dict, task: str, config: dict) -> bool:
    """True when a task is evergreen — by its own frontmatter or by being listed
    in the queue config's ``evergreen_tasks``. Evergreen tasks reset and re-run,
    so they keep their file; regular tasks leave the queue once they complete."""
    return bool(meta.get("evergreen", False)) or task in set(
        config.get("evergreen_tasks", [])
    )


def drop_completed_task(
    tasks_root: Path, task: str, tasks_rel: str = "main", *, queue: str | None = None
) -> bool:
    """Ensure a landed regular task's brief is gone from the content store.

    Completed regular tasks must leave the queue. After a successful land the
    engine deletes the brief from ``tasks_root`` (and its execution-order entry)
    and commits that removal in the content store via :func:`commit_tasks`, so
    :func:`list_queue` and the dashboard drop the completed item. The brief never
    lived in the target repo, so this is purely a content-store operation.

    No-ops (returns ``False``) when the brief is already gone. Returns ``True``
    when it removed the brief. ``queue`` is accepted for caller symmetry but the
    brief path is derived from ``tasks_rel``.
    """
    task_file = (tasks_root / tasks_rel).resolve() / f"{task}.md"
    if not task_file.is_file():
        return False
    # A run that succeeds lifts the pause its own failure put on its schedule,
    # in the same commit as the brief's removal. Deleting a run does not come
    # through here, so it leaves the schedule paused.
    from nightshift import schedules

    meta = split_frontmatter(task_file.read_text(errors="replace"))[0]
    if meta.get("kind") == schedules.RUN_KIND and meta.get("schedule"):
        schedules.resume_after_success(
            tasks_root, tasks_rel, str(meta["schedule"]), task
        )
    # ``delete_task`` also folds ``<task>.artifacts/`` removal into this commit
    # (spec §5: artifacts are deleted with the brief on terminal consumption).
    delete_task(tasks_root, task, tasks_rel)
    commit_tasks(
        tasks_root,
        f"nightshift: drop completed task {task}",
        pathspecs=(tasks_rel,),
    )
    return True


def import_task(tasks_root: Path, src_rel: str, task: str, dest_rel: str) -> dict:
    """Copy a task file from one queue into another, appending it to the
    destination's execution order.

    ``<src_rel>/<task>.md`` is copied verbatim (frontmatter and body) into
    ``<dest_rel>/``; if that name is already taken there, a numeric suffix is
    added so nothing is clobbered. Both paths are guarded against traversal the
    same way :func:`delete_task` is. Returns ``{task, title}`` for the new copy.
    """
    src_dir = (tasks_root / src_rel).resolve()
    src = (src_dir / f"{task}.md").resolve()
    if src.parent != src_dir or not src.is_file():
        raise FileNotFoundError(task)

    dest_dir = (tasks_root / dest_rel).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = task
    dest = dest_dir / f"{name}.md"
    n = 2
    while dest.exists():
        name = f"{task}-{n}"
        dest = dest_dir / f"{name}.md"
        n += 1

    text = src.read_text(errors="replace")
    if split_frontmatter(text)[0].get("kind") == "scheduled":
        # The copy is an ordinary task: its schedule stays in the source queue.
        text = set_frontmatter_text(
            text, {"kind": None, "schedule": None, "no_change": None}
        )
    dest.write_text(text)
    save_order(tasks_root, [*load_order(tasks_root, dest_rel), name], dest_rel)

    meta = split_frontmatter(text)[0] if text.startswith("---") else {}
    return {"task": name, "title": resolve_title(name, meta)}


def read_task(
    tasks_root: Path, task: str, tasks_rel: str = "main", *,
    config_rel: str | None = None,
) -> dict:
    """Read a single queue brief ``<tasks_root>/<tasks_rel>/<task>.md`` for the
    detail view.

    Returns ``{task, title, body, original_brief, frontmatter, evergreen,
    disabled}`` where ``frontmatter`` is the parsed YAML block merged with
    resolved defaults (model/draft/automerge) so the brief shows the effective
    values, ``body`` is the spec prose with the frontmatter fence and any
    original-brief tail stripped, and ``original_brief`` is the preserved
    pre-enhancement text ("" when the file has none). Read-only: it neither
    spawns subtasks nor mutates the queue.

    Guards against path traversal the same way :func:`delete_task` does: ``task``
    must resolve to a direct child of the queue dir. Raises ``FileNotFoundError``
    if there's no such task. ``config_rel`` names the queue whose config supplies
    the defaults when the file is not directly in a queue dir (a schedule).
    """
    tasks_dir = (tasks_root / tasks_rel).resolve()
    dest = (tasks_dir / f"{task}.md").resolve()
    if dest.parent != tasks_dir or not dest.is_file():
        raise FileNotFoundError(task)

    text = dest.read_text(errors="replace")
    meta, body = split_frontmatter(text) if text.startswith("---") else ({}, text)
    body, original = split_original(body)
    body, notes = split_notes(body)
    # ``tasks_root`` is ``<workspace>/<tasks_repo>`` by construction, so its
    # parent is the workspace — resolve the layered queue config from both roots.
    config = resolve_config(tasks_root.parent, tasks_root, config_rel or tasks_rel)
    resolved = resolve_frontmatter(meta, config)
    evergreen = bool(meta.get("evergreen", False)) or task in set(
        config.get("evergreen_tasks", [])
    )

    # Merge the raw frontmatter with resolved defaults so the brief reflects the
    # effective model/draft/automerge even when the file omits them.
    frontmatter = {**meta}
    frontmatter.setdefault("model", resolved["model"])
    frontmatter.setdefault("draft", resolved["draft"])
    frontmatter.setdefault("automerge", resolved["automerge"])
    # Always surface the effective 0-5 priority (clamped, default lowest) so the
    # detail editor's segmented control has a value even when the file omits it.
    frontmatter["priority"] = task_priority(meta)

    return {
        "task": task,
        "title": resolve_title(task, meta),
        "body": body.strip(),
        "notes": notes,
        "original_brief": original,
        "frontmatter": frontmatter,
        # The raw, file-only frontmatter (before defaults are layered in) so the
        # editor can tell whether a field is explicitly set vs inherited — e.g.
        # "model" absent here means the task uses the config default.
        "frontmatter_raw": dict(meta),
        "evergreen": evergreen,
        "disabled": is_disabled(meta),
        "quarantined": is_quarantined(meta),
        "quarantine_reason": meta.get("quarantine_reason", ""),
        "failed": is_failed(meta),
        "failed_reason": meta.get("failed_reason", ""),
        "completed": is_completed(meta),
    }


# Frontmatter keys the detail-view editor is allowed to set. ``model: None``
# clears the key so the task inherits the config default. ``title`` is a
# frontmatter key too, but is written via the dedicated ``title`` change so it
# always lands ahead of the other keys (it's the file's headline). ``repo`` is
# the per-task target-repo override (a bare workspace-child name); clearing it
# (``repo: None``) falls the task back to the queue's default ``repo``.
_EDITABLE_META_KEYS = {
    "disabled",
    # Set on a promoted Janitor finding; enabling the task clears it.
    "needs_decision",
    "quarantined",
    "quarantine_reason",
    "failed",
    "failed_reason",
    "completed",
    "evergreen",
    "automerge",
    "draft",
    "model",
    "priority",
    "repo",
    "loop",
    "loop_max_iterations",
    "split",
    "enhanced",
    # Workflow selection (operator-owned, §3.2): the definition name and the
    # optional planner-role model. The engine-owned cursor keys
    # (workflow_step/workflow_visits) are NOT here — they live in ENGINE_META_KEYS.
    "workflow",
    "planner_model",
    "docs",
    "attachments",
}

# The detail-view editor may also rewrite the spec prose (``body``), the
# headline (``title``), and the preserved pre-enhancement text
# (``original_brief``); these aren't plain frontmatter scalars so they're
# handled separately from :data:`_EDITABLE_META_KEYS`.
_EDITABLE_CONTENT_KEYS = {"title", "body", "notes", "original_brief"}


def _render_meta_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        import json

        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    return str(value)


def _strip_leading_blanks(lines: list[str]) -> list[str]:
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    return lines[idx:]


def _split_fence(text: str) -> tuple[list[str], list[str]]:
    """Split brief text into ``(frontmatter lines, body lines)`` — an unfenced
    brief is all body."""
    lines = text.splitlines()
    close: int | None = None
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                close = i
                break
    if close is None:
        return [], lines
    return lines[1:close], lines[close + 1 :]


def _apply_fence_changes(
    fence_lines: list[str], changes: dict[str, object | None]
) -> list[str]:
    """Rewrite frontmatter lines from ``changes``: a key already in the fence is
    updated *where it sits* (so field order, unrelated keys, and comments
    survive), a key that isn't is appended, and a ``None`` value drops it."""
    remaining = dict(changes)
    out: list[str] = []
    for line in fence_lines:
        stripped = line.strip()
        key = (
            line.split(":", 1)[0].strip()
            if stripped and not stripped.startswith("#") and ":" in line
            else None
        )
        if key is not None and key in remaining:
            value = remaining.pop(key)
            if value is not None:
                out.append(f"{key}: {_render_meta_value(value)}")
        else:
            out.append(line)
    for key, value in remaining.items():
        if value is not None:
            out.append(f"{key}: {_render_meta_value(value)}")
    return out


def _join_fence(fence_lines: list[str], body_lines: list[str]) -> str:
    body = _strip_leading_blanks(body_lines)
    out = ["---", *fence_lines, "---", "", *body] if fence_lines else body
    return "\n".join(out).rstrip("\n") + "\n"


def set_frontmatter_text(text: str, changes: dict[str, object | None]) -> str:
    """Apply frontmatter ``changes`` to a brief's *text* and return the rewrite.

    The pure core of :func:`set_engine_meta` and :func:`set_task_meta`'s fence
    half (:func:`_apply_fence_changes` for the rules), lifted out because one
    caller edits a brief that does **not** live in the content store: a repo
    import refused because the queued task of that name has already begun
    disables its source in the target repo
    (:func:`nightshift.repo_tasks.disable_inbox_sources`), which is a text
    rewrite committed through the landing pipeline rather than a file write.
    """
    fence_lines, body_lines = _split_fence(text)
    return _join_fence(_apply_fence_changes(fence_lines, changes), body_lines)


def rewrite_brief(text: str, changes: dict[str, object | None]) -> str:
    """Apply frontmatter and content ``changes`` to a brief's text; the pure
    core of :func:`set_task_meta`, which documents the rules."""
    if "title" in changes and not str(changes["title"] or "").strip():
        raise ValueError("title is required")
    fence_lines, body_lines = _split_fence(text)
    # ``title`` rides through the same fence-rewrite machinery as the scalars so
    # an existing ``title:`` line is updated in place rather than duplicated.
    fence_changes = {k: v for k, v in changes.items() if k not in _EDITABLE_CONTENT_KEYS}
    if "title" in changes:
        fence_changes["title"] = str(changes["title"]).strip()
    new_fence = _apply_fence_changes(fence_lines, fence_changes)

    # Content edits operate on the three body sections independently: the spec
    # prose, the notes section, and the original-brief tail each replace their
    # own section, so an edit to one never clobbers the others.
    brief_and_notes, original = split_original("\n".join(body_lines))
    brief, notes = split_notes(brief_and_notes)
    if "body" in changes:
        brief = str(changes.get("body") or "").strip()
    if "notes" in changes:
        notes = str(changes.get("notes") or "").strip()
    if "original_brief" in changes:
        original = str(changes.get("original_brief") or "").strip()
    return _join_fence(
        new_fence, join_original(join_notes(brief, notes), original).splitlines()
    )


def set_task_meta(
    tasks_root: Path,
    task: str,
    changes: dict[str, object | None],
    tasks_rel: str = "main",
) -> dict:
    """Update a queue task file in place from the detail-view editor.

    ``changes`` maps a key to its new value. Frontmatter scalars
    (:data:`_EDITABLE_META_KEYS`) are rewritten where they sit — preserving field
    order and any unrelated keys or comments — and missing keys are appended just
    before the closing fence; a value of ``None`` removes the key (so the task
    falls back to the config default). A file without a frontmatter fence gains
    one. Booleans serialise as ``true``/``false``.

    ``title`` (the headline, stored as a frontmatter key), ``body`` (the spec
    prose below the fence), and ``original_brief`` (the preserved
    pre-enhancement text after :data:`ORIGINAL_BRIEF_MARKER`) are content
    edits: ``title`` is written/updated as the leading frontmatter key, and
    ``body``/``original_brief`` each replace their half of the prose while
    leaving the other half untouched (an empty ``original_brief`` drops the
    marker section). All are optional; omitting them leaves the existing
    content untouched.

    Only keys in :data:`_EDITABLE_META_KEYS` ∪ :data:`_EDITABLE_CONTENT_KEYS` are
    accepted. Guards against path traversal exactly like :func:`read_task`.
    Returns the refreshed brief.
    """
    bad = set(changes) - _EDITABLE_META_KEYS - _EDITABLE_CONTENT_KEYS
    if bad:
        raise ValueError(f"non-editable keys: {', '.join(sorted(bad))}")

    tasks_dir = (tasks_root / tasks_rel).resolve()
    dest = (tasks_dir / f"{task}.md").resolve()
    if dest.parent != tasks_dir or not dest.is_file():
        raise FileNotFoundError(task)

    dest.write_text(rewrite_brief(dest.read_text(errors="replace"), changes))

    return read_task(tasks_root, task, tasks_rel)


def list_queue(tasks_root: Path, tasks_rel: str = "main") -> list[dict]:
    """List top-level `<tasks_rel>/*.md` (skips subdirs) for the UI queue.

    Returns ``{task, title, evergreen, disabled}`` in the configured execution
    order (the queue's `config.json` ``order``), falling back to filename order
    for unlisted tasks. Unlike :func:`build_task_list` this is read-only: it
    neither spawns autosplit subtasks nor commits.
    """
    tasks_dir = tasks_root / tasks_rel
    if not tasks_dir.exists():
        return []
    config = resolve_config(tasks_root.parent, tasks_root, tasks_rel)
    evergreen_tasks = set(config.get("evergreen_tasks", []))

    by_stem: dict[str, dict] = {}
    priorities: dict[str, int] = {}
    for p in tasks_dir.glob("*.md"):
        text = p.read_text(errors="replace")
        meta = split_frontmatter(text)[0] if text.startswith("---") else {}
        evergreen = bool(meta.get("evergreen", False)) or p.stem in evergreen_tasks
        priorities[p.stem] = task_priority(meta)
        by_stem[p.stem] = {
            "task": p.stem,
            "title": resolve_title(p.stem, meta),
            "evergreen": evergreen,
            "disabled": is_disabled(meta),
            "quarantined": is_quarantined(meta),
            "failed": is_failed(meta),
            "completed": is_completed(meta),
            "priority": priorities[p.stem],
            # The schedule that created this task, for the "scheduled" badge.
            "schedule": (
                str(meta.get("schedule") or "") or None
                if meta.get("kind") == "scheduled" else None
            ),
            # Set on a promoted Janitor finding: the run that found it, and
            # which review of that run, and whether its brief opens with a
            # question for the operator.
            "found_by": str(meta.get("found_by") or "") or None,
            "review": review_of(meta),
            "needs_decision": meta.get("needs_decision") is True,
            # Workflow badge (spec §9): the definition + engine-owned cursor.
            "workflow": str(meta.get("workflow") or "") or None,
            "workflow_step": str(meta.get("workflow_step") or "") or None,
            "workflow_visits": str(meta.get("workflow_visits") or "") or None,
        }
    ordered = order_stems(tasks_root, list(by_stem), tasks_rel, priorities=priorities)
    return [by_stem[s] for s in ordered]


def materialize_brief(
    workspace: Path, repo: str, task: str, body: str, *, queue: str | None = None
) -> Path:
    """Write a task's brief ``body`` to a run-scratch file **outside** the
    target worktree and return its path.

    The scratch file is a sibling of the worktree dir
    (``<workspace>/.worktrees/<repo>/task-local-<queue>-<task>.taskfile.md``), so
    the brief is delivered to the worker (as ``$TASK_FILE``) without ever entering
    the target repo's tracked tree — the agent cannot accidentally commit it, and
    only the implementation squash lands. The body is the frontmatter-stripped
    brief markdown (as carried in the work order).
    """
    scratch = (
        workspace
        / ".worktrees"
        / repo
        / f"task-local-{queue_slug(queue)}-{task}.taskfile.md"
    )
    scratch.parent.mkdir(parents=True, exist_ok=True)
    scratch.write_text(body if body.endswith("\n") else f"{body}\n")
    return scratch


def split_output_dir(
    workspace: Path, repo: str, task: str, *, queue: str | None = None
) -> Path:
    """Return the directory where a ``split: true`` worker writes subtask briefs.

    A dedicated sibling of the worktree dir
    (``<workspace>/.worktrees/<repo>/task-local-<queue>-<task>.split/``) so
    generated briefs never collide with other tasks' scratch files or worktrees.
    The caller creates the directory before the worker runs; after the worker
    finishes, :func:`harvest_split_output` scans it for ``*.md`` files.
    """
    return (
        workspace / ".worktrees" / repo / f"task-local-{queue_slug(queue)}-{task}.split"
    )


def harvest_split_output(
    workspace: Path,
    tasks_root: Path,
    repo: str,
    task: str,
    meta: dict,
    *,
    queue: str | None = None,
    tasks_rel: str = "main",
    retain_parent: bool = False,
) -> list[str]:
    """Collect subtask briefs from a decomposition run and enqueue them.

    Scans ``split_output_dir(...)`` for ``*.md`` files the worker wrote,
    copies each into the content store (``tasks_root/tasks_rel``) with
    collision-safe naming, commits via :func:`commit_tasks`, retires the
    parent brief via :func:`drop_completed_task`, and returns the list of
    created subtask stems (for the result line / event payload).

    ``retain_parent`` (spec §6.3): when ``True``, skip :func:`drop_completed_task`
    so an evergreen workflow parent survives its own decomposition (the reset is
    driven separately by the transition).

    If the split dir is empty or missing, returns an empty list (the caller
    treats this as "no subtasks produced" — an honest-failure path).
    """
    from nightshift.spawn_daily import next_sub_id, unique_spawn_name

    sdir = split_output_dir(workspace, repo, task, queue=queue)
    if not sdir.is_dir():
        return []

    briefs = sorted(sdir.glob("*.md"))
    if not briefs:
        return []

    tasks_dir = tasks_root / tasks_rel
    tasks_dir.mkdir(parents=True, exist_ok=True)
    parent_num = task.split(".", 1)[0] if "." in task else task
    sub_id = next_sub_id(tasks_dir, parent_num) - 1

    # Parent's operator-owned doc frontmatter (spec §7 decomposition): copy
    # ``docs:``/``attachments:`` into each child so children remain
    # self-contained. ``docs_pin`` is deliberately NOT copied — children
    # re-pin at their own first dispatch.
    parent_docs_raw = meta.get("docs")
    parent_attachments_raw = meta.get("attachments")
    parent_attachments_dir = attachments_dir(tasks_root, task, tasks_rel)

    created: list[str] = []
    for brief_path in briefs:
        sub_id += 1
        stem = brief_path.stem
        slug = slugify(stem) if stem else f"subtask-{sub_id}"
        name = unique_spawn_name(tasks_dir, f"{parent_num}.{sub_id}.{slug}")
        dest = tasks_dir / f"{name}.md"
        dest.write_text(brief_path.read_text())
        created.append(name)

    if created:
        # Attachment bytes are copied *before* the frontmatter rewrite so a
        # single commit captures both; child ``attachments:`` frontmatter
        # points at bytes that already live under the child's own ``.docs/``.
        import shutil as _shutil

        for child_name in created:
            if parent_attachments_dir.exists() and any(parent_attachments_dir.iterdir()):
                child_docs_dir = attachments_dir(tasks_root, child_name, tasks_rel)
                child_docs_dir.mkdir(parents=True, exist_ok=True)
                for entry in parent_attachments_dir.iterdir():
                    if entry.is_file():
                        _shutil.copy2(entry, child_docs_dir / entry.name)
            child_changes: dict[str, object | None] = {}
            if parent_docs_raw not in (None, ""):
                child_changes["docs"] = parent_docs_raw
            if parent_attachments_raw not in (None, ""):
                child_changes["attachments"] = parent_attachments_raw
            if child_changes:
                set_task_meta(tasks_root, child_name, child_changes, tasks_rel)
        commit_tasks(
            tasks_root,
            f"nightshift: decompose {task} into {len(created)} subtask(s)",
            pathspecs=(tasks_rel,),
        )
        if not retain_parent:
            drop_completed_task(tasks_root, task, tasks_rel, queue=queue)

    import shutil

    shutil.rmtree(sdir, ignore_errors=True)

    return created
