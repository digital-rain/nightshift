"""Janitor runs from the schedule to the findings, through a real manager and
worker with a stub agent."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from _janitor import AREA, IDEA, Agent, brief, turn_on, worker
from _schedules import Clock, client_for, finish, queue, tasks_log, tick
from _workspace import build_workspace, git
from nightshift import backends, janitor, schedules
from nightshift.manager.scheduler import TaskCandidate, unroutable
from nightshift.manager.store_sqlite import SqliteStore


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return build_workspace(tmp_path, tasks={})


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Agent:
    fake = Agent()
    monkeypatch.setattr(backends, "require_backend", lambda _provider: fake)
    return fake


def tasks_root(workspace: Path) -> Path:
    return workspace / "nightshift-tasks"


def run_again(workspace: Path, minutes: int) -> str:
    """Queue another run. A run is named after its minute, so each needs its own."""
    now = datetime.now(UTC) + timedelta(minutes=minutes)
    return janitor.run_now(tasks_root(workspace), "main", now)


def last(client: TestClient) -> dict[str, Any]:
    (run, *_) = client.get("/api/runs").json()
    return run


def test_survey_then_sweeps_by_two_workers(workspace: Path, agent: Agent) -> None:
    before = git(workspace / "longitude", "for-each-ref")
    turn_on(workspace)
    with client_for(workspace, Clock()) as client:
        first, _ = worker(client, workspace)
        second, _ = worker(client, workspace, "w2")
        assert first.run_once()
        assert last(client)["result_line"] == "survey: 2 rows"
        rows = janitor.inventory(tasks_root(workspace))["rows"]
        assert [r["name"] for r in rows] == [AREA["name"], IDEA["name"]]

        agent.findings = [brief()]
        # An agent that commits anyway changes nothing either.
        agent.before = lambda cwd: git(cwd, "commit", "--allow-empty", "-m", "stray")
        run_again(workspace, 1)
        assert first.run_once()
        agent.findings = []
        run_again(workspace, 2)
        assert second.run_once()

        assert AREA["name"] in agent.prompts[1] and IDEA["name"] in agent.prompts[2]
        assert last(client)["result_line"] == "reviewed price: 0 findings"
        rows = janitor.inventory(tasks_root(workspace))["rows"]
        head = git(workspace / "longitude", "rev-parse", "main")
        assert [r["last_commit"] for r in rows] == [head, head]
        # The finding waits, and nothing offers it to a worker.
        (finding,) = janitor.findings(tasks_root(workspace))
        assert finding["title"] == "Two price lookups" and not finding["new"]
        assert queue(client) == []
        assert not first.run_once()
    assert git(workspace / "longitude", "for-each-ref") == before
    assert tasks_log(workspace) == ""


def test_the_prompt_says_what_to_review_and_what_is_filed(
    workspace: Path, agent: Agent
) -> None:
    root = tasks_root(workspace)
    (root / "main" / "old.md").write_text("---\ntitle: Known duplicate\n---\nx")
    turn_on(workspace, instructions="Mind the invoices.", max_findings=2)
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    filed: list[str] = []
    agent.before = lambda _cwd: filed.append(Path(next(
        line.split(": ", 1)[1] for line in agent.prompts[-1].splitlines()
        if line.startswith("The FILED file is: ")
    )).read_text())
    with client_for(workspace, Clock()) as client:
        assert worker(client, workspace)[0].run_once()
    assert "Mind the invoices." in agent.prompts[0]
    assert "at most 2 finding(s)" in agent.prompts[0]
    assert "You fix nothing" in agent.prompts[0]
    assert "[queued] Known duplicate" in filed[0]


def test_a_refused_report_fails_the_run_and_pauses(
    workspace: Path, agent: Agent
) -> None:
    task, clock = turn_on(workspace), Clock()
    agent.report = {"add": []}
    with client_for(workspace, clock) as client:
        loop, _ = worker(client, workspace)
        for _ in range(6):
            clock.forward(hours=1)
            if not loop.run_once():
                break
        assert last(client)["result_line"] == "the survey returned no rows"
        tick(client)
        assert queue(client) == [task]
        item = schedules.read_schedule(tasks_root(workspace), "main", janitor.JANITOR_ID)
        assert not item.active and item.paused_reason != schedules.BY_OPERATOR


def test_the_manager_checks_the_report_itself(workspace: Path, agent: Agent) -> None:
    turn_on(workspace)
    with client_for(workspace, Clock()) as client:
        loop, sent = worker(client, workspace)
        real = sent.submit
        sent.submit = lambda run, payload: real(run, {**payload, "janitor": None})
        loop.run_once()
        assert last(client)["result_line"] == "the run returned no janitor report"
    assert janitor.inventory(tasks_root(workspace))["rows"] == []


def test_a_crash_after_recording_neither_loses_nor_repeats(
    workspace: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manager dies between the commit and the end of the attempt. The same
    report then arrives at the restarted manager, after the operator has already
    promoted what was recorded."""
    root, store = tasks_root(workspace), SqliteStore()
    turn_on(workspace)
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    agent.findings = [brief()]

    async def die(*_: object, **__: object) -> None:
        raise RuntimeError("killed")

    with client_for(workspace, Clock(), store) as client:
        loop, sent = worker(client, workspace)
        with monkeypatch.context() as patched:
            patched.setattr(SqliteStore, "apply_transition", die)
            loop.run_once()
    ((run_id, payload),) = sent.submitted
    assert len(janitor.findings(root)) == 1
    janitor.promote_all(root, "main")
    # What the run was asked is read from its attempt, not from today's files.
    janitor.edit_inventory(root, "main", rows=[IDEA], removed=[AREA])

    with client_for(workspace, Clock(), store) as client:
        r = client.post(f"/api/worker/runs/{run_id}/submit", json=payload)
        assert r.status_code == 200, r.text
        assert last(client)["status"] == "completed"
        assert queue(client) == ["two-price-lookups"]
    assert janitor.findings(root) == []
    assert [r["name"] for r in janitor.inventory(root)["rows"]] == [IDEA["name"]]


def test_a_worker_without_support_gets_no_janitor_run(workspace: Path) -> None:
    task = turn_on(workspace)
    who = {"worker_id": "old", "backend": "claude-code"}
    with client_for(workspace, Clock()) as client:
        client.post("/api/worker/checkin", json=who)
        assert client.post("/api/worker/poll", json=who).json()["work"] is None
        tick(client)
        state = client.portal.call(client.app.state.store.get_task_state, None, task)
        assert state["blocked_reason"] == "no live worker provides feature 'janitor'"
        # Other tasks are unaffected.
        (tasks_root(workspace) / "main" / "plain.md").write_text("x")
        assert finish(client) == "plain"
        # A worker that has it releases the run.
        worker(client, workspace)
        tick(client)
        state = client.portal.call(client.app.state.store.get_task_state, None, task)
        assert not state or state["state"] != "blocked"


def test_the_janitor_model_applies_to_a_waiting_run(tmp_path: Path, agent: Agent) -> None:
    workspace = build_workspace(tmp_path, tasks={}, config={"default_model": "claude-code/haiku"})
    turn_on(workspace)
    settings = workspace / ".nightshift" / "manager.json"
    settings.write_text(json.dumps(
        {**json.loads(settings.read_text()), "janitor_model": "claude-code/sonnet"}
    ))
    with client_for(workspace, Clock()) as client:
        assert worker(client, workspace)[0].run_once()
    assert agent.models == ["sonnet"]


def test_a_damaged_inventory_holds_the_run(workspace: Path, agent: Agent) -> None:
    task = turn_on(workspace)
    path = tasks_root(workspace) / "main" / "janitor" / "inventory.json"
    path.write_text("{oops")
    with client_for(workspace, Clock()) as client:
        assert not worker(client, workspace)[0].run_once()
        state = client.portal.call(client.app.state.store.get_task_state, None, task)
        assert "inventory.json is not valid JSON" in state["blocked_reason"]
    assert path.read_text() == "{oops"


def test_auto_promote_is_one_commit(workspace: Path, agent: Agent) -> None:
    root = tasks_root(workspace)
    turn_on(workspace, auto_promote=True)
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    git(root, "commit", "-am", "rows")
    agent.findings = [brief("Plain"), brief("Which one", "needs_decision: true\n")]
    with client_for(workspace, Clock()) as client:
        loop, _ = worker(client, workspace)
        assert loop.run_once()
        assert git(root, "log", "--format=%s").count("janitor report") == 1
        rows = {t["task"]: t for t in client.get("/api/queue?queue=").json()}
        assert set(rows) == {"plain", "which-one"}
        assert not rows["plain"]["disabled"] and rows["which-one"]["disabled"]
        assert rows["which-one"]["needs_decision"] is True
    assert janitor.findings(root) == [] and tasks_log(workspace) == ""


def test_a_due_janitor_waits_at_the_limit(workspace: Path, agent: Agent) -> None:
    root, clock = tasks_root(workspace), Clock()
    turn_on(workspace, max_open=1)
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    agent.findings = [brief()]
    with client_for(workspace, clock) as client:
        loop, _ = worker(client, workspace)
        assert loop.run_once()
        clock.forward(days=2)
        tick(client)
        assert queue(client) == []
        janitor.remove(root, "main", ["two-price-lookups"], now=clock.now)
        tick(client)
        (run,) = queue(client)
        assert run.startswith("_janitor-")


def test_with_every_row_disabled_nothing_runs_until_one_is_enabled(
    workspace: Path, agent: Agent
) -> None:
    root, clock = tasks_root(workspace), Clock()
    turn_on(workspace)

    def disable(value: bool) -> dict[str, Any]:
        r = client.put("/api/janitor/inventory?queue=", json={
            "rows": [{**AREA, "disabled": value, "was": AREA}]})
        assert r.status_code == 200
        return r.json()

    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    with client_for(workspace, clock) as client:
        loop, _ = worker(client, workspace)
        # The run queued by the switch waits: it must not become a survey.
        assert disable(True)["pace"]["days"] == 0
        assert not loop.run_once() and agent.prompts == []
        state = client.get("/api/janitor?queue=").json()
        assert "every row of the inventory is disabled" in state["timing"]["open_run"]["waiting"]
        disable(False)
        assert loop.run_once()
        assert last(client)["result_line"] == "reviewed src/billing: 0 findings"
        # And none is created, on schedule or by hand.
        state = disable(True)
        assert state["timing"]["held"] == "Waiting: every row of the inventory is disabled"
        assert client.post("/api/janitor/run?queue=").status_code == 409
        clock.forward(days=2)
        tick(client)
        assert queue(client) == []
        disable(False)
        tick(client)
        assert len(queue(client)) == 1


def test_it_works_in_another_playlist(tmp_path: Path, agent: Agent) -> None:
    workspace = build_workspace(tmp_path, tasks={}, queues={
        "side": {"tasks": {}, "config": {"repo": "longitude", "order": []}},
    })
    turn_on(workspace, "side")
    with client_for(workspace, Clock()) as client:
        assert worker(client, workspace)[0].run_once()
    assert len(janitor.inventory(tasks_root(workspace), "side")["rows"]) == 2
    assert not list((tasks_root(workspace) / "side").glob("_janitor*.md"))


@pytest.mark.parametrize("rows", [
    [{"name": "src/a"}], [{"kind": "area"}], ["src/a"], {"src/a": "area"},
])
def test_a_malformed_inventory_holds_only_its_run(
    workspace: Path, agent: Agent, rows: object
) -> None:
    """Rows may be converted by hand, so they can be valid JSON of a wrong form."""
    task = turn_on(workspace)
    path = tasks_root(workspace) / "main" / "janitor" / "inventory.json"
    path.write_text(json.dumps({"rows": rows}))
    with client_for(workspace, Clock()) as client:
        loop, _ = worker(client, workspace)
        assert not loop.run_once()
        state = client.portal.call(client.app.state.store.get_task_state, None, task)
        assert "main/janitor/inventory.json" in state["blocked_reason"]
        (tasks_root(workspace) / "main" / "plain.md").write_text("x")
        assert finish(client) == "plain"


def test_a_run_aborted_while_its_report_waits_records_nothing(
    workspace: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = tasks_root(workspace), SqliteStore()
    turn_on(workspace, auto_promote=True)
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    agent.findings = [brief()]
    real, reads = SqliteStore.get_attempt, []

    async def ended(self: SqliteStore, run_id: str) -> Any:
        """The submit's own two reads see it running; the job's sees it ended."""
        row = await real(self, run_id)
        reads.append(run_id)
        return {**row, "state": "aborted"} if len(reads) > 2 else row

    with client_for(workspace, Clock(), store) as client:
        loop, sent = worker(client, workspace)
        answers: list[int] = []

        def patched(run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
            with monkeypatch.context() as m:
                m.setattr(SqliteStore, "get_attempt", ended)
                r = client.post(f"/api/worker/runs/{run_id}/submit", json=payload)
            answers.append(r.status_code)
            return {}

        sent.submit = patched
        loop.run_once()
        assert answers == [409] and len(reads) == 3
    assert janitor.findings(root) == []
    assert not (root / "main" / "two-price-lookups.md").exists()
    assert janitor.inventory(root)["rows"][0]["last_swept"] == ""


def test_an_inventory_damaged_during_the_run_records_nothing(
    workspace: Path, agent: Agent
) -> None:
    root = tasks_root(workspace)
    turn_on(workspace)
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    agent.findings = [brief()]
    path = root / "main" / "janitor" / "inventory.json"
    agent.before = lambda _cwd: path.write_text("{oops")  # type: ignore[assignment]
    with client_for(workspace, Clock()) as client:
        worker(client, workspace)[0].run_once()
        assert "inventory.json is not valid JSON" in last(client)["result_line"]
    assert janitor.findings(root) == []


def test_an_unreadable_report_is_a_failed_attempt(
    workspace: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_on(workspace)

    def broken(_directory: Path) -> dict[str, Any]:
        raise IsADirectoryError("findings/x.md")

    monkeypatch.setattr(janitor, "read_report", broken)
    with client_for(workspace, Clock()) as client:
        worker(client, workspace)[0].run_once()
        run = last(client)
        assert "findings/x.md" in run["result_line"] and run["turns"] == 1


def test_a_report_that_cannot_be_written_is_a_failed_attempt(
    workspace: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_on(workspace)

    def full(*_: object, **__: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(janitor, "record", full)
    with client_for(workspace, Clock()) as client:
        worker(client, workspace)[0].run_once()
        assert "No space left" in last(client)["result_line"]


def rebind(client: TestClient, repo: str = "other", **answer: Any) -> None:
    """Change the main queue's repo and, given an answer, turn the Janitor on."""
    assert client.put("/api/queue/repo?queue=", json={"repo": repo}).status_code == 200
    if answer:
        r = client.put("/api/janitor?queue=", json={"on": True, **answer})
        assert r.status_code == 200, r.text


def test_a_run_of_the_old_repo_does_not_fill_the_new_inventory(
    tmp_path: Path, agent: Agent
) -> None:
    workspace = build_workspace(tmp_path, tasks={}, repos=("longitude", "other"))
    turn_on(workspace)
    with client_for(workspace, Clock()) as client:
        loop, _ = worker(client, workspace)
        agent.before = lambda _cwd: rebind(client, new_inventory=True)
        loop.run_once()
        assert "reviewed longitude" in last(client)["result_line"]
        assert janitor.inventory(tasks_root(workspace)) == {
            "repo": "other", "rows": [], "removed": [],
        }


def test_a_waiting_survey_takes_the_new_repo(tmp_path: Path, agent: Agent) -> None:
    """With no rows yet there is nothing to settle."""
    workspace = build_workspace(tmp_path, tasks={}, repos=("longitude", "other"))
    turn_on(workspace)
    with client_for(workspace, Clock()) as client:
        loop, _ = worker(client, workspace)
        rebind(client)
        assert loop.run_once()
        assert last(client)["result_line"] == "survey: 2 rows"
    held = janitor.inventory(tasks_root(workspace))
    assert held["repo"] == "other" and len(held["rows"]) == 2


@pytest.mark.parametrize("settled_on", ["other", "third", "longitude"])
def test_a_waiting_run_is_held_until_the_inventory_is_settled(
    tmp_path: Path, agent: Agent, settled_on: str
) -> None:
    """The playlist may have changed repo again since the run was held."""
    workspace = build_workspace(
        tmp_path, tasks={}, repos=("longitude", "other", "third")
    )
    root = tasks_root(workspace)
    turn_on(workspace)
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    with client_for(workspace, Clock()) as client:
        loop, _ = worker(client, workspace)
        rebind(client)
        assert not loop.run_once() and agent.prompts == []
        rebind(client, settled_on, new_inventory=False)
        assert loop.run_once()
        assert last(client)["result_line"] == "reviewed src/billing: 0 findings"


def test_one_worker_must_be_able_to_do_all_of_a_run() -> None:
    """Support on one worker and the model on another do not make a run possible."""
    run = TaskCandidate(queue=None, task="r", model="claude-code/opus", priority=0, janitor=True)
    everyone: dict[str, Any] = {
        "available_models": {"claude-code/opus"}, "available_mcps": set(),
        "online_workers": {"old", "new"},
    }
    ((_, reason),) = unroutable(
        {None: [run]}, janitor_workers={"new": {"claude-code/sonnet"}}, **everyone
    )
    assert reason == "no live worker provides feature 'janitor'"
    able = {"new": {"claude-code/opus"}}
    assert unroutable({None: [run]}, janitor_workers=able, **everyone) == []
    assert unroutable(
        {None: [run]}, janitor_workers=able, dedication={"main": ["old"]}, **everyone
    )


def test_discover_adds_to_an_inventory_and_changes_nothing_in_it(
    workspace: Path, agent: Agent
) -> None:
    root = tasks_root(workspace)
    turn_on(workspace, max_open=1)
    old = {"kind": "area", "name": "src/old"}
    janitor.edit_inventory(root, "main", rows=[{**AREA, "note": "mine"}, old, IDEA], removed=[])
    janitor.edit_inventory(root, "main", rows=[], removed=[IDEA])
    before = janitor.inventory(root)["rows"]
    # The limit on open work does not hold a survey: it files nothing.
    (root / "main" / "found.md").write_text("---\nfound_by: x\ndisabled: true\n---\nx")
    new = {"kind": "area", "name": "src/new"}
    agent.report = {"add": [{**AREA, "name": "src/billing/"}, IDEA, new], "retire": [old]}
    with client_for(workspace, Clock()) as client:
        loop, _ = worker(client, workspace)
        (first,) = (t for t in queue(client) if t.startswith("_janitor"))
        client.delete(f"/api/tasks/{first}?queue=")
        for added in (1, 0):
            r = client.post("/api/janitor/discover?queue=")
            assert r.status_code == 200, r.text
            assert loop.run_once()
            assert last(client)["status"] == "completed"
            rows = janitor.inventory(root)["rows"]
            assert rows[:2] == before and [r["name"] for r in rows[2:]] == ["src/new"]
            assert janitor.last_run(root)["added"] == added
            agent.report = {"add": []}  # nothing new is a success, too
    assert "already has these rows" in agent.prompts[0]
    assert "- area `src/old`" in agent.prompts[0]
    assert "removed these rows. Do not list them:\n\n- concept `price`" in agent.prompts[0]


def test_discover_fills_an_empty_inventory_while_off(workspace: Path, agent: Agent) -> None:
    with client_for(workspace, Clock()) as client:
        assert client.post("/api/janitor/discover?queue=").status_code == 200
        assert worker(client, workspace)[0].run_once()
        state = client.get("/api/janitor?queue=").json()
        assert not state["on"] and len(state["inventory"]["rows"]) == 2
        assert state["inventory"]["repo"] == "longitude"


@pytest.mark.parametrize(
    ("review", "heading"), [("thermo", "# Thermo review"), ("cleanup", "# Cleanup review")]
)
def test_a_review_reaches_the_agent_and_its_findings_are_marked(
    workspace: Path, agent: Agent, review: str, heading: str
) -> None:
    root = tasks_root(workspace)
    turn_on(workspace, **{f"max_{review}": 4})
    janitor.edit_inventory(root, "main", rows=[AREA], removed=[])
    agent.findings = [brief("Plain"), brief("Deep", f"{review}: true\n")]
    with client_for(workspace, Clock()) as client:
        loop, _ = worker(client, workspace)
        assert loop.run_once()
        assert last(client)["result_line"] == f"reviewed src/billing: 2 findings (1 {review})"
        assert {f["name"]: f["review"] for f in janitor.findings(root)} == {
            "plain": None, "deep": review,
        }
        assert janitor.last_run(root)[review] == 1
        client.post("/api/findings/promote?queue=", json={"names": ["deep"]})
        (task,) = client.get("/api/queue?queue=").json()
        assert task["review"] == review
        prompt = agent.prompts[0]
        assert "Report at most 4 finding(s) from it" in prompt
        assert prompt.index("# Janitor") < prompt.index(heading)

        client.delete("/api/tasks/deep?queue=")
        r = client.put("/api/janitor?queue=", json={review: False})
        assert r.json()["settings"][review] is False
        agent.findings = []
        run_again(workspace, 1)
        assert loop.run_once()
        assert heading not in agent.prompts[1]
        assert janitor.last_run(root)[review] is None
        r = client.put("/api/janitor?queue=", json={review: True})
        assert r.json()["settings"][review] is True


def test_a_survey_has_no_further_reviews(workspace: Path, agent: Agent) -> None:
    turn_on(workspace)
    with client_for(workspace, Clock()) as client:
        assert worker(client, workspace)[0].run_once()
    assert "# Thermo review" not in agent.prompts[0]
    assert "# Cleanup review" not in agent.prompts[0]
