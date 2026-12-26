"""The Janitor through the API: the switch and its questions, the settings, the
inventory and the findings."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from _janitor import AREA, IDEA, brief, swept
from _schedules import Clock, client_for, finish, queue, tasks_log, tick
from _workspace import build_workspace, git
from nightshift import janitor


FULL = [{**AREA, "note": ""}, {**IDEA, "note": ""}]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return build_workspace(
        tmp_path, tasks={"one": "x", "two": "x"}, repos=("longitude", "other"),
        queues={"side": {"config": {"repo": "longitude", "order": []}, "tasks": {}}},
    )


def put(client: TestClient, status: int = 200, queue: str = "", **body: Any) -> dict[str, Any]:
    r = client.put(f"/api/janitor?queue={queue}", json=body)
    assert r.status_code == status, r.text
    return r.json()


def get(client: TestClient, path: str = "/api/janitor", queue: str = "") -> dict[str, Any]:
    r = client.get(f"{path}?queue={queue}")
    assert r.status_code == 200, r.text
    return r.json()


def commits(workspace: Path) -> int:
    return int(git(workspace / "nightshift-tasks", "rev-list", "--count", "HEAD"))


def find(workspace: Path, *briefs: str) -> None:
    root = workspace / "nightshift-tasks"
    block = {"rows": [AREA], "survey": False, "max_findings": 10}
    report = janitor.check_report({"rows": [swept(AREA)], "findings": list(briefs)}, block)
    janitor.record(
        root, "main", run_id=briefs[0], task="_janitor-1", block=block,
        report=report, now=datetime.now(UTC),
    )


def names(client: TestClient) -> list[str]:
    return [f["name"] for f in get(client, "/api/findings")["findings"]]


def test_the_first_switch_on_is_one_commit_and_a_survey(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        off = get(client)
        assert not off["on"] and off["timing"]["schedule"] == "daily at 02:00"
        assert get(client, "/api/findings")["findings"] == []
        before = commits(workspace)
        on = put(client, on=True)
        assert on["on"] and on["timing"]["open_run"]["task"].startswith("_janitor-")
        assert commits(workspace) == before + 1 and tasks_log(workspace) == ""
        assert len(queue(client)) == 3
        # Off keeps the queued run, the settings and the files.
        assert not put(client, on=False)["on"]
        assert len(queue(client)) == 3


def test_it_needs_an_available_repo(tmp_path: Path) -> None:
    workspace = build_workspace(tmp_path, tasks={}, main_repo=None, queues={
        "away": {"config": {"repo": "absent", "order": []}, "tasks": {}},
    })
    with client_for(workspace, Clock()) as client:
        assert "no repository" in get(client)["unavailable"]
        assert "no repository" in put(client, 400, on=True)["error"]
        assert "not available" in put(client, 400, queue="away", on=True)["error"]
        assert client.get("/api/janitor?queue=nowhere").status_code == 404
        assert client.put("/api/janitor?queue=nowhere", json={}).status_code == 404
    assert not (workspace / "nightshift-tasks" / "nowhere").exists()


def test_settings_are_saved_and_checked(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        saved = put(
            client, schedule="every 6h", areas_per_run=2, finding_priority=1,
            instructions="Mind the invoices.",
        )
        assert not saved["on"] and saved["timing"]["schedule"] == "every 6h"
        assert saved["settings"]["areas_per_run"] == 2
        assert put(client, finding_priority=None)["settings"]["finding_priority"] is None
        assert "from 1 to 5" in put(client, 400, areas_per_run=6)["error"]
        assert "error" in put(client, 400, schedule="sometimes")
        assert get(client)["settings"]["areas_per_run"] == 2


def test_the_pace_of_a_full_pass(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, schedule="every 12h", areas_per_run=2)
        rows = [{"kind": "area", "name": f"src/{i}"} for i in range(5)]
        r = client.put("/api/janitor/inventory?queue=", json={"rows": rows})
        assert r.json()["pace"] == {"runs_per_day": 2.0, "days": 1.5}


def test_a_new_repo_turns_it_off_and_asks_about_the_inventory(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        client.put("/api/janitor/inventory?queue=", json={"rows": FULL})
        before = commits(workspace)
        client.put("/api/queue/repo?queue=", json={"repo": "longitude"})
        assert get(client)["on"]
        client.put("/api/queue/repo?queue=", json={"repo": "other"})
        assert not get(client)["on"] and commits(workspace) == before + 1
        assert put(client, 409, on=True)["inventory_repo"] == "longitude"
        kept = put(client, on=True, new_inventory=False)["inventory"]
        assert kept["repo"] == "other" and len(kept["rows"]) == 2
        # The other way to change a playlist's repo.
        put(client, queue="side", on=True)
        client.put("/api/playlists/side", json={"repository": "other"})
        assert not get(client, queue="side")["on"]


def test_a_failed_run_pauses_it_and_resume_asks(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        run = get(client)["timing"]["open_run"]["task"]
        path = workspace / "nightshift-tasks" / "main" / f"{run}.md"
        path.write_text(path.read_text().replace("---\n", "---\nfailed: true\n", 1))
        tick(client)
        state = get(client)
        assert state["on"] and not state["timing"]["active"]
        assert state["timing"]["paused_by"] == run and state["timing"]["open_run"]["failed"]
        r = client.post("/api/janitor/resume?queue=")
        assert r.status_code == 409 and r.json()["failed_run"] == run
        # So does turning it off and on again.
        put(client, on=False)
        assert put(client, 409, on=True)["failed_run"] == run
        assert put(client, on=True, delete_failed_run=True)["timing"]["active"]
        assert not path.exists()


def test_run_now_is_refused_at_the_limit(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        assert client.post("/api/janitor/run?queue=").status_code == 404
        put(client, max_open=1)
        find(workspace, brief())
        r = client.post("/api/janitor/run?queue=")
        assert r.status_code == 409
        assert r.json()["error"] == "Waiting: 3 open (1 in FINDINGS, 2 in Up Next)"
        assert get(client)["timing"]["held"] == r.json()["error"]
        put(client, max_open=5)
        assert client.post("/api/janitor/run?queue=").status_code == 200


def test_the_schedule_endpoints_do_not_change_it(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        base = "/api/schedules/_janitor"
        (row,) = client.get("/api/schedules?queue=").json()
        assert row["id"] == "_janitor"
        calls = [client.delete(f"{base}?queue="), client.patch(
            f"{base}?queue=", json={"schedule": None}
        ), client.patch(
            f"{base}?queue=", json={"schedule": "every 1h", "timezone": "UTC"}
        )]
        for action in ("pause", "resume", "run", "reset-position"):
            calls.append(client.post(f"{base}/{action}?queue="))
        assert [r.status_code for r in calls] == [400] * 7
        assert get(client)["timing"]["schedule"] == "daily at 02:00"


def test_findings_are_ordered_edited_promoted_and_removed(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client)
        find(workspace, brief("A"), brief("B"), brief("C"), brief("D"))
        client.put("/api/findings/order?queue=", json={"names": ["d", "c", "b", "a"]})
        assert names(client) == ["d", "c", "b", "a"]
        # Opening and editing one leaves it where it is.
        assert get(client, "/api/findings/b")["title"] == "B"
        edit = {"title": "B2", "body": "New text."}
        assert client.put("/api/findings/b?queue=", json=edit).status_code == 200
        opened = get(client, "/api/findings/b")
        assert opened["title"] == "B2" and opened["body"].strip() == "New text."
        assert names(client) == ["d", "c", "b", "a"]
        before = commits(workspace)
        r = client.post(
            "/api/findings/promote?queue=", json={"names": ["a", "c"], "before": "two"}
        )
        assert r.json() == {"tasks": ["c", "a"]}
        assert queue(client) == ["one", "c", "a", "two"]
        r = client.post("/api/findings/remove?queue=", json={"names": ["b", "gone"]})
        assert r.json() == {"removed": ["b"]}
        assert names(client) == ["d"] and get(client)["removed"] == 1
        assert commits(workspace) == before + 2
        assert client.delete("/api/janitor/removed?queue=").json()["removed"] == 0
        # The task it was dropped on has gone: nothing moves.
        r = client.post(
            "/api/findings/promote?queue=", json={"names": ["d"], "before": "gone"}
        )
        assert r.status_code == 409 and names(client) == ["d"]
        assert client.get("/api/findings/..%2Fone?queue=").status_code == 404
        assert client.get("/api/findings/nope?queue=").status_code == 404


def test_turning_auto_promote_on_promotes_what_waits(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client)
        find(workspace, brief("A"), brief("B", "needs_decision: true\n"))
        before = commits(workspace)
        put(client, auto_promote=True)
        assert names(client) == [] and commits(workspace) == before + 1
        disabled = {t["task"]: t["disabled"] for t in client.get("/api/queue?queue=").json()}
        assert disabled == {"one": False, "two": False, "a": False, "b": True}


def test_a_decided_finding_promotes_ready_to_run(workspace: Path) -> None:
    ask = "needs_decision: true\n"
    with client_for(workspace, Clock()) as client:
        put(client)
        find(workspace, brief("A", ask), brief("B", ask))

        def tagged() -> dict[str, bool]:
            rows = get(client, "/api/findings")["findings"]
            return {f["name"]: f["needs_decision"] for f in rows}

        # Editing the text alone answers nothing.
        edit = {"title": "A", "body": "Keep both."}
        assert client.put("/api/findings/a?queue=", json=edit).status_code == 200
        assert tagged() == {"a": True, "b": True}
        client.put("/api/findings/a?queue=", json={"needs_decision": False})
        assert tagged() == {"a": False, "b": True}
        assert get(client, "/api/findings/a")["body"].strip() == "Keep both."

        client.post("/api/findings/promote?queue=", json={"names": ["a", "b"]})

        def task(name: str) -> tuple[bool, bool]:
            rows = client.get("/api/queue?queue=").json()
            row = next(t for t in rows if t["task"] == name)
            return row["disabled"], row["needs_decision"]

        assert task("a") == (False, False)
        assert task("b") == (True, True)
        client.patch("/api/tasks/b?queue=", json={"notes": "n"})
        assert task("b") == (True, True)
        client.patch("/api/tasks/b?queue=", json={"disabled": False})
        assert task("b") == (False, False), "enabling it is the confirmation"


@pytest.mark.parametrize(("body", "line"), [
    ("**Question:** a or b?\n**Recommended answer:** yes to both.\nMore.", "yes to both."),
    ("**Decision needed:** which?\n**Answer:** spread `it` evenly.", "spread it evenly."),
    ("**Question for the operator:** over?\n**Answer: yes, delete it.**\nMore.", "yes, delete it."),
    ("Which?\n\nRecommendation: keep a.", "keep a."),
    ("Which?\n\n**Recommended decision**\n\nKeep a.\nMore.", "Keep a."),
    ("Which?\n\n## Recommended answer\n\nKeep a.", "Keep a."),
    ("Can it go?\n\nyes, delete the page.", None),
    ("Answers differ: a and b.\nAnswer both.", None),
    ("Which?\n**Recommended answer:**\n\n## Evidence\n\nText.", None),
    ("Which?\n\n## Evidence\n\n**Answer:** the API's reply.", None),
])
def test_the_recommended_answer_is_read_from_the_opening(body: str, line: str | None) -> None:
    assert janitor.recommendation(body) == line


def test_accepting_takes_the_recommended_answer(workspace: Path) -> None:
    ask = "needs_decision: true\n"
    answer = "**Question:** a or b?\n**Recommended answer:** keep a."
    with client_for(workspace, Clock()) as client:
        put(client)
        find(workspace, *(brief(t, ask).replace("They differ.", answer) for t in "AB"),
             brief("C", ask), brief("D"))

        def rows() -> dict[str, tuple[bool, str | None]]:
            found = get(client, "/api/findings")["findings"]
            return {f["name"]: (f["needs_decision"], f["recommendation"]) for f in found}

        def accept(name: str, **edits: str) -> int:
            return client.put(
                f"/api/findings/{name}?queue=", json={**edits, "accept_decision": True}
            ).status_code

        assert rows() == {
            "a": (True, "keep a."), "b": (True, "keep a."), "c": (True, None), "d": (False, None),
        }
        assert get(client, "/api/findings/a")["recommendation"] == "keep a."
        before = commits(workspace)
        assert accept("a") == 200 and commits(workspace) == before + 1
        assert get(client, "/api/findings/a")["body"] == f"{janitor.ACCEPTED}\n\n{answer}"
        assert not rows()["a"][0]

        # Nothing open, nothing recommended, or the recommendation edited away.
        assert [accept("a"), accept("c"), accept("d"), accept("b", body="Hm?")] == [409] * 4
        assert commits(workspace) == before + 1 and rows()["b"] == (True, "keep a.")

        # Unsaved text from the page is kept.
        assert accept("b", title="New", body="**Answer:** keep b.") == 200
        page = get(client, "/api/findings/b")
        assert page["title"] == "New" and page["body"].endswith("\n\n**Answer:** keep b.")

        client.post("/api/findings/promote?queue=", json={"names": ["a"]})
        (task,) = (t for t in client.get("/api/queue?queue=").json() if t["task"] == "a")
        assert (task["disabled"], task["needs_decision"]) == (False, False)


def test_accept_and_promote_is_one_commit(workspace: Path) -> None:
    ask = "needs_decision: true\n"
    with client_for(workspace, Clock()) as client:
        put(client)
        find(workspace, brief("A", ask).replace("They differ.", "**Recommended answer:** a."),
             brief("B", ask), brief("C"))
        before = commits(workspace)
        done = client.post(
            "/api/findings/accept-and-promote?queue=", json={"names": ["a", "b", "c", "gone"]}
        )
        assert done.json() == {"tasks": ["a", "c"]} and commits(workspace) == before + 1
        assert names(client) == ["b"]
        disabled = {t["task"]: t["disabled"] for t in client.get("/api/queue?queue=").json()}
        assert (disabled["a"], disabled["c"]) == (False, False)


def test_a_promoted_finding_runs_as_an_ordinary_task(tmp_path: Path) -> None:
    workspace = build_workspace(tmp_path, tasks={})
    with client_for(workspace, Clock()) as client:
        put(client)
        find(workspace, brief("A"))
        client.post("/api/findings/promote?queue=", json={"names": ["a"]})
        assert finish(client) == "a"


def test_a_damaged_file_is_reported(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        folder = workspace / "nightshift-tasks" / "main" / "janitor"
        (folder / "findings.json").write_text("{oops")
        r = client.get("/api/findings?queue=")
        assert r.status_code == 409 and "findings.json" in r.json()["error"]
        (folder / "inventory.json").write_text(json.dumps([]))
        assert client.get("/api/janitor?queue=").status_code == 409


def test_renaming_the_playlist_keeps_it(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, queue="side", on=True, areas_per_run=3)
        client.put("/api/playlists/side", json={"name": "renamed"})
        kept = get(client, queue="renamed")
        assert kept["on"] and kept["settings"]["areas_per_run"] == 3


def fail_the_run(workspace: Path, client: TestClient) -> Path:
    """Mark the open run failed, so that the Janitor pauses."""
    run = get(client)["timing"]["open_run"]["task"]
    path = workspace / "nightshift-tasks" / "main" / f"{run}.md"
    path.write_text(path.read_text().replace("---\n", "---\nfailed: true\n", 1))
    git(workspace / "nightshift-tasks", "commit", "-am", "failed")
    tick(client)
    return path


def test_it_can_be_turned_off_after_a_failure(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        path = fail_the_run(workspace, client)
        assert not put(client, on=False)["on"]
        # A retry that succeeds does not turn it on again, and neither does Resume.
        path.unlink()
        tick(client)
        assert client.post("/api/janitor/resume?queue=").status_code == 409
        assert not get(client)["on"]


def test_a_refused_switch_on_keeps_the_failed_run(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        path = fail_the_run(workspace, client)
        put(client, 400, on=True, delete_failed_run=True, schedule="sometimes")
        assert path.exists() and tasks_log(workspace) == ""


def test_a_rescan_that_changes_the_repo_turns_it_off(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        client.post("/api/playlists/rescan")
        put(client, queue="longitude", on=True)
        client.post("/api/playlists/rescan")
        assert get(client, queue="longitude")["on"]
        client.put("/api/playlists/longitude", json={"repository": "other"})
        put(client, queue="longitude", on=True)
        before = commits(workspace)
        client.post("/api/playlists/rescan")
        state = get(client, queue="longitude")
        assert state["repo"] == "longitude" and not state["on"]
        assert commits(workspace) == before + 1 and tasks_log(workspace) == ""


def test_run_now_does_not_review_another_repos_rows(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        client.delete(f"/api/tasks/{get(client)['timing']['open_run']['task']}?queue=")
        client.put("/api/janitor/inventory?queue=", json={"rows": FULL})
        client.put("/api/queue/repo?queue=", json={"repo": "other"})
        r = client.post("/api/janitor/run?queue=")
        assert r.status_code == 409 and "describes longitude" in r.json()["error"]


def test_a_damaged_file_leaves_the_settings_alone(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        index = workspace / "nightshift-tasks" / "main" / "janitor" / "findings.json"
        index.write_text("{oops")
        git(workspace / "nightshift-tasks", "commit", "-am", "damage")
        put(client, 409, auto_promote=True)
        assert tasks_log(workspace) == ""


def test_a_finding_called_order_can_be_edited(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client)
        find(workspace, brief("Order"))
        (name,) = names(client)
        r = client.put(f"/api/findings/{name}?queue=", json={"title": "O", "body": "b"})
        assert r.status_code == 200, r.text


def discover(client: TestClient, status: int = 200, **body: Any) -> dict[str, Any]:
    r = client.post("/api/janitor/discover?queue=", json=body)
    assert r.status_code == status, r.text
    return r.json()


def test_discover_works_while_off_and_leaves_it_off(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        before = commits(workspace)
        state = discover(client)
        assert not state["on"] and state["timing"]["open_run"]
        assert commits(workspace) == before + 1 and tasks_log(workspace) == ""
        assert "already has a run" in discover(client, 409)["error"]
        # Turning it on for the first time afterwards still queues its first run.
        client.delete(f"/api/tasks/{state['timing']['open_run']['task']}?queue=")
        assert put(client, on=True)["timing"]["open_run"]


def test_discover_needs_the_right_repo(tmp_path: Path) -> None:
    workspace = build_workspace(tmp_path, tasks={}, main_repo=None)
    with client_for(workspace, Clock()) as client:
        assert "no repository" in discover(client, 409)["error"]
        assert client.post("/api/janitor/discover?queue=nowhere").status_code == 404


def test_discover_again_after_a_failure(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        put(client, on=True)
        path = fail_the_run(workspace, client)
        assert discover(client, 409)["failed_run"] == path.stem
        state = discover(client, delete_failed_run=True)
        assert state["timing"]["active"] and not state["timing"]["open_run"]["failed"]


def test_removed_rows_are_remembered_until_put_back(workspace: Path) -> None:
    def edit(**body: Any) -> dict[str, Any]:
        r = client.put("/api/janitor/inventory?queue=", json=body)
        return r.json()["inventory"]

    with client_for(workspace, Clock()) as client:
        edit(rows=FULL)
        assert edit(removed=[AREA])["removed"] == [AREA]
        # A renamed row's old name is not added again either.
        held = edit(rows=[{"kind": "concept", "name": "pricing", "was": IDEA}])
        assert held["removed"] == [AREA, IDEA]
        assert edit(rows=[AREA])["removed"] == [IDEA]
        # Turning on keeps the memory; a new inventory does not.
        assert put(client, on=True)["inventory"]["removed"] == [IDEA]
        assert put(client, on=True, new_inventory=True)["inventory"]["removed"] == []
