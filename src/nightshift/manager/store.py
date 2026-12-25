"""Manager state store — the ``nightshift`` schema, behind a Protocol.

One SQL query layer (:class:`SqlStoreBase`, written in Postgres dialect)
serves two backends through the :class:`NightshiftStore` protocol:

* :class:`PgStore` — the production store over a :class:`PgPoolLike` pool. Per
  ``.cursor/rules/no-inline-asyncpg.mdc`` it never imports ``asyncpg``; it only
  takes a structural pool. This is the canonical durable store.
* :class:`~nightshift.manager.store_sqlite.SqliteStore` — the same query layer
  on an in-memory SQLite database (Phase 9, replacing the hand-synchronized
  ``MemoryStore`` twin). A small dialect seam translates the SQL text; tests
  exercise the production SQL semantics by construction. Used by unit tests
  and as the co-located fallback when ``NIGHTSHIFT_PG_DSN`` is unset.

Both keep the same shapes so the manager service is identical regardless of
which is mounted. :func:`open_store` picks one from the environment.
"""

from __future__ import annotations

import json
import os
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Protocol, assert_never

from nightshift.lifecycle import (
    ATTEMPT_LIVE_STATES,
    ATTEMPT_TERMINAL_STATES,
    Outcome,
    Progress,
    Transition,
)
from nightshift.pg import PgPoolLike


# The attempt columns update_attempt may touch, derived from the shared
# models: every Outcome field that is an attempt column (landable is
# transport-only, consumed by the submit handler) plus the manager-computed
# state/land/progress columns. Unknown fields raise instead of being silently
# dropped. ``state`` is updatable here (the direct-write resolve path);
# transitions carry it separately (Transition.state) and their ``fields``
# must not.
# ``document``/``signal`` are workflow doc-step transport fields consumed by the
# submit handler (artifact custody + routing); they are never persisted on the
# attempt row (no column), so they stay out of the updatable set.
ATTEMPT_UPDATABLE_FIELDS = frozenset(
    set(Outcome.model_fields) - {"landable", "status", "document", "signal"}
) | {"state", "phase", "commit_sha", "loc", "remote", "pushed", "rating", "notes"}


def _check_attempt_fields(fields: dict[str, Any], *, allow_state: bool) -> None:
    allowed = ATTEMPT_UPDATABLE_FIELDS if allow_state else (
        ATTEMPT_UPDATABLE_FIELDS - {"state"}
    )
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"update_attempt: unknown field(s): {sorted(unknown)}")


def _attempt_set_sql(
    fields: dict[str, Any], new_state: Any, *, start: int
) -> tuple[str, list[Any]]:
    """Assemble the attempt-row SET clause for validated ``fields`` (values
    fill ``$start..``), with the one-shot ``finished_at``/``released_at``
    stamps when ``new_state`` is terminal (invariant 4).

    A dict-valued field (``usage``, the raw vendor telemetry payload, and
    ``timings``, the per-phase split) is JSON-encoded with an explicit
    ``::jsonb`` cast — the SQLite
    dialect seam strips casts, so this runs verbatim on both stores, same as
    ``required_mcps`` in ``create_attempt``.
    """
    sets: list[str] = []
    values: list[Any] = []
    for i, (key, value) in enumerate(fields.items(), start=start):
        if isinstance(value, dict):
            sets.append(f"{key} = ${i}::jsonb")
            values.append(json.dumps(value))
        else:
            sets.append(f"{key} = ${i}")
            values.append(value)
    if new_state in ATTEMPT_TERMINAL_STATES:
        sets.append("finished_at = COALESCE(finished_at, now())")
        sets.append("released_at = COALESCE(released_at, now())")
    return ", ".join(sets), values


# The task-overlay upsert shared by set_task_state and apply_transition (the
# transactional hold write): $5 is the repo, which submit-path holds never
# carry (repo pauses are set by the poll path only). Deliberately silent on
# the Phase 5 retry columns so a hold write never clobbers the persisted
# counter/backoff.
_TASK_UPSERT_SQL = """
    INSERT INTO nightshift.tasks
        (queue, task, state, blocked_reason, repo, retry_eligible, updated_at)
    VALUES ($1, $2, $3, $4, $5, $6, now())
    ON CONFLICT (queue, task) DO UPDATE SET
        state = EXCLUDED.state,
        blocked_reason = EXCLUDED.blocked_reason,
        repo = EXCLUDED.repo,
        retry_eligible = EXCLUDED.retry_eligible,
        updated_at = now()
"""

# Phase 5: the counter op a transition carries (TaskEffects.progress), applied
# in the same transaction as the lease CAS. INCREMENT upserts so a task with
# no overlay row gains a pure counter row (state NULL = no hold); the backoff
# stamp is NULL when the transition carries none (make_interval is strict).
_TASK_INCREMENT_SQL = """
    INSERT INTO nightshift.tasks
        (queue, task, state, blocked_reason, repo, retry_eligible,
         attempts_without_progress, next_eligible_at, updated_at)
    VALUES ($1, $2, NULL, NULL, NULL, false, 1,
            now() + make_interval(secs => $3), now())
    ON CONFLICT (queue, task) DO UPDATE SET
        attempts_without_progress = nightshift.tasks.attempts_without_progress + 1,
        next_eligible_at = now() + make_interval(secs => $3),
        updated_at = now()
"""

_TASK_RESET_SQL = """
    UPDATE nightshift.tasks
    SET attempts_without_progress = 0, next_eligible_at = NULL, updated_at = now()
    WHERE queue = $1 AND task = $2
"""

# Row-lifecycle invariant: a tasks row exists iff it carries a hold (state is
# non-NULL) or retry state (a nonzero counter / a pending backoff). Clearing a
# hold deletes the row only when it is otherwise clean; a dirty row is demoted
# to a pure counter row instead (state NULL), invisible to every state view.
_TASK_DELETE_IF_CLEAN_SQL = """
    DELETE FROM nightshift.tasks
    WHERE queue = $1 AND task = $2
      AND attempts_without_progress = 0 AND next_eligible_at IS NULL
"""

_TASK_DEMOTE_SQL = """
    UPDATE nightshift.tasks
    SET state = NULL, blocked_reason = NULL, repo = NULL,
        retry_eligible = false, updated_at = now()
    WHERE queue = $1 AND task = $2
"""

# clear_task_state's explicit-release variants: unlike the transition pair
# above, a release means "dispatchable now", so the delete ignores a pending
# backoff and the demote clears it (the counter alone keeps the row alive).
_TASK_RELEASE_DELETE_SQL = """
    DELETE FROM nightshift.tasks
    WHERE queue = $1 AND task = $2 AND attempts_without_progress = 0
"""

_TASK_RELEASE_DEMOTE_SQL = """
    UPDATE nightshift.tasks
    SET state = NULL, blocked_reason = NULL, repo = NULL,
        retry_eligible = false, next_eligible_at = NULL, updated_at = now()
    WHERE queue = $1 AND task = $2
"""

# The pre-Phase-5 row shape, projected by the wire-facing views (list_blocked
# feeds /api/blocked verbatim) so the new columns never leak into responses.
_TASK_VIEW_COLUMNS = (
    "queue", "task", "state", "blocked_reason", "repo", "retry_eligible",
    "updated_at",
)


# SQL fragments derived from the attempt vocabulary (StrEnum guarantees the
# rendering is byte-identical to the migration's literals). The live fragment
# must match the ``attempts_live_task_uniq`` partial-index predicate verbatim
# for ON CONFLICT index inference.
_ATTEMPT_LIVE_SQL = ", ".join(f"'{s}'" for s in sorted(ATTEMPT_LIVE_STATES))
_ATTEMPT_TERMINAL_SQL = ", ".join(f"'{s}'" for s in sorted(ATTEMPT_TERMINAL_STATES))

# Row-lifecycle invariant for the durable transport state (Phase 7): a
# queue_state row exists only while it carries a pause or a non-default mode.
_QUEUE_STATE_PRUNE_SQL = """
    DELETE FROM nightshift.queue_state
    WHERE queue = $1 AND paused_reason IS NULL AND mode IS NULL
"""


# --------------------------------------------------------------------------- #
# Interface
# --------------------------------------------------------------------------- #


class NightshiftStore(Protocol):
    """Async CRUD the manager needs. Both backends implement this exactly."""

    async def init(self) -> None: ...
    async def close(self) -> None: ...

    # workers
    async def register_worker(
        self,
        worker_id: str,
        *,
        backend: str,
        queues: list[str] | None,
        priorities: list[int] | None,
        models: list[str] | None = None,
        mcps: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
    async def set_worker_status(
        self,
        worker_id: str,
        *,
        status: str,
        current_task: str | None = None,
        current_queue: str | None = None,
        current_run_id: str | None = None,
    ) -> None: ...
    async def heartbeat_worker(self, worker_id: str) -> None: ...
    async def list_workers(self) -> list[dict[str, Any]]: ...
    async def get_worker(self, worker_id: str) -> dict[str, Any] | None: ...
    async def expire_stale_workers(self, ttl_seconds: float) -> list[str]: ...

    # attempts (Phase 8: the merged lease+run entity)
    async def create_attempt(
        self,
        attempt_id: str,
        *,
        task: str,
        queue: str | None,
        worker_id: str | None,
        backend: str | None,
        model: str | None,
        base_ref: str | None,
        ttl_seconds: float,
        title: str | None = None,
        body: str | None = None,
        notes: str | None = None,
        required_mcps: list[str] | None = None,
        repo: str | None = None,
        validate_cmd: str | None = None,
        state: str = "running",
        enhanced: bool = False,
        workflow: dict[str, Any] | None = None,
        kind: str | None = None,
        schedule: str | None = None,
    ) -> dict[str, Any] | None: ...
    async def get_attempt(self, attempt_id: str) -> dict[str, Any] | None: ...
    async def update_attempt(self, attempt_id: str, **fields: Any) -> None: ...
    async def live_attempts(self) -> list[dict[str, Any]]: ...
    async def list_attempts(
        self,
        *,
        limit: int = 200,
        queue: str | None = None,
        worker_id: str | None = None,
        since: str | None = None,
        schedule: str | None = None,
    ) -> list[dict[str, Any]]: ...
    async def heartbeat_attempt(self, attempt_id: str, ttl_seconds: float) -> None: ...
    async def started_tasks(self, queue: str | None) -> set[str]: ...

    # transitions (the one write path for lifecycle state changes)
    async def apply_transition(
        self,
        t: Transition,
        *,
        expected_status: str,
        expected_worker_id: str | None = None,
    ) -> list[int] | None: ...

    # task state overlay
    async def set_task_state(
        self,
        queue: str | None,
        task: str,
        state: str,
        *,
        blocked_reason: str | None = None,
        repo: str | None = None,
        retry_eligible: bool = False,
    ) -> None: ...
    async def get_task_state(self, queue: str | None, task: str) -> dict[str, Any] | None: ...
    async def list_blocked(self) -> list[dict[str, Any]]: ...
    async def expired_attempts(self, queue: str | None) -> list[dict[str, Any]]: ...
    async def tasks_in_state(self, state: str) -> list[dict[str, Any]]: ...
    async def retryable_tasks(self, queue: str | None) -> list[dict[str, Any]]: ...
    async def clear_task_state(
        self, queue: str | None, task: str, *, reset_progress: bool = False
    ) -> None: ...
    # retry backoff (Phase 5)
    async def tasks_backing_off(self) -> list[dict[str, Any]]: ...
    async def clear_task_backoff(self, queue: str | None, task: str) -> None: ...

    # queue dedication (manager-side queue -> worker binding)
    async def queue_dedication(self) -> dict[str, list[str]]: ...
    async def set_queue_dedication(
        self, queue_label: str, worker_ids: list[str]
    ) -> None: ...

    # queue transport state (Phase 7: durable pause reasons + playback modes,
    # keyed by queue LABEL — a manager restart no longer unpauses queues)
    async def queue_pauses(self) -> dict[str, str]: ...
    async def set_queue_pause(self, queue_label: str, reason: str | None) -> None: ...
    async def queue_modes(self) -> dict[str, str]: ...
    async def set_queue_mode(self, queue_label: str, mode: str | None) -> None: ...

    # queue rename (migrate every row keyed on a queue name)
    async def rename_queue(self, old: str, new: str) -> None: ...

    # Repo CI state (the dispatch gate's input, refreshed by the reconciler).
    async def repo_ci(self) -> dict[str, dict[str, Any]]: ...
    async def set_repo_ci(
        self,
        repo: str,
        *,
        state: str,
        head_sha: str | None,
        url: str | None,
        detail: str | None,
    ) -> str | None: ...
    async def set_repo_ci_fix(self, repo: str, *, fix_task: str, fix_sha: str) -> None: ...

    # events
    async def append_event(
        self,
        kind: str,
        *,
        run_id: str | None = None,
        queue: str | None = None,
        task: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int: ...
    async def events_since(self, cursor: int, *, limit: int = 500) -> list[dict[str, Any]]: ...
    async def max_event_id(self) -> int: ...
    async def run_events(self, run_id: str) -> list[dict[str, Any]]: ...

    # stats
    async def stats_overall(self) -> dict[str, Any]: ...
    async def stats_by_worker(self) -> list[dict[str, Any]]: ...
    async def stats_by_backend(self) -> list[dict[str, Any]]: ...
    async def stats_by_model(self) -> list[dict[str, Any]]: ...
    async def stats_by_queue(self) -> list[dict[str, Any]]: ...
    async def stats_by_enhanced(self) -> list[dict[str, Any]]: ...

    # enhancement telemetry (the manager's enhance-brief requests)
    async def record_enhancement(
        self,
        enhancement_id: str,
        *,
        queue: str | None,
        task: str | None,
        model: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        duration_ms: int | None,
        ok: bool,
        error: str | None = None,
    ) -> None: ...
    async def enhancements_summary(self) -> dict[str, Any]: ...


def _qkey(queue: str | None) -> str:
    """Normalize a queue name to its storage key ('' = main)."""
    return queue or ""


def _parse_since(since: str) -> datetime:
    """Parse an ISO-8601 ``since`` bound into a tz-aware datetime.

    The analytics UI sends ``Date.toISOString()`` (e.g. ``2026-07-01T00:00:00.000Z``).
    asyncpg binds to ``timestamptz`` only from a datetime, not a str; a naive
    value is assumed UTC so the comparison matches how timestamps are stored.
    """
    dt = datetime.fromisoformat(since)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


class SqlRunner(Protocol):
    """The statement-execution surface both dialects provide: asyncpg's
    connection satisfies it structurally; the SQLite runner translates the
    Postgres SQL text and executes it on its serialized connection."""

    async def execute(self, query: str, *args: Any) -> Any: ...
    async def fetch(self, query: str, *args: Any) -> list[Any]: ...
    async def fetchrow(self, query: str, *args: Any) -> Any: ...
    async def fetchval(self, query: str, *args: Any) -> Any: ...


# --------------------------------------------------------------------------- #
# The shared query layer (Postgres dialect; one implementation of every verb)
# --------------------------------------------------------------------------- #


class SqlStoreBase:
    """Every store verb, written once against :class:`SqlRunner`.

    Subclasses supply the two seams: ``_connection()`` (a runner for
    single-statement calls) and ``_transaction()`` (a runner whose statements
    commit or roll back atomically). SQL is authored in Postgres dialect; the
    SQLite subclass translates text at execution time (Phase 9's "one query
    layer, dialect seam only").
    """

    def _connection(self) -> AbstractAsyncContextManager[SqlRunner]:
        raise NotImplementedError

    def _transaction(self) -> AbstractAsyncContextManager[SqlRunner]:
        raise NotImplementedError

    async def init(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # ---- workers ---------------------------------------------------------- #

    async def register_worker(
        self,
        worker_id: str,
        *,
        backend: str,
        queues: list[str] | None,
        priorities: list[int] | None,
        models: list[str] | None = None,
        mcps: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO nightshift.workers
                    (id, backend, queues, priorities, models, mcps, status, meta,
                     registered_at, last_checkin_at, last_heartbeat_at)
                VALUES ($1, $2, $3::jsonb, $4::jsonb, $5::jsonb, $6::jsonb,
                        'idle', $7::jsonb, now(), now(), now())
                ON CONFLICT (id) DO UPDATE SET
                    backend = EXCLUDED.backend,
                    queues = EXCLUDED.queues,
                    priorities = EXCLUDED.priorities,
                    models = EXCLUDED.models,
                    mcps = EXCLUDED.mcps,
                    status = 'idle',
                    meta = EXCLUDED.meta,
                    last_checkin_at = now(),
                    last_heartbeat_at = now()
                RETURNING *
                """,
                worker_id,
                backend,
                json.dumps(queues) if queues is not None else None,
                json.dumps(priorities) if priorities is not None else None,
                json.dumps(models or []),
                json.dumps(mcps or []),
                json.dumps(meta or {}),
            )
            return _worker_row(row)

    async def set_worker_status(
        self,
        worker_id: str,
        *,
        status: str,
        current_task: str | None = None,
        current_queue: str | None = None,
        current_run_id: str | None = None,
    ) -> None:
        async with self._connection() as conn:
            await conn.execute(
                """
                UPDATE nightshift.workers
                SET status = $2, current_task = $3, current_queue = $4,
                    current_run_id = $5, last_heartbeat_at = now()
                WHERE id = $1
                """,
                worker_id, status, current_task, current_queue, current_run_id,
            )

    async def heartbeat_worker(self, worker_id: str) -> None:
        async with self._connection() as conn:
            await conn.execute(
                "UPDATE nightshift.workers SET last_heartbeat_at = now() WHERE id = $1",
                worker_id,
            )

    async def list_workers(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch("SELECT * FROM nightshift.workers ORDER BY id")
        return [_worker_row(r) for r in rows]

    async def get_worker(self, worker_id: str) -> dict[str, Any] | None:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM nightshift.workers WHERE id = $1", worker_id
            )
        return _worker_row(row) if row else None

    async def expire_stale_workers(self, ttl_seconds: float) -> list[str]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                """
                UPDATE nightshift.workers
                SET status = 'offline'
                WHERE status <> 'offline'
                  AND last_heartbeat_at < now() - ($1 || ' seconds')::interval
                RETURNING id
                """,
                str(int(ttl_seconds)),
            )
        return [r["id"] for r in rows]

    # ---- attempts ---------------------------------------------------------- #

    async def create_attempt(
        self,
        attempt_id: str,
        *,
        task: str,
        queue: str | None,
        worker_id: str | None,
        backend: str | None,
        model: str | None,
        base_ref: str | None,
        ttl_seconds: float,
        title: str | None = None,
        body: str | None = None,
        notes: str | None = None,
        required_mcps: list[str] | None = None,
        repo: str | None = None,
        validate_cmd: str | None = None,
        state: str = "running",
        enhanced: bool = False,
        workflow: dict[str, Any] | None = None,
        kind: str | None = None,
        schedule: str | None = None,
    ) -> dict[str, Any] | None:
        # The ON CONFLICT predicate must match the partial unique index
        # (attempts_live_task_uniq) in migration 20260731000004 *verbatim*
        # for index inference (invariant 1: one live attempt per task).
        # A non-live attempt (resolve child) never trips it and carries no
        # deadline.
        async with self._connection() as conn:
            row = await conn.fetchrow(
                f"""
                INSERT INTO nightshift.attempts
                    (id, task, queue, worker_id, backend, model, repo,
                     required_mcps, validate_cmd, state, title, body, notes,
                     enhanced, base_ref, workflow, kind, schedule, started_at,
                     acquired_at,
                     heartbeat_at, deadline_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11,
                        $12, $13, $14, $15, $17::jsonb, $18, $19, now(), now(), now(),
                        CASE WHEN $10 IN ({_ATTEMPT_LIVE_SQL})
                             THEN now() + ($16 || ' seconds')::interval END)
                ON CONFLICT (queue, task) WHERE state IN ({_ATTEMPT_LIVE_SQL})
                DO NOTHING
                RETURNING *
                """,
                attempt_id, task, _qkey(queue), worker_id, backend, model, repo,
                json.dumps(required_mcps or []), validate_cmd, state, title, body,
                notes, enhanced, base_ref, str(int(ttl_seconds)),
                json.dumps(workflow) if workflow is not None else None,
                kind, schedule,
            )
        return _attempt_row(row) if row else None

    async def get_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM nightshift.attempts WHERE id = $1", attempt_id
            )
        return _attempt_row(row) if row else None

    async def update_attempt(self, attempt_id: str, **fields: Any) -> None:
        if not fields:
            return
        _check_attempt_fields(fields, allow_state=True)
        sets, values = _attempt_set_sql(fields, fields.get("state"), start=2)
        async with self._connection() as conn:
            await conn.execute(
                f"UPDATE nightshift.attempts SET {sets} WHERE id = $1",
                attempt_id, *values,
            )

    async def live_attempts(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM nightshift.attempts WHERE state IN ({_ATTEMPT_LIVE_SQL})"
            )
        return [_attempt_row(r) for r in rows]

    async def list_attempts(
        self,
        *,
        limit: int = 200,
        queue: str | None = None,
        worker_id: str | None = None,
        since: str | None = None,
        schedule: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if queue is not None:
            values.append(_qkey(queue))
            clauses.append(f"queue = ${len(values)}")
        if worker_id is not None:
            values.append(worker_id)
            clauses.append(f"worker_id = ${len(values)}")
        if since is not None:
            # ISO-8601 timestamp lower bound on the run's start; used by the
            # analytics UI's time windows (24h / 7d / …). Parse to a datetime so
            # asyncpg can bind it to timestamptz (it rejects a bare str); the
            # SQLite seam re-serializes datetimes to the same ISO format.
            values.append(_parse_since(since))
            clauses.append(f"started_at >= ${len(values)}")
        if schedule is not None:
            values.append(schedule)
            clauses.append(f"schedule = ${len(values)}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(limit)
        async with self._connection() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM nightshift.attempts {where} "
                f"ORDER BY started_at DESC LIMIT ${len(values)}",
                *values,
            )
        return [_attempt_row(r) for r in rows]

    async def heartbeat_attempt(self, attempt_id: str, ttl_seconds: float) -> None:
        async with self._connection() as conn:
            await conn.execute(
                f"""
                UPDATE nightshift.attempts
                SET heartbeat_at = now(),
                    deadline_at = now() + ($2 || ' seconds')::interval
                WHERE id = $1 AND state IN ({_ATTEMPT_LIVE_SQL})
                """,
                attempt_id, str(int(ttl_seconds)),
            )

    async def started_tasks(self, queue: str | None) -> set[str]:
        """The queue's task names that have ever been attempted — running,
        finished, or failed.

        "Has begun" in the repo-import sense (``nightshift.repo_tasks``): a
        re-published brief may overwrite a queued task, but not one a worker
        has already been handed. Any attempt row at all counts, because the
        worker had the brief text from the moment it was dispatched — a later
        rewrite would put a task in History whose brief nobody ran.
        """
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT task FROM nightshift.attempts WHERE queue = $1",
                _qkey(queue),
            )
        return {r["task"] for r in rows}

    # ---- transitions ------------------------------------------------------ #

    async def apply_transition(
        self,
        t: Transition,
        *,
        expected_status: str,
        expected_worker_id: str | None = None,
    ) -> list[int] | None:
        """Apply one lifecycle transition in a single transaction.

        The CAS is the guarded attempt UPDATE: it matches only while the
        attempt is in ``expected_status`` (and owned by ``expected_worker_id``
        when given). No match → rollback, no writes, ``None`` (invariant 2).
        Events are inserted in the same transaction (outbox, invariant 3);
        their ids come back for post-commit SSE.
        """
        _check_attempt_fields(t.fields, allow_state=False)
        sets, values = _attempt_set_sql(t.fields, t.state, start=5)
        extra = f", {sets}" if sets else ""
        async with self._transaction() as conn:
            row = await conn.fetchrow(
                f"""
                UPDATE nightshift.attempts
                SET state = $2{extra}
                WHERE id = $1 AND state = $3
                  AND ($4::text IS NULL OR worker_id = $4)
                RETURNING id
                """,
                t.ref.id, t.state, expected_status, expected_worker_id, *values,
            )
            if row is None:
                return None
            qk, task = _qkey(t.ref.queue), t.ref.task
            hold = t.effects.hold
            if hold is not None:
                await conn.execute(
                    _TASK_UPSERT_SQL,
                    qk, task, hold.kind, hold.reason, None, hold.retry_eligible,
                )
            match t.effects.progress:
                case Progress.INCREMENT:
                    await conn.execute(
                        _TASK_INCREMENT_SQL, qk, task, t.effects.next_eligible_in
                    )
                case Progress.RESET:
                    await conn.execute(_TASK_RESET_SQL, qk, task)
                case Progress.NONE:
                    pass
                case _:
                    assert_never(t.effects.progress)
            if hold is None and t.effects.clear_hold:
                await conn.execute(_TASK_DELETE_IF_CLEAN_SQL, qk, task)
                await conn.execute(_TASK_DEMOTE_SQL, qk, task)
            ids: list[int] = []
            for ev in t.events:
                ids.append(await conn.fetchval(
                    """
                    INSERT INTO nightshift.events (kind, run_id, queue, task, payload, ts)
                    VALUES ($1, $2, $3, $4, $5::jsonb, now())
                    RETURNING id
                    """,
                    ev.kind, ev.run_id, ev.queue, ev.task, json.dumps(ev.payload or {}),
                ))
            return ids

    # ---- task state ------------------------------------------------------- #

    async def set_task_state(
        self,
        queue: str | None,
        task: str,
        state: str,
        *,
        blocked_reason: str | None = None,
        repo: str | None = None,
        retry_eligible: bool = False,
    ) -> None:
        async with self._connection() as conn:
            await conn.execute(
                _TASK_UPSERT_SQL,
                _qkey(queue), task, state, blocked_reason, repo, retry_eligible,
            )

    async def get_task_state(self, queue: str | None, task: str) -> dict[str, Any] | None:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM nightshift.tasks WHERE queue = $1 AND task = $2",
                _qkey(queue), task,
            )
        return dict(row) if row else None

    async def list_blocked(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                f"SELECT {', '.join(_TASK_VIEW_COLUMNS)} "
                "FROM nightshift.tasks WHERE state = 'blocked'"
            )
        return [dict(r) for r in rows]

    async def expired_attempts(self, queue: str | None) -> list[dict[str, Any]]:
        """The queue's tasks whose latest attempt expired, as attempt rows.

        A later attempt supersedes the expiry, and so does the operator setting
        the task to Ready, which is recorded as a ``task_released`` event
        carrying the expired attempt's id."""
        async with self._connection() as conn:
            rows = await conn.fetch(
                """
                SELECT a.* FROM nightshift.attempts a
                WHERE a.queue = $1 AND a.state = 'expired'
                  AND NOT EXISTS (
                    SELECT 1 FROM nightshift.attempts b
                    WHERE b.queue = a.queue AND b.task = a.task
                      AND b.started_at > a.started_at)
                  AND NOT EXISTS (
                    SELECT 1 FROM nightshift.events e
                    WHERE e.run_id = a.id AND e.kind = 'task_released')
                """,
                _qkey(queue),
            )
        return [_attempt_row(r) for r in rows]

    async def tasks_in_state(self, state: str) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT queue, task, state, repo, blocked_reason FROM nightshift.tasks WHERE state = $1",
                state,
            )
        return [dict(r) for r in rows]

    async def retryable_tasks(self, queue: str | None) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                """
                SELECT queue, task, state, blocked_reason FROM nightshift.tasks
                WHERE queue = $1 AND (state = 'failed' OR (state = 'blocked' AND retry_eligible))
                """,
                _qkey(queue),
            )
        return [dict(r) for r in rows]

    async def clear_task_state(
        self, queue: str | None, task: str, *, reset_progress: bool = False
    ) -> None:
        """Clear a task's hold. ``reset_progress`` (a landed resolve — real
        progress) also zeroes the retry counter, deleting the row outright;
        otherwise the counter survives on a demoted row while the backoff is
        cleared (an explicit release means "dispatchable now")."""
        async with self._transaction() as conn:
            if reset_progress:
                await conn.execute(
                    "DELETE FROM nightshift.tasks WHERE queue = $1 AND task = $2",
                    _qkey(queue), task,
                )
                return
            await conn.execute(_TASK_RELEASE_DELETE_SQL, _qkey(queue), task)
            await conn.execute(_TASK_RELEASE_DEMOTE_SQL, _qkey(queue), task)

    async def tasks_backing_off(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                """
                SELECT queue, task, next_eligible_at FROM nightshift.tasks
                WHERE next_eligible_at IS NOT NULL AND next_eligible_at > now()
                """
            )
        return [dict(r) for r in rows]

    async def clear_task_backoff(self, queue: str | None, task: str) -> None:
        async with self._connection() as conn:
            await conn.execute(
                """
                UPDATE nightshift.tasks
                SET next_eligible_at = NULL, updated_at = now()
                WHERE queue = $1 AND task = $2 AND next_eligible_at IS NOT NULL
                """,
                _qkey(queue), task,
            )

    # ---- queue dedication / transport state -------------------------------- #

    async def queue_dedication(self) -> dict[str, list[str]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT queue, worker_id FROM nightshift.queue_routing ORDER BY queue"
            )
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r["queue"], []).append(r["worker_id"])
        return out

    async def set_queue_dedication(
        self, queue_label: str, worker_ids: list[str]
    ) -> None:
        cleaned = [w for w in worker_ids if w]
        async with self._connection() as conn:
            await conn.execute(
                "DELETE FROM nightshift.queue_routing WHERE queue = $1",
                queue_label,
            )
            for wid in cleaned:
                await conn.execute(
                    """
                    INSERT INTO nightshift.queue_routing (queue, worker_id)
                    VALUES ($1, $2)
                    ON CONFLICT (queue, worker_id) DO NOTHING
                    """,
                    queue_label, wid,
                )

    async def queue_pauses(self) -> dict[str, str]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT queue, paused_reason FROM nightshift.queue_state "
                "WHERE paused_reason IS NOT NULL"
            )
        return {r["queue"]: r["paused_reason"] for r in rows}

    async def set_queue_pause(self, queue_label: str, reason: str | None) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO nightshift.queue_state (queue, paused_reason, updated_at)
                VALUES ($1, $2, now())
                ON CONFLICT (queue) DO UPDATE SET
                    paused_reason = EXCLUDED.paused_reason, updated_at = now()
                """,
                queue_label, reason,
            )
            await conn.execute(_QUEUE_STATE_PRUNE_SQL, queue_label)

    async def queue_modes(self) -> dict[str, str]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT queue, mode FROM nightshift.queue_state "
                "WHERE mode IS NOT NULL"
            )
        return {r["queue"]: r["mode"] for r in rows}

    async def set_queue_mode(self, queue_label: str, mode: str | None) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO nightshift.queue_state (queue, mode, updated_at)
                VALUES ($1, $2, now())
                ON CONFLICT (queue) DO UPDATE SET
                    mode = EXCLUDED.mode, updated_at = now()
                """,
                queue_label, mode,
            )
            await conn.execute(_QUEUE_STATE_PRUNE_SQL, queue_label)

    async def rename_queue(self, old: str, new: str) -> None:
        """Repoint every queue-keyed row from ``old`` to ``new`` (playlists only;
        the main queue is never renamed). Playlist queue keys equal the playlist
        name across attempts/tasks/events/queue_routing/queue_state, so one
        value maps them all."""
        if not old or old == new:
            return
        async with self._connection() as conn:
            for table in ("attempts", "tasks", "events", "queue_routing",
                          "queue_state"):
                await conn.execute(
                    f"UPDATE nightshift.{table} SET queue = $2 WHERE queue = $1",
                    old, new,
                )

    # ---- repo CI state ------------------------------------------------------ #

    async def repo_ci(self) -> dict[str, dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT repo, state, head_sha, url, detail, fix_task, fix_sha, "
                "updated_at FROM nightshift.repo_ci"
            )
        return {r["repo"]: dict(r) for r in rows}

    async def set_repo_ci(
        self,
        repo: str,
        *,
        state: str,
        head_sha: str | None,
        url: str | None,
        detail: str | None,
    ) -> str | None:
        """Upsert the repo's CI row, returning the state it replaced.

        The previous state is the transition edge every caller needs: green->red
        spawns a fix task, red->green resumes dispatch. Returns ``None`` the
        first time a repo is seen.
        """
        async with self._transaction() as conn:
            prior = await conn.fetchrow(
                "SELECT state FROM nightshift.repo_ci WHERE repo = $1", repo
            )
            previous = prior["state"] if prior else None
            # A state change clears the fix marker: the next red is a new
            # failure and deserves its own fix task.
            if previous != state:
                await conn.execute(
                    """
                    INSERT INTO nightshift.repo_ci
                        (repo, state, head_sha, url, detail, fix_task, fix_sha, updated_at)
                    VALUES ($1, $2, $3, $4, $5, NULL, NULL, now())
                    ON CONFLICT (repo) DO UPDATE SET
                        state = EXCLUDED.state, head_sha = EXCLUDED.head_sha,
                        url = EXCLUDED.url, detail = EXCLUDED.detail,
                        fix_task = NULL, fix_sha = NULL, updated_at = EXCLUDED.updated_at
                    """,
                    repo, state, head_sha, url, detail,
                )
            else:
                await conn.execute(
                    """
                    UPDATE nightshift.repo_ci
                    SET head_sha = $2, url = $3, detail = $4, updated_at = now()
                    WHERE repo = $1
                    """,
                    repo, head_sha, url, detail,
                )
        return previous

    async def set_repo_ci_fix(self, repo: str, *, fix_task: str, fix_sha: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE nightshift.repo_ci SET fix_task = $2, fix_sha = $3 WHERE repo = $1",
                repo, fix_task, fix_sha,
            )

    # ---- events ------------------------------------------------------------ #

    async def append_event(
        self,
        kind: str,
        *,
        run_id: str | None = None,
        queue: str | None = None,
        task: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        async with self._connection() as conn:
            return await conn.fetchval(
                """
                INSERT INTO nightshift.events (kind, run_id, queue, task, payload, ts)
                VALUES ($1, $2, $3, $4, $5::jsonb, now())
                RETURNING id
                """,
                kind, run_id, queue, task, json.dumps(payload or {}),
            )

    async def events_since(self, cursor: int, *, limit: int = 500) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT * FROM nightshift.events WHERE id > $1 ORDER BY id LIMIT $2",
                cursor, limit,
            )
        return [_event_row(r) for r in rows]

    async def max_event_id(self) -> int:
        async with self._connection() as conn:
            value = await conn.fetchval("SELECT COALESCE(max(id), 0) FROM nightshift.events")
        return int(value or 0)

    async def run_events(self, run_id: str) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT * FROM nightshift.events WHERE run_id = $1 ORDER BY id", run_id
            )
        return [_event_row(r) for r in rows]

    # ---- stats -------------------------------------------------------------- #

    async def stats_overall(self) -> dict[str, Any]:
        async with self._connection() as conn:
            row = await conn.fetchrow("SELECT * FROM nightshift.stats_overall")
        return dict(row)

    async def stats_by_worker(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch("SELECT * FROM nightshift.stats_by_worker ORDER BY worker_id")
        return [dict(r) for r in rows]

    async def stats_by_backend(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch("SELECT * FROM nightshift.stats_by_backend ORDER BY backend")
        return [dict(r) for r in rows]

    async def stats_by_model(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch("SELECT * FROM nightshift.stats_by_model ORDER BY model")
        return [dict(r) for r in rows]

    async def stats_by_queue(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch("SELECT * FROM nightshift.stats_by_queue ORDER BY queue")
        return [dict(r) for r in rows]

    async def stats_by_enhanced(self) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT * FROM nightshift.stats_by_enhanced ORDER BY enhanced"
            )
        # SQLite hands the grouped boolean back as 0/1; widen it here (the
        # row adapters key off column names only for attempt rows).
        out = []
        for r in rows:
            d = dict(r)
            d["enhanced"] = bool(d.get("enhanced"))
            out.append(d)
        return out

    # ---- enhancement telemetry --------------------------------------------- #

    async def record_enhancement(
        self,
        enhancement_id: str,
        *,
        queue: str | None,
        task: str | None,
        model: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        duration_ms: int | None,
        ok: bool,
        error: str | None = None,
    ) -> None:
        async with self._connection() as conn:
            await conn.execute(
                """
                INSERT INTO nightshift.enhancements
                    (id, queue, task, model, input_tokens, output_tokens,
                     duration_ms, ok, error, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, now())
                """,
                enhancement_id, _qkey(queue), task, model, input_tokens,
                output_tokens, duration_ms, ok, error,
            )

    async def enhancements_summary(self) -> dict[str, Any]:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    count(*)                                   AS total,
                    count(*) FILTER (WHERE ok)                 AS succeeded,
                    count(*) FILTER (WHERE NOT ok)             AS failed,
                    coalesce(sum(input_tokens), 0)             AS total_input_tokens,
                    coalesce(sum(output_tokens), 0)            AS total_output_tokens,
                    coalesce(avg(duration_ms) FILTER (WHERE duration_ms IS NOT NULL), 0)
                                                               AS avg_duration_ms
                FROM nightshift.enhancements
                """
            )
        return dict(row)


# --------------------------------------------------------------------------- #
# Postgres store (PgPoolLike — no direct asyncpg)
# --------------------------------------------------------------------------- #


class PgStore(SqlStoreBase):
    """Durable store over a structural :class:`PgPoolLike` pool.

    Never imports ``asyncpg`` (Invariant 3 / ``no-inline-asyncpg``); the pool is
    handed in. Rows come back as mappings; we coerce to plain dicts so callers
    don't depend on the driver's record type.
    """

    def __init__(self, pool: PgPoolLike) -> None:
        self._pool = pool

    async def close(self) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def _connection(self):
        async with self._pool.acquire() as conn:
            yield conn

    @asynccontextmanager
    async def _transaction(self):
        async with self._pool.acquire() as conn, conn.transaction():
            yield conn


def _jsonish(value: Any) -> Any:
    """Decode a JSONB column that the driver may hand back as a string."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _worker_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["queues"] = _jsonish(d.get("queues"))
    d["priorities"] = _jsonish(d.get("priorities"))
    d["models"] = _jsonish(d.get("models")) or []
    d["mcps"] = _jsonish(d.get("mcps")) or []
    d["meta"] = _jsonish(d.get("meta")) or {}
    return d


def _attempt_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    if "required_mcps" in d:
        d["required_mcps"] = _jsonish(d.get("required_mcps")) or []
    if "usage" in d:
        d["usage"] = _jsonish(d.get("usage"))
    if "timings" in d:
        d["timings"] = _jsonish(d.get("timings"))
    if "workflow" in d:
        d["workflow"] = _jsonish(d.get("workflow"))
    return d


def _event_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = _jsonish(d.get("payload")) or {}
    return d


# --------------------------------------------------------------------------- #
# Factory
# --------------------------------------------------------------------------- #


async def open_store(dsn: str | None = None) -> NightshiftStore:
    """Open the durable store from the environment, or an in-memory fallback.

    Uses Postgres (``PgStore``) when a DSN is available (``dsn`` arg, else
    ``NIGHTSHIFT_PG_DSN``), else an in-memory SQLite store so a co-located
    single-machine run needs no DB. Both backend imports are local to this
    factory: asyncpg so the module never imports a PG client at top level,
    and ``store_sqlite`` because it imports this module (the shared query
    layer) at its own top level.
    """
    dsn = dsn or os.environ.get("NIGHTSHIFT_PG_DSN")
    if not dsn:
        from nightshift.manager.store_sqlite import SqliteStore

        store: NightshiftStore = SqliteStore()
        await store.init()
        return store
    # The single asyncpg seam (`nightshift.pg`) owns the client; we only ever
    # hold the structural PgPoolLike it returns.
    from nightshift.pg import open_pool

    pool = await open_pool(dsn)
    pg_store = PgStore(pool)
    await pg_store.init()
    return pg_store
