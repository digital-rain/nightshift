"""A playlist's built-in, scheduled reviewers: the Janitor
(docs/specs/2026-12-25-janitor-spec.md) and the Quant review.

Each :class:`Reviewer` is a schedule with a reserved id, its settings in that
schedule's file, and an inventory of things to review. They share the
``janitor/`` folder and the findings in it that wait for the operator, each
marked with who found it. This module owns those files, the choice of rows, the
check of a run's report and its recording; it knows nothing about HTTP or the
store.

As in :mod:`nightshift.schedules`, a function that writes leaves the write
uncommitted. The caller runs it and the commit in one tasks-repo executor job.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from nightshift import playlists, schedules
from nightshift.prompts import QUANT, REVIEWS
from nightshift.queue_config import (
    SORT_MANUAL,
    order_stems,
    reorder_queue,
)
from nightshift.schedules import JANITOR_ID, QUANT_ID, stamp
from nightshift.spawn_daily import (
    MAX_PRIORITY,
    MIN_PRIORITY,
    is_completed,
    load_queue_config,
    slugify,
    split_frontmatter,
)
from nightshift.task_files import (
    read_task,
    render_new_brief,
    resolve_title,
    review_of,
    rewrite_brief,
    set_frontmatter_text,
)


JANITOR_DIR = "janitor"
KINDS = ("concept", "area")
# A finding, and the task it becomes, name the run that found it.
FOUND_BY = "found_by"
# On the brief of a run asked to survey although the inventory has rows.
SURVEY_KEY = "janitor_survey"
# setting -> (default, lowest, highest)
LIMITS = {
    "areas_per_run": (1, 1, 5),
    "max_findings": (3, 1, 10),
    "max_thermo": (2, 1, 10),
    "max_cleanup": (3, 1, 10),
    "max_open": (20, 1, 100),
}


@dataclass(frozen=True)
class Reviewer:
    """One built-in reviewer. Everything that differs between them is here."""

    id: str  # of its schedule
    title: str
    default_rule: str
    inventory_file: str
    last_run_key: str  # in findings.json
    prompt: str  # its standing instructions, in assets/prompts
    model_setting: str  # in the manager's config
    reviews: tuple[str, ...] = ()  # the further reviews of the same rows
    tag: str | None = None  # the flag on its findings

    @property
    def limits(self) -> dict[str, tuple[int, int, int]]:
        others = {f"max_{review}" for review in REVIEWS if review not in self.reviews}
        return {key: value for key, value in LIMITS.items() if key not in others}


JANITOR = Reviewer(
    id=JANITOR_ID, title="Janitor", default_rule="daily at 02:00",
    inventory_file="inventory.json", last_run_key="last_run",
    prompt="janitor.md", model_setting="janitor_model", reviews=REVIEWS,
)
QUANT_REVIEW = Reviewer(
    id=QUANT_ID, title="Quant review", default_rule="daily at 04:00",
    inventory_file="quant-inventory.json", last_run_key="last_quant_run",
    prompt="quant.md", model_setting="quant_model", tag=QUANT,
)
REVIEWERS = {reviewer.id: reviewer for reviewer in (JANITOR, QUANT_REVIEW)}


def reviewer_of(meta: dict[str, Any]) -> Reviewer:
    """Who found a finding, from its frontmatter or its entry in ``removed``."""
    return next((r for r in REVIEWERS.values() if r.tag and meta.get(r.tag) is True), JANITOR)


def _tagged(reviewer: Reviewer) -> dict[str, bool]:
    """What :func:`reviewer_of` reads back."""
    return {reviewer.tag: True} if reviewer.tag else {}


def reviewer_of_run(meta: dict[str, Any]) -> Reviewer | None:
    """Whose run a task is, or None for any other task."""
    if meta.get("kind") != schedules.RUN_KIND:
        return None
    return REVIEWERS.get(str(meta.get("schedule")))


def reviewer_of_block(block: dict[str, Any]) -> Reviewer:
    """Whose run a :func:`work_block` is for. A run dispatched before there was
    more than one reviewer does not say."""
    return REVIEWERS[block.get("reviewer") or JANITOR_ID]


def run_models(cfg: Any) -> dict[str, str]:
    """The model of each reviewer's runs, by schedule id. Routing and the work
    order both read this, so that they cannot disagree."""
    return {
        r.id: getattr(cfg, r.model_setting) or cfg.default_model
        for r in REVIEWERS.values()
    }


REPORT_MAX_BYTES = 256 * 1024
_RECORDED_KEPT = 50
_LOCATION = re.compile(r"https?://\S+|(?!https?://)\S.*:\d+(-\d+)?")
# The label before the answer a brief recommends, bold or as a heading. The
# prompt asks for "Recommended answer"; older briefs also say just "Answer".
_RECOMMENDED = re.compile(
    r"(?:#+\s+)?[*_]*(?:recommended\s+(?:answer|decision)|recommendation|answer)"
    r"[*_]*(?:\s*:|\s*$)[*_]*\s*(?P<text>.*)",
    re.IGNORECASE,
)
ACCEPTED = (
    "**Decision:** the operator accepted the recommended answer below. Proceed with it."
)


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #


def _dir(tasks_root: Path, tasks_rel: str) -> Path:
    return tasks_root / tasks_rel / JANITOR_DIR


def _findings_rel(tasks_rel: str) -> str:
    return f"{tasks_rel}/{JANITOR_DIR}/findings"


def _settings_path(tasks_root: Path, tasks_rel: str, reviewer: Reviewer) -> Path:
    return tasks_root / tasks_rel / schedules.SCHEDULES_DIR / f"{reviewer.id}.md"


class DamagedFile(ValueError):
    """A janitor file that cannot be read, so that nothing overwrites it."""


class OtherRepo(ValueError):
    """The inventory describes ``held``, but the playlist now uses another repo.
    Only the operator can say whether its rows still apply."""

    PREFIX = "the inventory describes "  # how a run held for this is recognised

    def __init__(self, held: str, repo: str | None) -> None:
        super().__init__(f"{self.PREFIX}{held}, not {repo}")
        self.held = held


class AllDisabled(ValueError):
    """There are rows, but the operator has disabled every one."""

    PREFIX = "every row of the inventory is disabled"

    def __init__(self) -> None:
        super().__init__(self.PREFIX)


def _read_json(path: Path, label: str | None = None) -> dict[str, Any]:
    """An absent file is empty. A damaged one raises: treating it as empty would
    let the next write destroy an inventory or a list of removed findings."""
    if not path.exists():
        return {}
    label = label or path.name
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        raise DamagedFile(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise DamagedFile(f"{label} is not a JSON object")
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Replaced whole, because dispatch reads these outside the executor."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f".{path.name}.part")
    part.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(part, path)


def _free_name(name: str, *directories: Path) -> str:
    candidate, n = name, 2
    while any((d / f"{candidate}.md").exists() for d in directories):
        candidate, n = f"{name}-{n}", n + 1
    return candidate


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Settings:
    areas_per_run: int
    max_findings: int
    max_thermo: int
    max_cleanup: int
    max_open: int
    thermo: bool
    cleanup: bool
    auto_promote: bool
    finding_priority: int | None
    instructions: str


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def read_settings(
    tasks_root: Path, tasks_rel: str = "main", reviewer: Reviewer = JANITOR
) -> Settings:
    """The playlist's settings, with defaults for whatever is not set. A number
    edited by hand to something out of range is brought back into it."""
    path = _settings_path(tasks_root, tasks_rel, reviewer)
    meta, body = split_frontmatter(path.read_text()) if path.is_file() else ({}, "")
    numbers = {}
    for key, (default, low, high) in LIMITS.items():
        value = _whole(meta.get(key))
        numbers[key] = default if value is None else max(low, min(high, value))
    priority = _whole(meta.get("finding_priority"))
    return Settings(
        **numbers,
        **{
            review: review in reviewer.reviews and meta.get(review) is not False
            for review in REVIEWS
        },
        auto_promote=meta.get("auto_promote") is True,
        finding_priority=priority,
        instructions=body.strip(),
    )


def host_timezone() -> str:
    """The manager host's IANA zone, or UTC when it cannot be told."""
    target = Path("/etc/localtime").resolve().as_posix()
    name = target.partition("zoneinfo/")[2]
    try:
        return ZoneInfo(name).key
    except (KeyError, ValueError, OSError):
        return "UTC"


def _checked(changes: dict[str, Any], reviewer: Reviewer) -> dict[str, Any]:
    """Settings as frontmatter changes, or ``ValueError`` for the form."""
    out: dict[str, Any] = {}
    for key, value in changes.items():
        if key in reviewer.limits:
            _, low, high = LIMITS[key]
            if _whole(value) is None or not low <= value <= high:
                label = key.replace("_", " ")
                raise ValueError(f"{label} must be a whole number from {low} to {high}")
            out[key] = value
        elif key == "auto_promote":
            out[key] = True if value else None
        elif key in reviewer.reviews:
            out[key] = None if value else False  # on unless turned off
        elif key == "finding_priority":
            if value is not None and (
                _whole(value) is None or not MIN_PRIORITY <= value <= MAX_PRIORITY
            ):
                raise ValueError(
                    f"priority must be from {MIN_PRIORITY} to {MAX_PRIORITY}"
                )
            out[key] = value
        elif key == "instructions":
            out["body"] = str(value or "")
        else:
            raise ValueError(f"not a setting of the {reviewer.title}: {key}")
    return out


def check_save(
    tasks_root: Path, tasks_rel: str, changes: dict[str, Any], *,
    on: bool | None = None, schedule: str | None = None,
    timezone: str | None = None, repo: str | None = None,
    new_inventory: bool | None = None, reviewer: Reviewer = JANITOR,
) -> tuple[dict[str, Any], schedules.Schedule | None, str, str]:
    """Raise whatever would stop :func:`save_settings`, before it has written
    anything; otherwise return the checked edits, the current schedule, the rule
    and the timezone. Turning on with another repo's rows raises
    :class:`OtherRepo` unless ``new_inventory`` says what to do with them."""
    edits = _checked(changes, reviewer)
    current = (
        schedules.read_schedule(tasks_root, tasks_rel, reviewer.id)
        if _settings_path(tasks_root, tasks_rel, reviewer).is_file() else None
    )
    rule = schedule or (current.rule_text if current else reviewer.default_rule)
    zone = timezone or (current.timezone if current else host_timezone())
    schedules.parse_rule(rule)
    schedules.parse_timezone(zone)
    if on:
        check_repo(
            tasks_root, tasks_rel, repo, settled=new_inventory is not None,
            reviewer=reviewer,
        )
    now_auto = read_settings(tasks_root, tasks_rel, reviewer).auto_promote
    if changes.get("auto_promote", now_auto):
        _index(tasks_root, tasks_rel)
    return edits, current, rule, zone


def save_settings(
    tasks_root: Path, tasks_rel: str, changes: dict[str, Any], *,
    now: datetime, on: bool | None = None,
    schedule: str | None = None, timezone: str | None = None,
    repo: str | None = None, new_inventory: bool | None = None,
    reviewer: Reviewer = JANITOR,
) -> str | None:
    """Save settings and the switch; return the first run's name if this queued
    one. The first save creates the playlist's files for this reviewer."""
    edits, current, rule, zone = check_save(
        tasks_root, tasks_rel, changes, on=on, schedule=schedule,
        timezone=timezone, repo=repo, new_inventory=new_inventory, reviewer=reviewer,
    )
    path = _settings_path(tasks_root, tasks_rel, reviewer)
    if current is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntitle: {reviewer.title}\n---\n")
        on = bool(on)
    if on is not None:
        edits["disabled"] = not on
    schedules.update_schedule(
        tasks_root, tasks_rel, reviewer.id, changes=edits,
        rule=rule, timezone=zone, no_change="success", now=now,
    )
    if on is False:
        # update_schedule sees a failure pause as paused already.
        turn_off(tasks_root, tasks_rel, reviewer)
    folder = _dir(tasks_root, tasks_rel)
    index = folder / "findings.json"
    if not index.exists():
        _write_json(index, {"order": [], "removed": []})
    if on:
        kept = (
            {"rows": [], "removed": []} if new_inventory
            else inventory(tasks_root, tasks_rel, reviewer)
        )
        _write_json(folder / reviewer.inventory_file, {**kept, "repo": repo})
    if read_settings(tasks_root, tasks_rel, reviewer).auto_promote:
        promote_all(tasks_root, tasks_rel, reviewer)
    first = current is None or not current.last_task or new_inventory
    if (
        on and first
        and reviewer.id not in schedules.open_runs(tasks_root, tasks_rel)
        and limit_reason(tasks_root, tasks_rel, reviewer) is None
    ):
        return schedules.run_now(tasks_root, tasks_rel, reviewer.id, now)
    return None


def turn_off(tasks_root: Path, tasks_rel: str, reviewer: Reviewer = JANITOR) -> bool:
    """The operator's off switch. False if there was nothing to turn off."""
    if not _settings_path(tasks_root, tasks_rel, reviewer).is_file():
        return False
    current = schedules.read_schedule(tasks_root, tasks_rel, reviewer.id)
    if current.paused_reason == schedules.BY_OPERATOR:
        return False
    schedules.pause(tasks_root, tasks_rel, reviewer.id)
    return True


def turn_all_off(tasks_root: Path, tasks_rel: str) -> None:
    """For when the playlist's repo changes: every inventory describes the old one."""
    for reviewer in REVIEWERS.values():
        turn_off(tasks_root, tasks_rel, reviewer)


# --------------------------------------------------------------------------- #
# Inventory
# --------------------------------------------------------------------------- #


def _row(raw: object) -> dict[str, str]:
    """A row's identity, or ``ValueError``. Names keep their spelling."""
    if not isinstance(raw, dict):
        raise ValueError("an inventory row must be an object with kind and name")
    kind, name = str(raw.get("kind") or ""), " ".join(str(raw.get("name") or "").split())
    if kind not in KINDS:
        raise ValueError(f"a row's kind must be concept or area, not {kind!r}")
    if not name:
        raise ValueError("a row needs a name")
    return {"kind": kind, "name": name}


def _key(row: dict[str, Any]) -> tuple[str, str]:
    """What makes two rows the same; ``src/a/`` is ``src/a``."""
    name = str(row.get("name"))
    return str(row.get("kind")), name.rstrip("/") or name


def _new_row(row: dict[str, str]) -> dict[str, str]:
    return {**row, "last_swept": "", "last_commit": "", "note": ""}


def inventory(
    tasks_root: Path, tasks_rel: str = "main", reviewer: Reviewer = JANITOR
) -> dict[str, Any]:
    """``{repo, rows, removed}``: ``repo`` is the one the rows describe, and
    ``removed`` the rows the operator took out, which no run adds again. The file
    may be written by hand (spec §12), so its rows are checked."""
    label = f"{tasks_rel}/{JANITOR_DIR}/{reviewer.inventory_file}"
    data = _read_json(_dir(tasks_root, tasks_rel) / reviewer.inventory_file, label)
    rows, removed = data.get("rows") or [], data.get("removed") or []
    if not isinstance(rows, list) or not isinstance(removed, list):
        raise DamagedFile(f"{label}: rows and removed must be lists")
    try:
        removed = [_row(row) for row in removed]
        rows = [{**row, **_row(row)} if isinstance(row, dict) else _row(row) for row in rows]
    except ValueError as exc:
        raise DamagedFile(f"{label}: {exc}") from exc
    return {"repo": data.get("repo"), "rows": rows, "removed": removed}


def check_repo(
    tasks_root: Path, tasks_rel: str, repo: str | None, *, settled: bool = False,
    reviewer: Reviewer = JANITOR,
) -> None:
    """Raise :class:`OtherRepo` if there are rows and they describe another repo.
    An inventory that names no repo matches any."""
    data = inventory(tasks_root, tasks_rel, reviewer)
    if data["rows"] and data["repo"] not in (None, repo) and not settled:
        raise OtherRepo(data["repo"], repo)


def enabled_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows that runs may review. The operator can disable one to keep it,
    with its history, but have it skipped."""
    return [row for row in rows if not row.get("disabled")]


def choose_rows(rows: list[dict[str, Any]], count: int) -> list[dict[str, str]]:
    """The ``count`` enabled rows reviewed longest ago; ``sorted`` keeps list order
    for ties, so of the rows never swept the highest goes first."""
    oldest = sorted(enabled_rows(rows), key=lambda row: str(row.get("last_swept") or ""))
    return [{"kind": r["kind"], "name": r["name"], "note": r.get("note") or ""}
            for r in oldest[:count]]


def runs_per_day(rule: schedules.Rule) -> float:
    """How often a schedule fires, for the estimate of a full pass."""
    if rule.every is not None:
        return 86400 / rule.every.total_seconds()
    return 12 / 365 if rule.month_day else len(rule.days) / 7


def edit_inventory(
    tasks_root: Path, tasks_rel: str, *,
    rows: list[dict[str, Any]], removed: list[dict[str, Any]],
    reviewer: Reviewer = JANITOR,
) -> None:
    """Apply the operator's edits. They are changes rather than the whole list,
    so rows a run added while the page was open are not lost. A row with ``was``
    is that row edited, and keeps its history. A name taken out is remembered,
    unless the operator puts it back."""
    data = inventory(tasks_root, tasks_rel, reviewer)
    gone = {_key(_row(r)) for r in removed}
    taken_out = {_key(r): r for r in [*data["removed"], *map(_row, removed)]}
    current = [r for r in data["rows"] if _key(r) not in gone]
    for raw in rows:
        wanted = _row(raw)
        old = _key(_row(raw["was"])) if raw.get("was") else None
        target = next((r for r in current if _key(r) == old), None) if old else None
        if any(_key(r) == _key(wanted) and r is not target for r in current):
            raise ValueError(f"{wanted['name']} is already in the inventory")
        if target is None:
            target = _new_row(wanted)
            current.append(target)
        elif old != _key(wanted):
            taken_out[_key(target)] = _row(target)
        target |= wanted
        if "note" in raw:
            target["note"] = str(raw["note"] or "").strip()
        if "disabled" in raw:
            target.pop("disabled", None)
            if raw["disabled"]:
                target["disabled"] = True
    present = {_key(r) for r in current}
    _write_json(_dir(tasks_root, tasks_rel) / reviewer.inventory_file, {
        **data, "rows": current,
        "removed": [r for key, r in taken_out.items() if key not in present],
    })


# --------------------------------------------------------------------------- #
# Findings
# --------------------------------------------------------------------------- #


def _index(tasks_root: Path, tasks_rel: str) -> dict[str, Any]:
    label = f"{tasks_rel}/{JANITOR_DIR}/findings.json"
    data = _read_json(_dir(tasks_root, tasks_rel) / "findings.json", label)
    for key, kind in (("order", list), ("removed", list), ("recorded", dict),
                      *((r.last_run_key, dict) for r in REVIEWERS.values())):
        if not isinstance(data.get(key) or kind(), kind):
            raise DamagedFile(f"{label}: {key} has the wrong form")
    for item in data.get("removed") or []:
        if not (
            isinstance(item, dict) and isinstance(item.get("title"), str)
            and isinstance(item.get("locations"), list)
            and all(isinstance(loc, str) for loc in item["locations"])
        ):
            raise DamagedFile(f"{label}: each removed finding needs title and locations")
    return data


def _save_index(tasks_root: Path, tasks_rel: str, index: dict[str, Any]) -> None:
    _write_json(_dir(tasks_root, tasks_rel) / "findings.json", index)


def _finding_path(tasks_root: Path, tasks_rel: str, name: str) -> Path:
    base = (tasks_root / _findings_rel(tasks_rel)).resolve()
    path = (base / f"{name}.md").resolve()
    if path.parent != base or not path.is_file():
        raise FileNotFoundError(name)
    return path


def _locations(meta: dict[str, Any]) -> list[str]:
    return [p.strip() for p in str(meta.get("locations") or "").split(",") if p.strip()]


def recommendation(body: str) -> str | None:
    """The first line of the answer a brief recommends to its own question, as
    plain text, or None. It is part of the opening, before the first section."""
    labelled = False
    for line in body.splitlines():
        line = line.strip()
        if not labelled:
            if match := _RECOMMENDED.match(line):
                labelled, line = True, match["text"]
        if line.startswith("#"):
            return None
        if labelled and (text := re.sub(r"\*\*|__|`", "", line).strip()):
            return text
    return None


def findings(tasks_root: Path, tasks_rel: str = "main") -> list[dict[str, Any]]:
    """The findings that wait for the operator, in order."""
    index = _index(tasks_root, tasks_rel)
    rank = {name: i for i, name in enumerate(index.get("order") or [])}
    latest = {(index.get(r.last_run_key) or {}).get("task") for r in REVIEWERS.values()}
    out = []
    for path in (tasks_root / _findings_rel(tasks_rel)).glob("*.md"):
        meta, body = split_frontmatter(path.read_text(errors="replace"))
        found_by = str(meta.get(FOUND_BY) or "")
        out.append({
            "name": path.stem,
            "title": resolve_title(path.stem, meta),
            "locations": _locations(meta),
            "needs_decision": meta.get("needs_decision") is True,
            "recommendation": recommendation(body),
            "review": review_of(meta),
            "reviewer": reviewer_of(meta).id,
            FOUND_BY: found_by,
            "found_at": str(meta.get("found_at") or ""),
            "new": bool(found_by) and found_by in latest,
        })
    return sorted(out, key=lambda f: (rank.get(f["name"], len(rank)), f["name"]))


def last_run(
    tasks_root: Path, tasks_rel: str = "main", reviewer: Reviewer = JANITOR
) -> dict[str, Any] | None:
    """What the latest recorded run reviewed and how many findings it had."""
    return _index(tasks_root, tasks_rel).get(reviewer.last_run_key)


def waiting_count(
    tasks_root: Path, tasks_rel: str = "main", reviewer: Reviewer = JANITOR
) -> int:
    """How many of the findings that wait are this reviewer's."""
    return sum(f["reviewer"] == reviewer.id for f in findings(tasks_root, tasks_rel))


def removed_count(
    tasks_root: Path, tasks_rel: str = "main", reviewer: Reviewer = JANITOR
) -> int:
    removed = _index(tasks_root, tasks_rel).get("removed") or []
    return sum(reviewer_of(item) is reviewer for item in removed)


def read_finding(tasks_root: Path, tasks_rel: str, name: str) -> dict[str, Any]:
    """One finding in :func:`read_task`'s shape, for the task page, with the
    :func:`recommendation` of its brief."""
    _finding_path(tasks_root, tasks_rel, name)
    task = read_task(tasks_root, name, _findings_rel(tasks_rel), config_rel=tasks_rel)
    return {**task, "recommendation": recommendation(task["body"])}


def edit_finding(
    tasks_root: Path, tasks_rel: str, name: str, *, title: str | None = None,
    body: str | None = None, needs_decision: bool | None = None,
    accept_decision: bool = False,
) -> None:
    """Change what is given. ``needs_decision=False`` says the operator has
    answered the brief's question, so the finding promotes like any other.
    ``accept_decision`` answers it with the brief's own recommendation, and says
    so in the brief for the agent that will work on it."""
    path = _finding_path(tasks_root, tasks_rel, name)
    changes: dict[str, object | None] = {}
    if title is not None:
        changes["title"] = title
    if body is not None:
        changes["body"] = body
    if needs_decision is not None:
        changes["needs_decision"] = True if needs_decision else None
    if accept_decision:
        current = read_finding(tasks_root, tasks_rel, name)
        text = current["body"] if body is None else body.strip()
        if current["frontmatter_raw"].get("needs_decision") is not True:
            raise ValueError("this finding has no open decision")
        if recommendation(text) is None:
            raise ValueError("the brief recommends no answer to accept")
        changes["body"] = f"{ACCEPTED}\n\n{text}"
        changes["needs_decision"] = None
    path.write_text(rewrite_brief(path.read_text(errors="replace"), changes))


def reorder_findings(tasks_root: Path, tasks_rel: str, names: list[str]) -> None:
    """Set the order; names not given keep theirs, after the ones that are."""
    present = [f["name"] for f in findings(tasks_root, tasks_rel)]
    wanted = [n for n in dict.fromkeys(names) if n in present]
    order = [*wanted, *(n for n in present if n not in wanted)]
    _save_index(
        tasks_root, tasks_rel, {**_index(tasks_root, tasks_rel), "order": order}
    )


def _take(tasks_root: Path, tasks_rel: str, names: list[str]) -> list[dict[str, Any]]:
    """The named findings that still exist, in FINDINGS order. One already
    promoted or removed in another tab is skipped, not an error."""
    wanted = set(names)
    return [f for f in findings(tasks_root, tasks_rel) if f["name"] in wanted]


def _forget_order(tasks_root: Path, tasks_rel: str, taken: list[dict[str, Any]]) -> None:
    names = {f["name"] for f in taken}
    index = _index(tasks_root, tasks_rel)
    index["order"] = [n for n in index.get("order") or [] if n not in names]
    _save_index(tasks_root, tasks_rel, index)


def promote(
    tasks_root: Path, tasks_rel: str, names: list[str], *, before: str | None = None
) -> list[str]:
    """Move findings to Up Next, at the end or before the task ``before``, and
    return the new tasks' names. One that needs a decision arrives disabled."""
    queue_dir = tasks_root / tasks_rel
    stems = [p.stem for p in queue_dir.glob("*.md")]
    order = order_stems(tasks_root, stems, tasks_rel, sort=SORT_MANUAL)
    if before is not None and before not in order:
        raise ValueError("the task you dropped it on is no longer in Up Next")
    taken = _take(tasks_root, tasks_rel, names)
    if not taken:
        return []
    # One promotion may mix the findings of several reviewers.
    priorities = {
        r.id: read_settings(tasks_root, tasks_rel, r).finding_priority
        for r in REVIEWERS.values()
    }
    created: list[str] = []
    for finding in taken:
        source = _finding_path(tasks_root, tasks_rel, finding["name"])
        changes: dict[str, object | None] = {
            "disabled": True if finding["needs_decision"] else None,
        }
        if (priority := priorities[finding["reviewer"]]) is not None:
            changes["priority"] = priority
        name = _free_name(finding["name"], queue_dir)
        (queue_dir / f"{name}.md").write_text(
            set_frontmatter_text(source.read_text(errors="replace"), changes)
        )
        source.unlink()
        created.append(name)
    at = len(order) if before is None else order.index(before)
    reorder_queue(tasks_root, [*order[:at], *created, *order[at:]], tasks_rel)
    _forget_order(tasks_root, tasks_rel, taken)
    return created


def _accept_recommended(tasks_root: Path, tasks_rel: str, names: list[str]) -> None:
    """Accept the recommended answer of each named finding that has one open."""
    for finding in _take(tasks_root, tasks_rel, names):
        if finding["needs_decision"] and finding["recommendation"]:
            edit_finding(tasks_root, tasks_rel, finding["name"], accept_decision=True)


def accept_and_promote(tasks_root: Path, tasks_rel: str, names: list[str]) -> list[str]:
    """Accept what the briefs recommend and promote. A finding that still needs
    a decision, because its brief recommends nothing, stays in FINDINGS."""
    _accept_recommended(tasks_root, tasks_rel, names)
    ready = [f["name"] for f in _take(tasks_root, tasks_rel, names) if not f["needs_decision"]]
    return promote(tasks_root, tasks_rel, ready)


def promote_all(
    tasks_root: Path, tasks_rel: str, reviewer: Reviewer = JANITOR
) -> list[str]:
    """Auto-promote: accept what the briefs recommend and leave nothing of this
    reviewer's in FINDINGS. One whose brief recommends nothing arrives disabled."""
    names = [
        f["name"] for f in findings(tasks_root, tasks_rel) if f["reviewer"] == reviewer.id
    ]
    _accept_recommended(tasks_root, tasks_rel, names)
    return promote(tasks_root, tasks_rel, names)


def remove(
    tasks_root: Path, tasks_rel: str, names: list[str], *, now: datetime
) -> list[str]:
    """Delete findings and remember them, so later runs do not report them."""
    taken = _take(tasks_root, tasks_rel, names)
    if not taken:
        return []
    for finding in taken:
        _finding_path(tasks_root, tasks_rel, finding["name"]).unlink()
    _forget_order(tasks_root, tasks_rel, taken)
    index = _index(tasks_root, tasks_rel)
    index["removed"] = [*(index.get("removed") or []), *(
        {"title": f["title"], "locations": f["locations"], "removed_at": stamp(now),
         **_tagged(REVIEWERS[f["reviewer"]])}
        for f in taken
    )]
    _save_index(tasks_root, tasks_rel, index)
    return [f["name"] for f in taken]


def forget_removed(
    tasks_root: Path, tasks_rel: str, reviewer: Reviewer = JANITOR
) -> None:
    index = _index(tasks_root, tasks_rel)
    kept = [r for r in index.get("removed") or [] if reviewer_of(r) is not reviewer]
    _save_index(tasks_root, tasks_rel, {**index, "removed": kept})


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #


def open_work(tasks_root: Path, tasks_rel: str = "main") -> dict[str, int]:
    """Findings waiting, and the unfinished tasks in Up Next, whoever added them
    and disabled ones included, but not the reviewers' own runs."""
    queued = 0
    for path in (tasks_root / tasks_rel).glob("*.md"):
        meta = split_frontmatter(path.read_text(errors="replace"))[0]
        queued += not is_completed(meta) and not is_run(meta)
    waiting = len(list((tasks_root / _findings_rel(tasks_rel)).glob("*.md")))
    return {"findings": waiting, "queued": queued}


def limit_reason(
    tasks_root: Path, tasks_rel: str = "main", reviewer: Reviewer = JANITOR
) -> str | None:
    """Why no run may be created now, or None."""
    count = open_work(tasks_root, tasks_rel)
    total = count["findings"] + count["queued"]
    if total >= read_settings(tasks_root, tasks_rel, reviewer).max_open:
        return (
            f"Waiting: {total} open ({count['findings']} in FINDINGS, "
            f"{count['queued']} in Up Next)"
        )
    try:
        rows = inventory(tasks_root, tasks_rel, reviewer)["rows"]
    except DamagedFile:
        return None  # the run is created, and held with the reason
    if rows and not enabled_rows(rows):
        return f"Waiting: {AllDisabled.PREFIX}"
    return None


def fire(tasks_root: Path, tasks_rel: str, schedule_id: str, now: datetime) -> str | None:
    """:func:`schedules.fire`, held back by :func:`limit_reason`. A run that is
    already in the queue is still recorded, which is all fire() does then."""
    if (
        limit_reason(tasks_root, tasks_rel, REVIEWERS[schedule_id]) is not None
        and schedule_id not in schedules.open_runs(tasks_root, tasks_rel)
    ):
        return None
    return schedules.fire(tasks_root, tasks_rel, schedule_id, now)


def run_now(
    tasks_root: Path, tasks_rel: str, now: datetime, *, repo: str | None = None,
    reviewer: Reviewer = JANITOR,
) -> str:
    if repo is not None:
        check_repo(tasks_root, tasks_rel, repo, reviewer=reviewer)
    if reason := limit_reason(tasks_root, tasks_rel, reviewer):
        raise ValueError(reason)
    return schedules.run_now(tasks_root, tasks_rel, reviewer.id, now)


def discover(
    tasks_root: Path, tasks_rel: str, now: datetime, *, repo: str,
    reviewer: Reviewer = JANITOR,
) -> str:
    """Queue a survey, whether the reviewer is on or off and whether or not there
    are rows, and return the run's name. The limit on open work does not hold it,
    because a survey reports no findings."""
    check_repo(tasks_root, tasks_rel, repo, reviewer=reviewer)
    path = _settings_path(tasks_root, tasks_rel, reviewer)
    if not path.is_file():
        save_settings(tasks_root, tasks_rel, {}, now=now, on=False, reviewer=reviewer)
    never_ran = not schedules.read_schedule(tasks_root, tasks_rel, reviewer.id).last_task
    name = schedules.run_now(tasks_root, tasks_rel, reviewer.id, now)
    brief = tasks_root / tasks_rel / f"{name}.md"
    brief.write_text(set_frontmatter_text(brief.read_text(), {SURVEY_KEY: True}))
    if never_ran:
        # Turning it on for the first time still queues its first run.
        path.write_text(set_frontmatter_text(path.read_text(), {"last_task": None}))
    return name


def is_run(meta: dict[str, Any]) -> bool:
    """Whether a task is a run of any reviewer."""
    return reviewer_of_run(meta) is not None


def filed_work(tasks_root: Path, repo: str) -> list[dict[str, Any]]:
    """Everything already filed for ``repo`` in any playlist, so that a run does
    not report it again: tasks in Up Next, open findings, removed findings."""
    out: list[dict[str, Any]] = []
    for name in (None, *(p["name"] for p in playlists.list_playlists(tasks_root))):
        tasks_rel = playlists.tasks_rel(name)
        default = load_queue_config(tasks_root, tasks_rel).get("repo")
        for path in sorted((tasks_root / tasks_rel).glob("*.md")):
            meta = split_frontmatter(path.read_text(errors="replace"))[0]
            if (meta.get("repo") or default) != repo or is_run(meta) or is_completed(meta):
                continue
            out.append({
                "state": "queued", "title": resolve_title(path.stem, meta),
                "locations": _locations(meta),
            })
        if default != repo:
            continue
        out += (
            {"state": "found", "title": f["title"], "locations": f["locations"]}
            for f in findings(tasks_root, tasks_rel)
        )
        out += (
            {"state": "removed", "title": r["title"], "locations": r["locations"]}
            for r in _index(tasks_root, tasks_rel).get("removed") or []
        )
    return out


def work_block(
    tasks_root: Path, tasks_rel: str, repo: str, prompt_text: str,
    *, survey: bool = False, review_texts: dict[str, str] | None = None,
    reviewer: Reviewer = JANITOR,
) -> dict[str, Any]:
    """The janitor part of a run's work order. ``review_texts`` has the
    instructions of each of :data:`REVIEWS`. ``rows`` and the limits are also
    kept on the attempt, because the report is checked against them, and
    ``repo``, because the playlist's may change before the report arrives."""
    check_repo(tasks_root, tasks_rel, repo, reviewer=reviewer)
    settings = read_settings(tasks_root, tasks_rel, reviewer)
    held = inventory(tasks_root, tasks_rel, reviewer)
    rows = [] if survey else choose_rows(held["rows"], settings.areas_per_run)
    if held["rows"] and not rows and not survey:
        raise AllDisabled  # disabled since the run was queued; not a survey
    reviews: dict[str, Any] = {}
    for review in REVIEWS:
        text = (review_texts or {}).get(review, "")
        wanted = bool(rows) and getattr(settings, review) and bool(text)
        # 0 when this review of the same rows is off.
        reviews[f"max_{review}"] = getattr(settings, f"max_{review}") if wanted else 0
        reviews[f"{review}_text"] = text if wanted else ""
    return {
        "rows": rows,
        "survey": not rows,
        # What a survey need not list: the rows there are, and the ones removed.
        "known": [_row(r) for r in held["rows"]] if not rows else [],
        "removed": held["removed"] if not rows else [],
        "rescan": not rows and bool(held["rows"]),
        "max_findings": settings.max_findings,
        **reviews,
        "reviewer": reviewer.id,
        "repo": repo,
        "prompt_text": prompt_text,
        "instructions": settings.instructions,
        "filed": filed_work(tasks_root, repo),
    }


def persisted_block(block: dict[str, Any]) -> dict[str, Any]:
    """What an attempt remembers of :func:`work_block`."""
    kept = {key: block[key] for key in (
        "rows", "survey", "rescan", "max_findings", "repo", "reviewer",
        *(f"max_{review}" for review in REVIEWS),
    )}
    return {"kind": "janitor", **kept}


def attempt_block(stored: dict[str, Any] | None) -> dict[str, Any] | None:
    """:func:`persisted_block` read back, or None for any other kind of run."""
    return stored if stored and stored.get("kind") == "janitor" else None


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Sweep:
    row: dict[str, str]
    note: str
    # The rows that replace it, each with whether this run reviewed it.
    split: list[tuple[dict[str, str], bool]] = field(default_factory=list)


@dataclass(frozen=True)
class Finding:
    title: str
    locations: list[str]
    needs_decision: bool
    review: str | None  # one of REVIEWS, or None for the first review
    body: str


@dataclass(frozen=True)
class Report:
    commit: str
    sweeps: list[Sweep]
    add: list[dict[str, str]]
    retire: list[dict[str, str]]
    findings: list[Finding]


def read_report(directory: Path) -> dict[str, Any]:
    """The files an agent left in ``directory``, as the report a worker submits:
    ``report.json``, and one Markdown brief per finding in filename order."""
    path = directory / "report.json"
    if not path.is_file():
        raise ValueError("the run wrote no report.json")
    data = _read_json(path)
    briefs = sorted((directory / "findings").glob("*.md"))
    return {**data, "findings": [p.read_text(errors="replace") for p in briefs]}


def _unquoted(text: str) -> str:
    text = text.strip()
    quoted = len(text) > 1 and text[0] == text[-1] and text[0] in "\"'`"
    return text[1:-1].strip() if quoted else text


def _finding(text: object) -> Finding:
    """Read one finding. ``locations`` may be on one line or a YAML-style list,
    which :func:`split_frontmatter` does not read."""
    text = str(text or "")
    meta, body = split_frontmatter(text)
    title = _unquoted(str(meta.get("title") or "")).replace("---", "—")
    if not title:
        raise ValueError("a finding has no title")
    raw: list[str] = []
    inside = False
    for line in text.split("---", 2)[1].splitlines():
        if line.startswith("locations:"):
            inside = True
            raw += line.partition(":")[2].strip().strip("[]").split(",")
        elif inside and line.strip().startswith("- "):
            raw.append(line.strip()[2:])
        elif line.strip():
            inside = False
    locations = [loc for part in raw if (loc := _unquoted(part))]
    if not locations or any(not _LOCATION.fullmatch(loc) for loc in locations):
        raise ValueError(f"the finding {title!r} needs locations, each as file:line or a URL")
    if not body.strip():
        raise ValueError(f"the finding {title!r} has no text")
    if sum(meta.get(review) is True for review in REVIEWS) > 1:
        raise ValueError(f"the finding {title!r} must come from one review")
    return Finding(
        title, locations, needs_decision=meta.get("needs_decision") is True,
        review=next((r for r in REVIEWS if meta.get(r) is True), None),
        body=body.strip(),
    )


def _list(report: dict[str, Any], key: str) -> list[Any]:
    value = report.get(key) or []
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list")
    return value


def check_report(report: object, block: dict[str, Any]) -> Report:
    """The report in checked form, or ``ValueError`` saying what is wrong. The
    whole report is refused, so a row is never recorded as swept while its
    findings are lost."""
    if not isinstance(report, dict):
        raise ValueError("the run returned no janitor report")
    if len(json.dumps(report).encode()) > REPORT_MAX_BYTES:
        raise ValueError(f"the report is larger than {REPORT_MAX_BYTES // 1024} KB")
    retire = [_row(r) for r in _list(report, "retire")]
    add = [_row(r) for r in _list(report, "add")]
    chosen = {_key(r) for r in block["rows"]}
    sweeps: dict[tuple[str, str], Sweep] = {}
    for raw in _list(report, "rows"):
        row = _row(raw)
        if _key(row) not in chosen:
            raise ValueError(f"{row['name']} was not one of the rows to review")
        note = " ".join(str(raw.get("note") or "").split())
        if not note:
            raise ValueError(f"the row {row['name']} has no note")
        if raw.get("reviewed") not in ("all", "part"):
            raise ValueError(f"the row {row['name']} must say reviewed: all or part")
        split = [(_row(p), p.get("reviewed") is True) for p in _list(raw, "split")]
        if raw["reviewed"] == "part" and all(done for _, done in split):
            raise ValueError(
                f"the row {row['name']} was reviewed in part, so split must name "
                "what is left"
            )
        sweeps[_key(row)] = Sweep(row, note, split)
    if missing := chosen - set(sweeps) - {_key(r) for r in retire}:
        raise ValueError(f"the report leaves out the row {sorted(missing)[0][1]}")
    items = _list(report, "findings")
    if block["survey"]:
        # Rows whose subject has gone are retired when their turn comes.
        retire = []
        if not add and not block.get("rescan"):
            raise ValueError("the survey returned no rows")
        if items:
            raise ValueError("a survey reports no findings")
    found = [_finding(text) for text in items]
    for review in (None, *REVIEWS):
        count = sum(f.review == review for f in found)
        # Absent from a run dispatched before the review existed.
        limit = block.get(f"max_{review or 'findings'}") or 0
        what = f"{review} findings" if review else "findings"
        if count > limit:
            raise ValueError(f"{count} {what}, but the limit is {limit}")
    return Report(
        commit=str(report.get("commit") or ""), sweeps=list(sweeps.values()),
        add=add, retire=retire, findings=found,
    )


def _update_rows(
    rows: list[dict[str, Any]], removed: list[dict[str, str]],
    report: Report, now: datetime,
) -> list[dict[str, Any]]:
    """The inventory after a run. Rows already there win over added ones, and a
    row the operator removed, before the run or during it, stays removed."""
    swept = {_key(s.row): s for s in report.sweeps}
    retired = {_key(r) for r in report.retire}
    done = {"last_swept": stamp(now), "last_commit": report.commit}
    out: list[dict[str, Any]] = []
    for row in rows:
        sweep = swept.get(_key(row))
        if _key(row) in retired:
            continue
        if sweep is None:
            out.append(row)
        elif not sweep.split:
            out.append({**row, **done, "note": sweep.note})
        else:
            # A row disabled during the run stays so in its parts.
            kept = {"disabled": True} if row.get("disabled") else {}
            out += (
                {**part, **done, "note": sweep.note, **kept} if reviewed
                else {**_new_row(part), **kept}
                for part, reviewed in sweep.split
            )
    gone = {_key(r) for r in removed}
    out += (_new_row(r) for r in report.add if _key(r) not in gone)
    # A split may name a row the operator has disabled; that row wins.
    held = {_key(r): r for r in rows
            if r.get("disabled") and _key(r) not in swept and _key(r) not in retired}
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for row in out:
        unique.setdefault(_key(row), held.get(_key(row), row))
    return list(unique.values())


def record(
    tasks_root: Path, tasks_rel: str, *, run_id: str, task: str,
    block: dict[str, Any], report: Report, now: datetime,
) -> dict[str, Any]:
    """Write a run's findings and inventory, promote if the playlist says so, and
    return ``{findings, promoted}`` as counts.

    ``run_id`` is remembered in the same write, so doing this again for the same
    run, even after the operator has promoted or removed its findings, changes
    nothing.

    The order of the writes covers a crash between them. Findings not yet in the
    index are leftovers, cleared by the next attempt; rows are marked reviewed
    last, so at worst a row is reviewed again."""
    reviewer = reviewer_of_block(block)
    if not _settings_path(tasks_root, tasks_rel, reviewer).is_file():
        raise ValueError(f"the playlist no longer has a {reviewer.title}")
    index = _index(tasks_root, tasks_rel)
    recorded = index.get("recorded") or {}
    auto = read_settings(tasks_root, tasks_rel, reviewer).auto_promote
    if run_id in recorded:
        if auto:
            promote_all(tasks_root, tasks_rel, reviewer)
        return recorded[run_id]
    data = inventory(tasks_root, tasks_rel, reviewer)
    if reviewed := block.get("repo"):
        # Refused like any other bad report: the retry reviews the right repo.
        current = load_queue_config(tasks_root, tasks_rel).get("repo")
        if reviewed != current:
            raise ValueError(f"the run reviewed {reviewed}, but the playlist now uses {current}")
        check_repo(tasks_root, tasks_rel, reviewed, reviewer=reviewer)
        data["repo"] = reviewed
    # Before the first write, so an inventory that cannot be updated saves nothing.
    rows = _update_rows(data["rows"], data["removed"], report, now)
    folder = _dir(tasks_root, tasks_rel) / "findings"
    folder.mkdir(parents=True, exist_ok=True)
    for waiting in findings(tasks_root, tasks_rel):
        if waiting[FOUND_BY] == task and waiting["name"] not in (index.get("order") or []):
            (folder / f"{waiting['name']}.md").unlink()
    names: list[str] = []
    for finding in report.findings:
        slug = slugify(finding.title)
        # /api/findings/order is the endpoint that reorders.
        slug = "order-finding" if slug == "order" else slug
        name = _free_name(slug, folder, tasks_root / tasks_rel)
        text = rewrite_brief(render_new_brief(finding.title, finding.body), {
            "locations": ", ".join(finding.locations),
            "needs_decision": True if finding.needs_decision else None,
            **({finding.review: True} if finding.review else {}),
            **_tagged(reviewer),
            FOUND_BY: task,
            "found_at": stamp(now),
        })
        (folder / f"{name}.md").write_text(text)
        names.append(name)
    result = {"findings": len(names), "promoted": len(names) if auto else 0}
    index["order"] = [*(index.get("order") or []), *names]
    index[reviewer.last_run_key] = {
        "task": task, "at": stamp(now), "survey": block["survey"],
        "rows": [_row(r) for r in block["rows"]],
        "added": len({_key(r) for r in rows} - {_key(r) for r in data["rows"]}),
        **result,
        # None when a review was off, so that 0 means it found nothing.
        **{
            review: (
                sum(f.review == review for f in report.findings)
                if block.get(f"max_{review}") else None
            )
            for review in reviewer.reviews
        },
    }
    index["recorded"] = dict(
        [*recorded.items(), (run_id, result)][-_RECORDED_KEPT:]
    )
    _save_index(tasks_root, tasks_rel, index)
    _write_json(
        _dir(tasks_root, tasks_rel) / reviewer.inventory_file,
        {**data, "rows": rows},
    )
    if auto:
        promote_all(tasks_root, tasks_rel, reviewer)
    return result
