"""The Janitor's files: settings, inventory, findings, reports (spec §4–§9)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from nightshift import janitor, schedules
from nightshift.queue_config import save_sort_mode
from nightshift.schedules import JANITOR_ID
from nightshift.task_files import list_queue, read_task


NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
REL = "main"
AREA = {"kind": "area", "name": "src/billing"}
CONCEPT = {"kind": "concept", "name": "price lookup"}
SURVEY = {"rows": [], "survey": True, "max_findings": 3}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    tasks = tmp_path / "nightshift-tasks"
    (tasks / REL).mkdir(parents=True)
    (tasks / REL / "config.json").write_text(json.dumps({"repo": "longitude"}))
    return tasks


def brief(title: str = "Two price lookups", **keys: str) -> str:
    meta = {"title": title, "locations": "a.py:1, b.py:20-30", **keys}
    lines = "\n".join(f"{k}: {v}" for k, v in meta.items())
    return f"---\n{lines}\n---\n\nThe evidence for {title}.\n"


def swept(row: dict[str, str], **more: Any) -> dict[str, Any]:
    return {**row, "reviewed": "all", "note": "Clean.", **more}


def turn_on(root: Path, **changes: Any) -> str | None:
    return janitor.save_settings(root, REL, changes, now=NOW, on=True, repo="longitude")


def set_rows(root: Path, *rows: dict[str, str]) -> None:
    janitor.edit_inventory(root, REL, rows=list(rows), removed=[])


def record(root: Path, *briefs: str, run: str = "r1", task: str = "_janitor-1",
           now: datetime = NOW, **report: Any) -> dict[str, Any]:
    """Record a run that was given the next rows and reviewed all of them."""
    rows = janitor.choose_rows(janitor.inventory(root, REL)["rows"], 1)
    block = {"rows": rows, "survey": False, "max_findings": 10}
    report = {"commit": "abc", "rows": [swept(r) for r in rows],
              "findings": list(briefs), **report}
    return janitor.record(
        root, REL, run_id=run, task=task, block=block, now=now,
        report=janitor.check_report(report, block),
    )


def names(root: Path) -> list[str]:
    return [f["name"] for f in janitor.findings(root, REL)]


def tasks(root: Path) -> list[str]:
    return [t["task"] for t in list_queue(root, REL)]


# ----- settings ------------------------------------------------------------ #


def test_first_switch_on_makes_the_files_and_queues_a_run(root: Path) -> None:
    run = turn_on(root)
    assert run == "_janitor-run-20261225t0900z"
    assert tasks(root) == [run]
    item = schedules.read_schedule(root, REL, JANITOR_ID)
    assert (item.active, item.rule_text, item.title) == (True, "daily at 02:00", "Janitor")
    assert janitor.inventory(root, REL) == {"repo": "longitude", "rows": [], "removed": []}
    assert janitor.read_settings(root, REL) == janitor.Settings(
        areas_per_run=1, max_findings=3, max_thermo=2, max_cleanup=3, max_open=20,
        thermo=True, cleanup=True,
        auto_promote=False, finding_priority=None, instructions="",
    )


def test_settings_can_be_saved_before_it_is_on(root: Path) -> None:
    janitor.save_settings(root, REL, {"areas_per_run": 2}, now=NOW)
    assert not schedules.read_schedule(root, REL, JANITOR_ID).active
    assert tasks(root) == []
    assert turn_on(root) is not None
    assert janitor.read_settings(root, REL).areas_per_run == 2


def test_turning_it_on_again_continues_without_another_first_run(root: Path) -> None:
    run = turn_on(root)
    set_rows(root, AREA)
    (root / REL / f"{run}.md").unlink()
    assert janitor.turn_off(root, REL)
    assert not janitor.turn_off(root, REL)
    assert turn_on(root) is None
    assert [r["name"] for r in janitor.inventory(root, REL)["rows"]] == [AREA["name"]]


def test_a_new_inventory_starts_with_a_survey(root: Path) -> None:
    run = turn_on(root)
    set_rows(root, AREA)
    (root / REL / f"{run}.md").unlink()
    janitor.turn_off(root, REL)
    later = janitor.save_settings(
        root, REL, {}, now=NOW + timedelta(hours=1), on=True, repo="other",
        new_inventory=True,
    )
    assert later is not None
    assert janitor.inventory(root, REL) == {"repo": "other", "rows": [], "removed": []}


@pytest.mark.parametrize("changes", [
    {"areas_per_run": 0}, {"areas_per_run": 6}, {"max_findings": 11},
    {"max_open": 101}, {"max_open": "5"}, {"finding_priority": 9}, {"model": "x"},
])
def test_settings_out_of_range_are_refused(root: Path, changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        janitor.save_settings(root, REL, changes, now=NOW)
    assert not (root / REL / "schedules").exists()


def test_a_run_brief_carries_no_janitor_settings(root: Path) -> None:
    run = turn_on(root, areas_per_run=2, max_findings=4, max_open=9,
                  auto_promote=True, finding_priority=1, instructions="Look at SQL.")
    assert run is not None
    meta = read_task(root, run, REL)["frontmatter_raw"]
    assert meta == {"title": "Janitor", "kind": "scheduled", "schedule": JANITOR_ID}


def test_the_id_is_reserved(root: Path) -> None:
    turn_on(root)
    (root / REL / "_janitor.md").write_text(brief())
    timing = {"rule": "every 1h", "timezone": "UTC", "no_change": "success", "now": NOW}
    for refused in (
        lambda: schedules.delete_schedule(root, REL, JANITOR_ID),
        lambda: schedules.schedule_to_task(root, REL, JANITOR_ID, changes={}),
        lambda: schedules.task_to_schedule(root, REL, JANITOR_ID, changes={}, **timing),
        lambda: schedules.import_schedule(
            root, REL, JANITOR_ID, "---\nschedule: every 1h\n---\nx",
            title="x", digest="", update=True, now=NOW),
    ):
        with pytest.raises(ValueError, match="reserved for the Janitor"):
            refused()
    assert "reserved" in str(
        schedules.published_error(JANITOR_ID, {"schedule": "every 1h"}))


# ----- inventory ----------------------------------------------------------- #


def test_the_oldest_rows_are_chosen_and_never_swept_is_oldest() -> None:
    rows = [
        {**AREA, "name": "new", "last_swept": "2026-12-20T00:00:00Z"},
        {**AREA, "name": "old", "last_swept": "2026-12-01T00:00:00Z"},
        {**AREA, "name": "never-1", "last_swept": ""},
        {**AREA, "name": "never-2"},
    ]
    chosen = janitor.choose_rows(rows, 3)
    assert [r["name"] for r in chosen] == ["never-1", "never-2", "old"]


def test_editing_rows_keeps_history_and_rows_added_meanwhile(root: Path) -> None:
    turn_on(root)
    set_rows(root, AREA, CONCEPT)
    record(root, add=[{"kind": "area", "name": "src/new"}])
    renamed = {"kind": "area", "name": "src/pay", "was": AREA}
    janitor.edit_inventory(root, REL, rows=[renamed], removed=[CONCEPT])
    rows = janitor.inventory(root, REL)["rows"]
    assert [r["name"] for r in rows] == ["src/pay", "src/new"]
    assert rows[0]["note"] == "Clean." and rows[0]["last_swept"]
    with pytest.raises(ValueError, match="already in the inventory"):
        set_rows(root, {"kind": "area", "name": "src/new/"})
    with pytest.raises(ValueError, match="concept or area"):
        set_rows(root, {"kind": "file", "name": "x"})


def test_a_disabled_row_is_kept_and_skipped_until_enabled(root: Path) -> None:
    def disable(row: dict[str, str], value: bool) -> None:
        janitor.edit_inventory(
            root, REL, rows=[{**row, "disabled": value, "was": row}], removed=[])

    def chosen() -> list[str]:
        return [r["name"] for r in janitor.choose_rows(janitor.inventory(root, REL)["rows"], 5)]

    turn_on(root)
    set_rows(root, AREA, CONCEPT)
    record(root, rows=[swept(AREA)])
    before = janitor.inventory(root, REL)["rows"]
    disable(AREA, True)
    assert chosen() == [CONCEPT["name"]]
    # Neither another run nor an edit of the row enables it.
    record(root, run="r2", rows=[swept(CONCEPT)], add=[AREA])
    renamed = {"kind": "area", "name": "src/pay"}
    janitor.edit_inventory(root, REL, rows=[{**renamed, "was": AREA}], removed=[])
    assert chosen() == [CONCEPT["name"]]
    disable(renamed, False)
    row = janitor.inventory(root, REL)["rows"][0]
    assert row == {**before[0], **renamed}


def test_a_row_disabled_during_its_run_stays_disabled(root: Path) -> None:
    turn_on(root)
    set_rows(root, AREA)
    report = janitor.check_report({"rows": [swept(AREA, reviewed="part", split=[
        {"kind": "area", "name": "src/billing/tax", "reviewed": True},
        {"kind": "area", "name": "src/billing/refunds"},
    ])]}, BLOCK)
    set_rows(root, {**AREA, "disabled": True, "was": AREA})
    janitor.record(
        root, REL, run_id="r1", task="_janitor-1", block=BLOCK, report=report, now=NOW)
    rows = janitor.inventory(root, REL)["rows"]
    assert [(r["name"], r["disabled"]) for r in rows] == [
        ("src/billing/tax", True), ("src/billing/refunds", True),
    ]


def test_splitting_another_row_does_not_enable_a_disabled_one(root: Path) -> None:
    turn_on(root)
    whole = {"kind": "area", "name": "src"}
    set_rows(root, whole, {**AREA, "disabled": True, "note": "Later."})
    record(root, rows=[swept(whole, reviewed="part", split=[
        {**AREA, "reviewed": True}, {"kind": "area", "name": "src/pay"},
    ])])
    billing, pay = janitor.inventory(root, REL)["rows"]
    assert billing["disabled"] and billing["note"] == "Later." and not billing["last_swept"]
    assert pay["name"] == "src/pay" and "disabled" not in pay


def test_a_damaged_inventory_is_not_overwritten(root: Path) -> None:
    turn_on(root)
    path = root / REL / "janitor" / "inventory.json"
    path.write_text("{ not json")
    with pytest.raises(ValueError):
        set_rows(root, AREA)
    assert path.read_text() == "{ not json"


# ----- the report ---------------------------------------------------------- #


BLOCK = {"rows": [AREA], "survey": False, "max_findings": 1}


@pytest.mark.parametrize(("report", "message"), [
    (None, "returned no janitor report"),
    ({"rows": []}, "leaves out the row src/billing"),
    ({"rows": [swept(CONCEPT)]}, "not one of the rows"),
    ({"rows": [swept(AREA, note=" ")]}, "has no note"),
    ({"rows": [swept(AREA, reviewed="some")]}, "all or part"),
    ({"rows": [swept(AREA, reviewed="part")]}, "what is left"),
    ({"rows": [swept(AREA)], "findings": [brief(), brief()]}, "the limit is 1"),
    ({"rows": [swept(AREA)], "findings": [brief(title="")]}, "no title"),
    ({"rows": [swept(AREA)], "findings": ["no frontmatter"]}, "no title"),
    ({"rows": [swept(AREA)], "findings": [brief(locations="")]}, "file:line"),
    ({"rows": [swept(AREA)], "findings": [brief(locations="a.py")]}, "file:line"),
    ({"rows": [swept(AREA)], "findings": [brief(locations="http://h/a b")]}, "file:line"),
    ({"rows": [swept(AREA)], "add": "x"}, "must be a list"),
    ({"rows": [swept(AREA, note="n" * 300_000)]}, "larger than"),
])
def test_a_bad_report_is_refused_whole(report: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        janitor.check_report(report, BLOCK)


def test_a_survey_returns_rows_and_no_findings() -> None:
    assert janitor.check_report({"add": [AREA]}, SURVEY).add == [AREA]
    with pytest.raises(ValueError, match="no rows"):
        janitor.check_report({}, SURVEY)
    with pytest.raises(ValueError, match="no findings"):
        janitor.check_report({"add": [AREA], "findings": [brief()]}, SURVEY)


def test_a_retired_row_needs_no_review() -> None:
    assert janitor.check_report({"retire": [AREA]}, BLOCK).retire == [AREA]


def test_locations_may_be_a_yaml_list() -> None:
    text = '---\ntitle: "T"\nlocations:\n  - `a.py:1`\n  - "b.py:2-3"\n---\nBody.'
    (found,) = janitor.check_report(
        {"rows": [swept(AREA)], "findings": [text]}, BLOCK).findings
    assert (found.title, found.locations) == ("T", ["a.py:1", "b.py:2-3"])


def test_a_location_may_be_the_url_of_something_outside_the_repo() -> None:
    url = "http://10.0.0.1:8502/api/export/research/thesis/abc123"
    (found,) = janitor.check_report(
        {"rows": [swept(AREA)], "findings": [brief(locations=f"{url}, a.py:1")]}, BLOCK
    ).findings
    assert found.locations == [url, "a.py:1"]


def test_read_report_takes_findings_in_filename_order(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"no report\.json"):
        janitor.read_report(tmp_path)
    (tmp_path / "findings").mkdir()
    (tmp_path / "findings" / "2-b.md").write_text("second")
    (tmp_path / "findings" / "1-a.md").write_text("first")
    (tmp_path / "report.json").write_text('{"rows": []}')
    assert janitor.read_report(tmp_path) == {"rows": [], "findings": ["first", "second"]}
    (tmp_path / "report.json").write_text("{")
    with pytest.raises(ValueError, match=r"report\.json is not valid"):
        janitor.read_report(tmp_path)


# ----- recording ----------------------------------------------------------- #


def test_recording_stamps_rows_and_files_findings(root: Path) -> None:
    turn_on(root)
    set_rows(root, AREA, CONCEPT)
    assert record(root, brief("Worst"), brief("Second")) == {"findings": 2, "promoted": 0}
    rows = janitor.inventory(root, REL)["rows"]
    assert rows[0] == {
        **AREA, "last_swept": "2026-12-25T09:00:00Z", "last_commit": "abc",
        "note": "Clean.",
    }
    assert rows[1]["last_swept"] == ""
    first, second = janitor.findings(root, REL)
    assert (first["title"], second["title"]) == ("Worst", "Second")
    assert first["locations"] == ["a.py:1", "b.py:20-30"] and first["new"]
    assert "worst" not in tasks(root)
    last = janitor.last_run(root, REL)
    assert last is not None and last["rows"] == [AREA] and last["findings"] == 2


def test_an_agent_cannot_set_other_keys(root: Path) -> None:
    turn_on(root)
    set_rows(root, AREA)
    record(root, brief(priority="0", model="max", automerge="false", evergreen="true"))
    (name,) = janitor.promote(root, REL, names(root))
    meta = read_task(root, name, REL)["frontmatter_raw"]
    assert "priority" not in meta and "evergreen" not in meta
    assert meta["model"] == "auto" and meta["automerge"] is True


def test_earlier_findings_stay_and_only_the_latest_are_new(root: Path) -> None:
    turn_on(root)
    set_rows(root, AREA)
    record(root, brief("First"))
    janitor.read_finding(root, REL, "first")
    record(root, brief("Later"), run="r2", task="_janitor-2")
    record(root, run="r3", task="_janitor-3")
    assert names(root) == ["first", "later"]
    assert not any(f["new"] for f in janitor.findings(root, REL))


def test_a_split_row_leaves_the_rest_never_swept(root: Path) -> None:
    turn_on(root)
    set_rows(root, AREA, CONCEPT)
    record(root, rows=[swept(AREA, reviewed="part", split=[
        {"kind": "area", "name": "src/billing/tax", "reviewed": True},
        {"kind": "area", "name": "src/billing/refunds"},
    ])], retire=[CONCEPT])
    rows = janitor.inventory(root, REL)["rows"]
    assert [(r["name"], bool(r["last_swept"])) for r in rows] == [
        ("src/billing/tax", True), ("src/billing/refunds", False),
    ]


def test_recording_twice_changes_nothing_even_after_promotion(root: Path) -> None:
    turn_on(root)
    set_rows(root, AREA)
    record(root, brief("One"), brief("Two"))
    janitor.promote(root, REL, ["one"])
    janitor.remove(root, REL, ["two"], now=NOW)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert record(root, brief("One"), brief("Two"))["findings"] == 2
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_a_recording_cut_short_leaves_no_duplicates(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manager dies after the findings' files and before the index."""
    turn_on(root)
    set_rows(root, AREA)

    def die(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(janitor, "_save_index", die)
        with pytest.raises(KeyboardInterrupt):
            record(root, brief("One"))
    assert janitor.inventory(root, REL)["rows"][0]["last_swept"] == ""
    record(root, brief("One"), run="r2")
    assert names(root) == ["one"]


# ----- findings ------------------------------------------------------------ #


@pytest.fixture
def found(root: Path) -> Path:
    """Two tasks in Up Next, and three findings."""
    for name in ("alpha", "beta"):
        (root / REL / f"{name}.md").write_text(f"---\ntitle: {name}\n---\n\nx\n")
    turn_on(root)
    (root / REL / "_janitor-run-20261225t0900z.md").unlink()
    set_rows(root, AREA)
    record(root, brief("One"), brief("Two", needs_decision="true"), brief("Three"))
    return root


def test_promoting_several_keeps_their_order(found: Path) -> None:
    assert janitor.promote(found, REL, ["three", "one"]) == ["one", "three"]
    assert tasks(found) == ["alpha", "beta", "one", "three"]
    assert names(found) == ["two"]
    meta = read_task(found, "one", REL)["frontmatter_raw"]
    assert meta["found_by"] == "_janitor-1" and meta["locations"]
    assert "disabled" not in meta


def test_promoting_before_a_task(found: Path) -> None:
    janitor.promote(found, REL, ["one", "three"], before="beta")
    assert tasks(found) == ["alpha", "one", "three", "beta"]
    with pytest.raises(ValueError, match="no longer in Up Next"):
        janitor.promote(found, REL, ["two"], before="gone")
    assert names(found) == ["two"]


def test_promoting_into_a_playlist_sorted_by_priority(found: Path) -> None:
    save_sort_mode(found, "priority", REL)
    janitor.save_settings(found, REL, {"finding_priority": 0}, now=NOW)
    janitor.promote(found, REL, ["one"])
    assert tasks(found)[0] == "one"


def test_a_finding_that_needs_a_decision_arrives_disabled(found: Path) -> None:
    janitor.promote(found, REL, ["two"])
    task = next(t for t in list_queue(found, REL) if t["task"] == "two")
    assert task["disabled"] and task["needs_decision"]


def test_a_name_taken_meanwhile_gets_a_number(found: Path) -> None:
    (found / REL / "one.md").write_text("---\ntitle: Mine\n---\n")
    assert janitor.promote(found, REL, ["one"]) == ["one-2"]


def test_reorder_and_edit(found: Path) -> None:
    janitor.reorder_findings(found, REL, ["three", "gone", "one"])
    assert names(found) == ["three", "one", "two"]
    janitor.edit_finding(found, REL, "one", title="Better", body="New text.")
    brief_now = janitor.read_finding(found, REL, "one")
    assert (brief_now["title"], brief_now["body"]) == ("Better", "New text.")
    assert brief_now["frontmatter_raw"]["found_by"] == "_janitor-1"
    with pytest.raises(FileNotFoundError):
        janitor.read_finding(found, REL, "../../alpha")


def test_removed_findings_are_remembered_until_forgotten(found: Path) -> None:
    assert janitor.remove(found, REL, ["one", "gone"], now=NOW) == ["one"]
    filed = janitor.filed_work(found, "longitude")
    assert {"state": "removed", "title": "One",
            "locations": ["a.py:1", "b.py:20-30"]} in filed
    janitor.forget_removed(found, REL)
    assert janitor.removed_count(found, REL) == 0
    assert names(found) == ["two", "three"]


def test_auto_promote_leaves_nothing_waiting(found: Path) -> None:
    janitor.save_settings(found, REL, {"auto_promote": True}, now=NOW)
    assert names(found) == []
    assert record(found, brief("Four", needs_decision="true"), run="r2") == {
        "findings": 1, "promoted": 1,
    }
    assert names(found) == []
    disabled = {t["task"] for t in list_queue(found, REL) if t["disabled"]}
    assert disabled == {"two", "four"}


def test_accept_and_promote_leaves_only_what_has_no_recommendation(found: Path) -> None:
    ask = brief("Four", needs_decision="true") + "\n**Recommended answer:** keep it.\n"
    record(found, ask, ask.replace("Four", "Five"), run="r2")
    assert janitor.accept_and_promote(found, REL, ["two", "one", "four"]) == ["one", "four"]
    assert names(found) == ["two", "three", "five"]
    task = read_task(found, "four", REL)
    assert not task["disabled"] and not task.get("needs_decision")
    assert task["body"].startswith(janitor.ACCEPTED)


def test_auto_promote_accepts_what_is_recommended(found: Path) -> None:
    ask = brief("Four", needs_decision="true") + "\n**Recommended answer:** keep it.\n"
    record(found, ask, run="r2")
    janitor.save_settings(found, REL, {"auto_promote": True}, now=NOW)
    record(found, ask.replace("Four", "Five"), run="r3")
    assert names(found) == []
    tasks = {t["task"]: t["disabled"] for t in list_queue(found, REL)}
    assert not tasks["four"] and not tasks["five"] and tasks["two"]
    for name in ("four", "five"):
        assert read_task(found, name, REL)["body"].count(janitor.ACCEPTED) == 1


def test_filed_work_covers_every_playlist_on_the_repo(found: Path) -> None:
    for name, repo in (("night", "longitude"), ("site", "website")):
        (found / name).mkdir()
        (found / name / "config.json").write_text(json.dumps({"repo": repo}))
        (found / name / f"{name}-task.md").write_text(f"---\ntitle: {name}\n---\n")
    (found / "site" / "moved.md").write_text("---\ntitle: moved\nrepo: longitude\n---\n")
    filed = {(f["state"], f["title"]) for f in janitor.filed_work(found, "longitude")}
    assert filed == {
        ("queued", "alpha"), ("queued", "beta"), ("queued", "night"),
        ("queued", "moved"), ("found", "One"), ("found", "Two"), ("found", "Three"),
    }


# ----- the limit on open work ----------------------------------------------- #


def test_at_the_limit_no_run_is_created_and_the_position_stays(found: Path) -> None:
    janitor.save_settings(found, REL, {"max_open": 5}, now=NOW, schedule="every 1h",
                          timezone="UTC")
    janitor.promote(found, REL, ["two"])  # disabled, and still counted
    due = NOW + timedelta(hours=2)
    assert janitor.limit_reason(found, REL) == (
        "Waiting: 5 open (2 in FINDINGS, 3 in Up Next)")  # with alpha and beta
    assert janitor.fire(found, REL, JANITOR_ID, due) is None
    with pytest.raises(ValueError, match="Waiting: 5 open"):
        janitor.run_now(found, REL, due)
    janitor.remove(found, REL, ["one"], now=due)
    assert janitor.fire(found, REL, JANITOR_ID, due) == "_janitor-20261225t1100z"


def test_the_limit_counts_every_open_task_but_not_the_janitors_run(root: Path) -> None:
    turn_on(root)  # queues a run
    (root / REL / "done.md").write_text("---\ncompleted: true\n---\nx")
    assert janitor.open_work(root, REL) == {"findings": 0, "queued": 0}
    (root / REL / "mine.md").write_text("---\ntitle: Mine\n---\nx")
    assert janitor.open_work(root, REL) == {"findings": 0, "queued": 1}


# ----- the thermo and cleanup reviews --------------------------------------- #


@pytest.mark.parametrize("review", janitor.REVIEWS)
def test_each_review_has_its_own_limit(review: str) -> None:
    def text(title: str, extra: str = "") -> str:
        return f"---\ntitle: {title}\nlocations: a.py:1\n{extra}---\n\nText.\n"

    block = {**BLOCK, "max_findings": 1, f"max_{review}": 1}
    row = {**AREA, "reviewed": "all", "note": "n"}
    both = [text("Plain"), text("Deep", f"{review}: true\n")]
    report = janitor.check_report({"rows": [row], "findings": both}, block)
    assert [f.review for f in report.findings] == [None, review]
    for findings, reason in (
        ([*both, text("More")], "2 findings, but the limit is 1"),
        ([*both, text("More", f"{review}: true\n")], f"2 {review} findings, but the limit is 1"),
    ):
        with pytest.raises(ValueError, match=reason):
            janitor.check_report({"rows": [row], "findings": findings}, block)
    # Off, or a run dispatched before the review existed.
    with pytest.raises(ValueError, match=f"1 {review} findings, but the limit is 0"):
        janitor.check_report({"rows": [row], "findings": both}, BLOCK)
    marked_twice = text("Two", "thermo: true\ncleanup: true\n")
    with pytest.raises(ValueError, match="must come from one review"):
        janitor.check_report({"rows": [row], "findings": [marked_twice]}, block)
