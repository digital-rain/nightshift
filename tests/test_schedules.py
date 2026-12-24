"""Schedule rules, slot arithmetic and the schedule file."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from nightshift import schedules
from nightshift.queue_config import load_order
from nightshift.task_files import (
    create_task,
    delete_task,
    drop_completed_task,
    import_task,
    list_queue,
    read_task,
    set_task_meta,
)


GUAM = "Pacific/Guam"  # UTC+10, no daylight saving
NEW_YORK = "America/New_York"


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def upcoming(rule: str, zone: str, now: str, count: int = 3) -> list[str]:
    slots = schedules.next_slots(
        schedules.parse_rule(rule), ZoneInfo(zone), utc(now), utc(now), count
    )
    return [s.strftime("%Y-%m-%d %H:%M") for s in slots]


# ---- rules -------------------------------------------------------------------- #


@pytest.mark.parametrize(("rule", "expected"), [
    ("every 1h", ["2026-12-24 01:30", "2026-12-24 02:30", "2026-12-24 03:30"]),
    ("every 7d", ["2026-12-31 00:30", "2027-01-07 00:30", "2027-01-14 00:30"]),
    # 5pm in Guam is 07:00 UTC.
    ("daily at 17:00", ["2026-12-24 07:00", "2026-12-25 07:00", "2026-12-26 07:00"]),
    # Friday, Monday and Wednesday midnight in Guam are 14:00 UTC the day before.
    ("mon,wed,fri at 00:00",
     ["2026-12-24 14:00", "2026-12-27 14:00", "2026-12-29 14:00"]),
    ("monthly on 3 at 14:00",
     ["2027-01-03 04:00", "2027-02-03 04:00", "2027-03-03 04:00"]),
])
def test_next_slots_for_each_requested_rule(rule: str, expected: list[str]) -> None:
    assert upcoming(rule, GUAM, "2026-12-24 00:30") == expected


def test_day_31_falls_on_the_last_day_of_a_short_month() -> None:
    assert upcoming("monthly on 31 at 12:00", "UTC", "2027-01-31 13:00") == [
        "2027-02-28 12:00", "2027-03-31 12:00", "2027-04-30 12:00",
    ]


def test_a_skipped_local_time_fires_just_after_the_gap() -> None:
    # 2027-03-14 02:00-03:00 does not exist in New York; 03:00 EDT is 07:00 UTC.
    assert upcoming("daily at 02:30", NEW_YORK, "2027-03-14 00:00", 2) == [
        "2027-03-14 07:00", "2027-03-15 06:30",
    ]


def test_a_repeated_local_time_fires_once() -> None:
    # 2026-11-01 01:30 happens twice in New York; the first is 05:30 UTC.
    assert upcoming("daily at 01:30", NEW_YORK, "2026-11-01 00:00", 2) == [
        "2026-11-01 05:30", "2026-11-02 06:30",
    ]


def test_latest_slot_skips_everything_older() -> None:
    rule, zone = schedules.parse_rule("daily at 17:00"), ZoneInfo(GUAM)
    latest = schedules.latest_slot(
        rule, zone, utc("2026-12-01 00:00"), utc("2026-12-24 08:00")
    )
    assert latest == utc("2026-12-24 07:00")


def test_a_period_stays_on_the_grid_set_by_its_anchor() -> None:
    rule, zone = schedules.parse_rule("every 6h"), ZoneInfo("UTC")
    anchor = utc("2026-12-24 01:00")
    assert schedules.latest_slot(rule, zone, anchor, utc("2026-12-24 06:59")) is None
    assert schedules.latest_slot(
        rule, zone, anchor, utc("2026-12-24 20:00")
    ) == utc("2026-12-24 19:00")


@pytest.mark.parametrize("rule", [
    "", "hourly", "every 5m", "every 0h", "every 999999999999d", "daily at 25:00",
    "daily at 5pm", "funday at 10:00", "monthly on 32 at 10:00", "* * * * *",
])
def test_a_bad_rule_is_refused(rule: str) -> None:
    with pytest.raises(ValueError):
        schedules.parse_rule(rule)


@pytest.mark.parametrize("name", ["", "Mars/Base", "../etc/passwd"])
def test_a_bad_timezone_is_refused(name: str) -> None:
    with pytest.raises(ValueError):
        schedules.parse_timezone(name)


# ---- the file ------------------------------------------------------------------- #

START = utc("2026-12-24 00:00")
SLOT = utc("2026-12-24 07:00")  # the first 5pm in Guam


def make(root: Path, **meta: object) -> str:
    return schedules.create_schedule(
        root, "main", title="Dependency audit", text="Audit it.", original=None,
        meta=meta, rule="daily at 17:00", timezone=GUAM, no_change="success",
        now=START,
    )


def read(root: Path, schedule_id: str = "dependency-audit") -> schedules.Schedule:
    return schedules.read_schedule(root, "main", schedule_id)


def test_a_new_schedule_is_active_undispatched_and_not_yet_due(tmp_path: Path) -> None:
    assert make(tmp_path, priority=2, automerge=False) == "dependency-audit"
    item = read(tmp_path)
    assert item.active and item.error is None
    assert item.due_slot(START) is None
    assert list_queue(tmp_path) == []
    raw = schedules.schedule_brief(tmp_path, "main", item.id)["frontmatter_raw"]
    assert (raw["priority"], raw["automerge"]) == (2, False)


def test_firing_creates_one_task_at_the_front(tmp_path: Path) -> None:
    make(tmp_path, priority=2)
    create_task(tmp_path, "Backlog", "x")
    name = schedules.fire(tmp_path, "main", "dependency-audit", SLOT)
    assert name == "dependency-audit-20261224t0700z"
    assert load_order(tmp_path) == [name, "backlog"]
    run = read_task(tmp_path, name)
    assert run["body"] == "Audit it."
    raw = run["frontmatter_raw"]
    assert (raw["kind"], raw["schedule"], raw["priority"]) == (
        "scheduled", "dependency-audit", 2
    )
    assert not {"timezone", "status", "anchor", "last_slot"} & set(raw)
    assert schedules.fire(tmp_path, "main", "dependency-audit", SLOT) is None


def test_missed_slots_fast_forward_to_one_run(tmp_path: Path) -> None:
    make(tmp_path)
    late = SLOT + timedelta(days=5, hours=1)
    name = schedules.fire(tmp_path, "main", "dependency-audit", late)
    assert name == "dependency-audit-20261229t0700z"
    delete_task(tmp_path, name)
    assert schedules.fire(tmp_path, "main", "dependency-audit", late) is None


def test_an_open_run_blocks_the_next_and_leaves_the_position(tmp_path: Path) -> None:
    make(tmp_path)
    schedules.fire(tmp_path, "main", "dependency-audit", SLOT)
    assert schedules.fire(
        tmp_path, "main", "dependency-audit", SLOT + timedelta(days=1)
    ) is None
    assert read(tmp_path).last_slot == SLOT


def test_a_run_written_before_a_crash_is_adopted(tmp_path: Path) -> None:
    make(tmp_path)
    path = tmp_path / "main/schedules/dependency-audit.md"
    before = path.read_text()
    name = schedules.fire(tmp_path, "main", "dependency-audit", SLOT)
    path.write_text(before)  # the record was lost
    assert schedules.fire(tmp_path, "main", "dependency-audit", SLOT) == name
    assert [t["task"] for t in list_queue(tmp_path)] == [name]
    assert read(tmp_path).last_slot == SLOT


def test_a_clock_set_back_does_not_repeat_a_run(tmp_path: Path) -> None:
    make(tmp_path)
    name = schedules.fire(tmp_path, "main", "dependency-audit", SLOT)
    delete_task(tmp_path, name)
    assert schedules.fire(
        tmp_path, "main", "dependency-audit", SLOT - timedelta(hours=2)
    ) is None
    assert schedules.fire(tmp_path, "main", "dependency-audit", SLOT) is None


def test_an_unreadable_rule_is_reported_and_never_fires(tmp_path: Path) -> None:
    make(tmp_path)
    path = tmp_path / "main/schedules/dependency-audit.md"
    path.write_text(path.read_text().replace("daily at 17:00", "whenever"))
    item = read(tmp_path)
    assert item.error == "not a schedule: 'whenever'"
    assert item.due_slot(SLOT) is None


# ---- pausing ---------------------------------------------------------------------- #


def fail_a_run(root: Path) -> str:
    name = schedules.fire(root, "main", "dependency-audit", SLOT)
    assert name
    set_task_meta(root, name, {"failed": True})
    assert schedules.pause_for_failure(root, "main", "dependency-audit", name)
    return name


def quiet_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nightshift.task_files.commit_tasks", lambda *a, **k: None)


def test_a_later_success_of_the_failed_run_reactivates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet_commits(monkeypatch)
    make(tmp_path)
    name = fail_a_run(tmp_path)
    assert (read(tmp_path).active, read(tmp_path).paused_by) == (False, name)
    drop_completed_task(tmp_path, name)
    assert read(tmp_path).active
    assert read(tmp_path).paused_by is None


def test_deleting_the_failed_run_leaves_it_paused(tmp_path: Path) -> None:
    make(tmp_path)
    delete_task(tmp_path, fail_a_run(tmp_path))
    assert not read(tmp_path).active


def test_the_operators_pause_is_never_lifted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet_commits(monkeypatch)
    make(tmp_path)
    name = fail_a_run(tmp_path)
    schedules.pause(tmp_path, "main", "dependency-audit")
    drop_completed_task(tmp_path, name)
    assert not read(tmp_path).active


# ---- editing and converting --------------------------------------------------------- #


def save(root: Path, now: datetime, rule: str = "daily at 17:00", **changes: object) -> None:
    schedules.update_schedule(
        root, "main", "dependency-audit", changes=changes, rule=rule,
        timezone=GUAM, no_change="success", now=now,
    )


def test_only_a_timing_change_moves_the_position(tmp_path: Path) -> None:
    make(tmp_path)
    save(tmp_path, SLOT, title="Renamed", body="New text.")
    assert read(tmp_path).title == "Renamed"
    assert read(tmp_path).due_slot(SLOT) == SLOT
    save(tmp_path, SLOT, rule="daily at 16:00")
    assert read(tmp_path).due_slot(SLOT) is None


def test_task_to_schedule_and_back_keeps_the_brief(tmp_path: Path) -> None:
    create_task(tmp_path, "Nightly tidy", "Tidy up.", original="tidy pls")
    set_task_meta(tmp_path, "nightly-tidy", {
        "priority": 1, "model": "claude-code/claude-opus-5", "automerge": False,
        "notes": "ask Sam", "failed": True, "failed_reason": "boom",
    })
    before = read_task(tmp_path, "nightly-tidy")
    schedule_id = schedules.task_to_schedule(
        tmp_path, "main", "nightly-tidy", changes={}, rule="every 1h",
        timezone=GUAM, no_change="success", now=START,
    )
    assert schedule_id == "nightly-tidy"
    assert list_queue(tmp_path) == [] and load_order(tmp_path) == []
    assert read(tmp_path, schedule_id).active

    name = schedules.schedule_to_task(tmp_path, "main", schedule_id, changes={})
    after = read_task(tmp_path, name)
    assert schedules.list_schedules(tmp_path) == []
    for key in ("title", "body", "notes", "original_brief"):
        assert after[key] == before[key]
    raw = dict(before["frontmatter_raw"])
    del raw["failed"], raw["failed_reason"]
    assert after["frontmatter_raw"] == raw


def test_disabled_and_paused_carry_across(tmp_path: Path) -> None:
    make(tmp_path, disabled=True)
    assert not read(tmp_path).active
    name = schedules.schedule_to_task(tmp_path, "main", "dependency-audit", changes={})
    assert read_task(tmp_path, name)["disabled"] is True


def test_unscheduling_with_an_open_run_leaves_that_one_task(tmp_path: Path) -> None:
    make(tmp_path)
    run = schedules.fire(tmp_path, "main", "dependency-audit", SLOT)
    name = schedules.schedule_to_task(
        tmp_path, "main", "dependency-audit", changes={"body": "Edited."}
    )
    assert name == run
    assert [t["task"] for t in list_queue(tmp_path)] == [run]
    task = read_task(tmp_path, run)
    assert task["body"] == "Edited."
    assert not {"schedule", "kind"} & set(task["frontmatter_raw"])


@pytest.mark.parametrize("key", ["workflow", "loop", "split", "evergreen"])
def test_unsupported_features_are_refused(tmp_path: Path, key: str) -> None:
    with pytest.raises(ValueError, match="cannot use"):
        make(tmp_path, **{key: True})


def test_a_run_copied_to_another_queue_is_an_ordinary_task(tmp_path: Path) -> None:
    make(tmp_path)
    run = schedules.fire(tmp_path, "main", "dependency-audit", SLOT)
    assert run
    import_task(tmp_path, "main", run, "other")
    assert schedules.open_runs(tmp_path, "other") == {}
