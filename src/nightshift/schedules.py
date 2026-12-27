"""Schedules: a saved rule plus a task template that creates an ordinary task
each time it comes due (docs/specs/2026-12-24-scheduled-tasks-spec.md).

A schedule is ``<queue>/schedules/<id>.md`` in the content store, the only
record of its rule, status and position. This module owns the rule grammar, the
slot arithmetic and that file; it knows nothing about the manager.

Every function that writes also leaves the write uncommitted. The caller runs
it and the commit in one tasks-repo executor job, so an edit and a firing can
never interleave.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from nightshift.auto_import import PROVENANCE_KEY, SOURCE_DIGEST_KEY
from nightshift.queue_config import load_order, save_order
from nightshift.spawn_daily import (
    is_completed,
    is_disabled,
    is_failed,
    is_quarantined,
    slugify,
    split_frontmatter,
)
from nightshift.task_files import (
    delete_task,
    read_task,
    render_new_brief,
    rewrite_brief,
    set_frontmatter_text,
)


SCHEDULES_DIR = "schedules"
RUN_KIND = "scheduled"
# A worker runs each lane on its own thread, so a scheduled run and an ordinary
# task never wait for each other. No lane means both kinds, one at a time.
TASK_LANE = "tasks"
SCHEDULED_LANE = "scheduled"
# The schedules of the built-in reviewers (nightshift.janitor). No other schedule
# may have these ids, and they cannot be deleted or converted, which would
# separate them from their inventories and findings.
JANITOR_ID = "_janitor"
QUANT_ID = "_quant"
_RESERVED = {JANITOR_ID: "the Janitor", QUANT_ID: "the Quant review"}
ACTIVE = "active"
PAUSED = "paused"
MIN_PERIOD = timedelta(minutes=15)

# ``paused_reason`` values. Only a failure pause is lifted by a later success.
BY_OPERATOR = "operator"
BY_FAILURE = "run failed"



def in_lane(kind: object, lane: str | None) -> bool:
    """Whether a task or attempt of this ``kind`` belongs to ``lane``."""
    return lane is None or (kind == RUN_KIND) == (lane == SCHEDULED_LANE)


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

# Keys that belong to the schedule and are never copied to a run.
_SCHEDULE_KEYS = (
    "schedule", "timezone", "status", "paused_reason", "paused_by",
    "anchor", "last_slot", "last_task", PROVENANCE_KEY, SOURCE_DIGEST_KEY,
    # A built-in reviewer's settings.
    "areas_per_run", "max_findings", "max_thermo", "max_cleanup", "max_open",
    "thermo", "cleanup",
    "auto_promote", "finding_priority",
)
# State a task may carry that must not survive becoming a template.
_TASK_STATE_KEYS = (
    "disabled", "failed", "failed_reason", "quarantined", "quarantine_reason",
    "completed", "kind",
)
# Task features a schedule cannot use, with the name the form shows.
_UNSUPPORTED = {
    "workflow": "a workflow", "loop": "loop", "split": "split",
    "autosplit": "autosplit", "evergreen": "evergreen",
    "attachments": "attachments",
}


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Rule:
    """A parsed rule: ``every`` set, or ``at`` with ``days`` or ``month_day``."""

    every: timedelta | None = None
    at: time | None = None
    days: frozenset[int] = frozenset()
    month_day: int | None = None


def _parse_time(text: str) -> time:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise ValueError(f"not a time: {text!r} (use 24-hour HH:MM)")
    return time(int(match[1]), int(match[2]))


def parse_rule(text: str) -> Rule:
    """Parse a rule, raising ``ValueError`` with an operator-facing message."""
    clean = " ".join(str(text or "").lower().split())
    if match := re.fullmatch(r"every (\d+)([mhdw])", clean):
        try:
            period = timedelta(**{_UNITS[match[2]]: int(match[1])})
        except OverflowError as exc:
            raise ValueError("that interval is too long") from exc
        if period < MIN_PERIOD:
            raise ValueError("the shortest interval is 15 minutes")
        if period > timedelta(days=366):
            raise ValueError("the longest interval is 366 days")
        return Rule(every=period)
    if match := re.fullmatch(r"monthly on (\d{1,2}) at (\S+)", clean):
        if not 1 <= int(match[1]) <= 31:
            raise ValueError("the day of the month must be 1 to 31")
        return Rule(at=_parse_time(match[2]), month_day=int(match[1]))
    if match := re.fullmatch(r"(\S+) at (\S+)", clean):
        names = DAYS if match[1] == "daily" else tuple(match[1].split(","))
        if unknown := [n for n in names if n not in DAYS]:
            raise ValueError(f"not a weekday: {unknown[0]!r}")
        return Rule(
            at=_parse_time(match[2]),
            days=frozenset(DAYS.index(n) for n in names),
        )
    raise ValueError(f"not a schedule: {text!r}")


def parse_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or ""))
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError(f"unknown timezone: {name!r}") from exc


def _to_utc(day: date, at: time, zone: ZoneInfo) -> datetime:
    """Local wall-clock time as UTC. A time skipped by daylight saving moves to
    the first minute after the gap; a repeated one means its first occurrence."""
    local = datetime.combine(day, at)
    while True:
        moment = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if moment.astimezone(zone).replace(tzinfo=None) == local:
            return moment
        local += timedelta(minutes=1)


def _matches(rule: Rule, day: date) -> bool:
    if rule.month_day is None:
        return day.weekday() in rule.days
    last = calendar.monthrange(day.year, day.month)[1]
    return day.day == min(rule.month_day, last)


def latest_slot(
    rule: Rule, zone: ZoneInfo, anchor: datetime, now: datetime
) -> datetime | None:
    """The most recent slot at or before ``now`` (UTC), or ``None``."""
    if rule.every is not None:
        count = (now - anchor) // rule.every
        return anchor + count * rule.every if count >= 1 else None
    assert rule.at is not None
    day = now.astimezone(zone).date()
    for back in range(63):
        candidate = day - timedelta(days=back)
        if _matches(rule, candidate):
            slot = _to_utc(candidate, rule.at, zone)
            if slot <= now:
                return slot
    return None


def next_slots(
    rule: Rule, zone: ZoneInfo, anchor: datetime, now: datetime, count: int = 3
) -> list[datetime]:
    """The next ``count`` slots strictly after ``now`` (UTC)."""
    if rule.every is not None:
        first = max((now - anchor) // rule.every + 1, 1)
        return [anchor + (first + i) * rule.every for i in range(count)]
    assert rule.at is not None
    out: list[datetime] = []
    day = now.astimezone(zone).date()
    while len(out) < count:
        if _matches(rule, day):
            slot = _to_utc(day, rule.at, zone)
            if slot > now:
                out.append(slot)
        day += timedelta(days=1)
    return out


# --------------------------------------------------------------------------- #
# The schedule file
# --------------------------------------------------------------------------- #


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moment(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Schedule:
    id: str
    title: str
    rule_text: str
    timezone: str
    active: bool
    paused_reason: str | None
    paused_by: str | None
    last_slot: datetime | None
    last_task: str | None
    no_change: str
    anchor: datetime | None
    # Set when the file cannot be used; such a schedule never fires.
    error: str | None = None

    def due_slot(self, now: datetime) -> datetime | None:
        """The one slot to run now, or ``None``. Only the latest slot is ever
        considered, which is what makes missed slots fast-forward."""
        if self.error or self.last_slot is None:
            return None
        slot = latest_slot(
            parse_rule(self.rule_text), ZoneInfo(self.timezone),
            self.anchor or self.last_slot, now,
        )
        return slot if slot is not None and slot > self.last_slot else None

    def upcoming(self, now: datetime, count: int = 3) -> list[datetime]:
        if self.error or self.last_slot is None:
            return []
        return next_slots(
            parse_rule(self.rule_text), ZoneInfo(self.timezone),
            self.anchor or self.last_slot, now, count,
        )


def _dir(tasks_root: Path, tasks_rel: str) -> Path:
    return tasks_root / tasks_rel / SCHEDULES_DIR


def _path(tasks_root: Path, tasks_rel: str, schedule_id: str) -> Path:
    base = _dir(tasks_root, tasks_rel).resolve()
    path = (base / f"{schedule_id}.md").resolve()
    if path.parent != base or not path.is_file():
        raise FileNotFoundError(schedule_id)
    return path


def _load(path: Path) -> Schedule:
    meta = split_frontmatter(path.read_text(errors="replace"))[0]

    def text(key: str) -> str | None:
        return str(meta[key]) if meta.get(key) not in (None, "") else None

    last_slot = _moment(meta.get("last_slot"))
    error = None
    try:
        parse_rule(text("schedule") or "")
        parse_timezone(text("timezone") or "")
        if last_slot is None:
            raise ValueError("last_slot is missing or unreadable")
    except ValueError as exc:
        error = str(exc)
    return Schedule(
        id=path.stem,
        title=text("title") or path.stem,
        rule_text=text("schedule") or "",
        timezone=text("timezone") or "",
        active=meta.get("status") != PAUSED,
        paused_reason=text("paused_reason"),
        paused_by=text("paused_by"),
        last_slot=last_slot,
        last_task=text("last_task"),
        no_change=text("no_change") or "success",
        anchor=_moment(meta.get("anchor")),
        error=error,
    )


def list_schedules(tasks_root: Path, tasks_rel: str = "main") -> list[Schedule]:
    return [_load(p) for p in sorted(_dir(tasks_root, tasks_rel).glob("*.md"))]


def read_schedule(tasks_root: Path, tasks_rel: str, schedule_id: str) -> Schedule:
    return _load(_path(tasks_root, tasks_rel, schedule_id))


def schedule_brief(tasks_root: Path, tasks_rel: str, schedule_id: str) -> dict:
    """The template in :func:`read_task`'s shape, so the task form can load it."""
    _path(tasks_root, tasks_rel, schedule_id)
    return read_task(
        tasks_root, schedule_id, f"{tasks_rel}/{SCHEDULES_DIR}", config_rel=tasks_rel
    )


def _write_meta(path: Path, changes: dict[str, object | None]) -> None:
    path.write_text(set_frontmatter_text(path.read_text(errors="replace"), changes))


def _free_name(directory: Path, name: str) -> str:
    candidate, n = name, 2
    while (directory / f"{candidate}.md").exists():
        candidate, n = f"{name}-{n}", n + 1
    return candidate


def refuse_reserved(schedule_id: str) -> None:
    if owner := _RESERVED.get(schedule_id):
        raise ValueError(
            f"{schedule_id} is reserved for {owner}, which is changed on the "
            "playlist's info page"
        )


def check_supported(meta: dict[str, object]) -> None:
    for key, label in _UNSUPPORTED.items():
        if meta.get(key):
            raise ValueError(f"a scheduled task cannot use {label}")


def _timing(rule: str, timezone: str, no_change: str, now: datetime) -> dict:
    """Validated timing keys, with the position set to now so that saving never
    causes an immediate run."""
    parse_rule(rule)
    parse_timezone(timezone)
    if no_change not in ("success", "failure"):
        raise ValueError("no_change must be 'success' or 'failure'")
    return {
        "schedule": " ".join(rule.lower().split()),
        "timezone": timezone,
        "no_change": None if no_change == "success" else no_change,
        "anchor": stamp(now),
        "last_slot": stamp(now),
    }


def _same_timing(current: Schedule, rule: str, timezone: str) -> bool:
    """Compares rules, not their text: the form writes "every 1w" as "every 7d"."""
    return (
        not current.error and timezone == current.timezone
        and parse_rule(rule) == parse_rule(current.rule_text)
    )


def _status(paused: bool) -> dict[str, object | None]:
    return {
        "status": PAUSED if paused else ACTIVE,
        "paused_reason": BY_OPERATOR if paused else None,
        "paused_by": None,
    }


# --------------------------------------------------------------------------- #
# Create, edit, convert, delete
# --------------------------------------------------------------------------- #


def create_schedule(
    tasks_root: Path, tasks_rel: str, *, title: str, text: str,
    original: str | None, meta: dict[str, object | None],
    rule: str, timezone: str, no_change: str, now: datetime,
) -> str:
    """Create a schedule from the task form's fields and return its id.
    ``meta`` holds the ordinary task keys; ``disabled`` in it means paused."""
    check_supported(meta)
    changes = {k: v for k, v in meta.items() if k not in _TASK_STATE_KEYS}
    changes |= _timing(rule, timezone, no_change, now)
    changes |= _status(bool(meta.get("disabled")))
    content = rewrite_brief(render_new_brief(title, text, original), changes)
    directory = _dir(tasks_root, tasks_rel)
    directory.mkdir(parents=True, exist_ok=True)
    schedule_id = _free_name(directory, slugify(title.strip()))
    (directory / f"{schedule_id}.md").write_text(content)
    return schedule_id


def update_schedule(
    tasks_root: Path, tasks_rel: str, schedule_id: str, *,
    changes: dict[str, object | None],
    rule: str, timezone: str, no_change: str, now: datetime,
) -> None:
    """Save the form. The position moves only when the timing changed, and the
    status only when the operator changed it."""
    path = _path(tasks_root, tasks_rel, schedule_id)
    current = _load(path)
    check_supported(changes)
    edits = {k: v for k, v in changes.items() if k not in _TASK_STATE_KEYS}
    timing = _timing(rule, timezone, no_change, now)
    if _same_timing(current, rule, timezone):
        timing = {"no_change": timing["no_change"]}
    edits |= timing
    if "disabled" in changes and bool(changes["disabled"]) == current.active:
        edits |= _status(bool(changes["disabled"]))
    path.write_text(rewrite_brief(path.read_text(errors="replace"), edits))


def delete_schedule(tasks_root: Path, tasks_rel: str, schedule_id: str) -> None:
    refuse_reserved(schedule_id)
    _path(tasks_root, tasks_rel, schedule_id).unlink()


def task_to_schedule(
    tasks_root: Path, tasks_rel: str, task: str, *,
    changes: dict[str, object | None],
    rule: str, timezone: str, no_change: str, now: datetime,
) -> str:
    """Turn a queued task into a schedule and return the schedule's id."""
    refuse_reserved(task)
    source = tasks_root / tasks_rel / f"{task}.md"
    meta = read_task(tasks_root, task, tasks_rel)["frontmatter_raw"]
    check_supported({**meta, **changes})
    if meta.get("kind") == RUN_KIND:
        raise ValueError("this task was created by a schedule")
    paused = bool(changes.get("disabled", meta.get("disabled")))
    edits = {k: v for k, v in changes.items() if k not in _TASK_STATE_KEYS}
    edits |= dict.fromkeys(_TASK_STATE_KEYS)
    edits |= _timing(rule, timezone, no_change, now) | _status(paused)
    content = rewrite_brief(source.read_text(errors="replace"), edits)
    directory = _dir(tasks_root, tasks_rel)
    directory.mkdir(parents=True, exist_ok=True)
    schedule_id = _free_name(directory, task)
    (directory / f"{schedule_id}.md").write_text(content)
    delete_task(tasks_root, task, tasks_rel)
    return schedule_id


def schedule_to_task(
    tasks_root: Path, tasks_rel: str, schedule_id: str, *,
    changes: dict[str, object | None],
) -> str:
    """Turn a schedule into one ordinary task and return the task's name. An
    open run becomes that task, so the work is never queued twice."""
    refuse_reserved(schedule_id)
    path = _path(tasks_root, tasks_rel, schedule_id)
    directory = tasks_root / tasks_rel
    run = open_runs(tasks_root, tasks_rel).get(schedule_id)
    dropped = dict.fromkeys((*_SCHEDULE_KEYS, "no_change", "kind"))
    if run is not None:
        edits = {k: v for k, v in changes.items() if k not in _TASK_STATE_KEYS}
        dest = directory / f"{run.task}.md"
        dest.write_text(
            rewrite_brief(dest.read_text(errors="replace"), edits | dropped)
        )
        path.unlink()
        return run.task
    paused = bool(changes.get("disabled", not _load(path).active))
    edits = {k: v for k, v in changes.items() if k not in _TASK_STATE_KEYS}
    edits |= dropped | {"disabled": True if paused else None}
    name = _free_name(directory, schedule_id)
    (directory / f"{name}.md").write_text(
        rewrite_brief(path.read_text(errors="replace"), edits)
    )
    save_order(tasks_root, [*load_order(tasks_root, tasks_rel), name], tasks_rel)
    path.unlink()
    return name


# --------------------------------------------------------------------------- #
# Briefs published in a repo (nightshift.repo_tasks)
# --------------------------------------------------------------------------- #


def published_timing(meta: dict[str, object]) -> dict[str, str]:
    """The timing a published brief asks for, or ``ValueError`` with a message
    for its author. Frontmatter is not YAML, but authors quote as if it were."""

    def text(key: str) -> str:
        value = str(meta.get(key, "")).strip()
        quoted = len(value) > 1 and value[0] == value[-1] and value[0] in "\"'"
        return value[1:-1].strip() if quoted else value

    try:
        rule = parse_rule(text("schedule"))
    except ValueError as exc:
        raise ValueError(
            f"{exc}; use for example: every 6h | daily at 17:00 | "
            "mon,wed,fri at 09:00 | monthly on 3 at 14:00"
        ) from exc
    timezone = text("timezone")
    if not timezone:
        if rule.every is None:
            raise ValueError("timezone is required with a time of day, for example UTC")
        timezone = "UTC"
    return {
        "rule": text("schedule"), "timezone": timezone,
        "no_change": text("no_change") or "success",
    }


def published_error(name: str, meta: dict[str, object]) -> str | None:
    """Why a published brief cannot become a schedule, on one line, or None."""
    try:
        refuse_reserved(name)
        check_supported(meta)
        _timing(**published_timing(meta), now=datetime.now(UTC))
    except ValueError as exc:
        return " ".join(str(exc).split())
    return None


def import_schedule(
    tasks_root: Path, tasks_rel: str, name: str, text: str, *,
    title: str, digest: str, update: bool, now: datetime,
) -> str:
    """Write a published brief as a schedule and return its id. With ``update``
    it replaces the schedule called ``name``, which keeps its status and, unless
    the timing changed, its position. A brief can pause a schedule but never
    re-activate one: the pause may be the operator's, or a failed run's."""
    refuse_reserved(name)
    meta = split_frontmatter(text)[0]
    timing = published_timing(meta)
    paused = is_disabled(meta) or is_quarantined(meta)
    changes: dict[str, object | None] = dict.fromkeys(
        k for k in (*_SCHEDULE_KEYS, *_TASK_STATE_KEYS) if k != PROVENANCE_KEY
    )
    changes |= _timing(**timing, now=now) | _status(paused)
    changes |= {"title": title, SOURCE_DIGEST_KEY: digest}
    directory = _dir(tasks_root, tasks_rel)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.md"
    if update and path.is_file():
        current = _load(path)
        kept = ["last_task"]
        if not paused:
            kept += ["status", "paused_reason", "paused_by"]
        if _same_timing(current, timing["rule"], timing["timezone"]):
            kept += ["anchor", "last_slot"]
        before = split_frontmatter(path.read_text(errors="replace"))[0]
        changes |= {key: before.get(key) for key in kept}
    else:
        path = directory / f"{_free_name(directory, name)}.md"
    path.write_text(set_frontmatter_text(text, changes))
    return path.stem


def imported_digests(tasks_root: Path, tasks_rel: str) -> dict[str, str]:
    """Every schedule in the queue, with the digest of the brief it was
    imported from (``""`` for one made in the UI)."""
    return {
        p.stem: str(
            split_frontmatter(p.read_text(errors="replace"))[0].get(SOURCE_DIGEST_KEY)
            or ""
        )
        for p in _dir(tasks_root, tasks_rel).glob("*.md")
    }


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class OpenRun:
    task: str
    failed: bool
    disabled: bool


def open_runs(tasks_root: Path, tasks_rel: str = "main") -> dict[str, OpenRun]:
    """Each schedule's run that is still in the queue, by schedule id."""
    out: dict[str, OpenRun] = {}
    for path in sorted((tasks_root / tasks_rel).glob("*.md")):
        meta = split_frontmatter(path.read_text(errors="replace"))[0]
        owner = meta.get("schedule")
        if owner and meta.get("kind") == RUN_KIND and not is_completed(meta):
            out[str(owner)] = OpenRun(
                task=path.stem,
                failed=is_failed(meta) or is_quarantined(meta),
                disabled=is_disabled(meta),
            )
    return out


def _slot_name(schedule_id: str, moment: datetime, *, manual: bool = False) -> str:
    when = moment.astimezone(UTC).strftime("%Y%m%dt%H%Mz")
    return f"{schedule_id}-run-{when}" if manual else f"{schedule_id}-{when}"


def _write_run(
    tasks_root: Path, tasks_rel: str, schedule_id: str, name: str
) -> str:
    text = _path(tasks_root, tasks_rel, schedule_id).read_text(errors="replace")
    dropped: dict[str, object | None] = dict.fromkeys(_SCHEDULE_KEYS)
    content = set_frontmatter_text(
        text, dropped | {"kind": RUN_KIND, "schedule": schedule_id}
    )
    directory = tasks_root / tasks_rel
    name = _free_name(directory, name)
    (directory / f"{name}.md").write_text(content)
    order = [t for t in load_order(tasks_root, tasks_rel) if t != name]
    save_order(tasks_root, [name, *order], tasks_rel)
    return name


def fire(
    tasks_root: Path, tasks_rel: str, schedule_id: str, now: datetime
) -> str | None:
    """Create the run for a due slot and record the position. Re-checks
    everything, because the caller decided before this job was scheduled."""
    try:
        path = _path(tasks_root, tasks_rel, schedule_id)
    except FileNotFoundError:
        return None
    current = _load(path)
    slot = current.due_slot(now)
    if not current.active or slot is None:
        return None
    name = _slot_name(schedule_id, slot)
    run = open_runs(tasks_root, tasks_rel).get(schedule_id)
    if run is not None and run.task != name:
        return None
    if run is None:
        name = _write_run(tasks_root, tasks_rel, schedule_id, name)
    # run.task == name: a crash hit between the brief and this record.
    _write_meta(path, {"last_slot": stamp(slot), "last_task": name})
    return name


def run_now(
    tasks_root: Path, tasks_rel: str, schedule_id: str, now: datetime
) -> str:
    """Create a run immediately without moving the schedule's position."""
    path = _path(tasks_root, tasks_rel, schedule_id)
    if schedule_id in open_runs(tasks_root, tasks_rel):
        raise ValueError("this schedule already has a run in the playlist")
    name = _write_run(
        tasks_root, tasks_rel, schedule_id, _slot_name(schedule_id, now, manual=True)
    )
    _write_meta(path, {"last_task": name})
    return name


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #


def pause(tasks_root: Path, tasks_rel: str, schedule_id: str) -> None:
    """The operator's pause. Also replaces a failure pause, so that a later
    success no longer lifts it."""
    _write_meta(_path(tasks_root, tasks_rel, schedule_id), _status(True))


def pause_for_failure(
    tasks_root: Path, tasks_rel: str, schedule_id: str, task: str
) -> bool:
    """Pause after ``task`` failed. False if the run has since gone or the
    schedule is no longer active."""
    try:
        path = _path(tasks_root, tasks_rel, schedule_id)
    except FileNotFoundError:
        return False
    if not _load(path).active or not (tasks_root / tasks_rel / f"{task}.md").exists():
        return False
    _write_meta(
        path, {"status": PAUSED, "paused_reason": BY_FAILURE, "paused_by": task}
    )
    return True


def resume(tasks_root: Path, tasks_rel: str, schedule_id: str) -> None:
    _write_meta(_path(tasks_root, tasks_rel, schedule_id), _status(False))


def resume_after_success(
    tasks_root: Path, tasks_rel: str, schedule_id: str, task: str
) -> bool:
    """Lift a failure pause once the run that caused it has succeeded."""
    try:
        path = _path(tasks_root, tasks_rel, schedule_id)
    except FileNotFoundError:
        return False
    current = _load(path)
    if current.active or current.paused_reason != BY_FAILURE or current.paused_by != task:
        return False
    _write_meta(path, _status(False))
    return True


def reset_position(
    tasks_root: Path, tasks_rel: str, schedule_id: str, now: datetime
) -> None:
    _write_meta(
        _path(tasks_root, tasks_rel, schedule_id),
        {"last_slot": stamp(now), "anchor": stamp(now)},
    )
