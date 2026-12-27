"""The Quant review: a second reviewer beside the Janitor. It has its own
settings, inventory, schedule and model, and shares FINDINGS."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from _janitor import AREA, IDEA, Agent, brief, swept, worker
from _schedules import Clock, client_for, queue, tick
from _workspace import build_workspace
from nightshift import backends, janitor, schedules
from nightshift.janitor import JANITOR, QUANT_REVIEW, Reviewer
from nightshift.task_files import list_queue, read_task


NOW = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
BOTH = pytest.mark.parametrize(
    ("one", "other"), [(QUANT_REVIEW, JANITOR), (JANITOR, QUANT_REVIEW)],
    ids=["quant", "janitor"],
)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return build_workspace(tmp_path, tasks={}, repos=("longitude", "other"))


@pytest.fixture
def root(workspace: Path) -> Path:
    """Both reviewers set up, and neither with a run in the queue."""
    root = workspace / "nightshift-tasks"
    for reviewer in (JANITOR, QUANT_REVIEW):
        run = janitor.save_settings(
            root, "main", {}, now=NOW, on=True, repo="longitude", reviewer=reviewer
        )
        (root / "main" / f"{run}.md").unlink()
        janitor.edit_inventory(root, "main", rows=[AREA], removed=[], reviewer=reviewer)
    return root


def save(root: Path, reviewer: Reviewer, **changes: Any) -> None:
    janitor.save_settings(root, "main", changes, now=NOW, reviewer=reviewer)


def record(root: Path, reviewer: Reviewer, *briefs: str) -> dict[str, Any]:
    block = janitor.persisted_block(
        janitor.work_block(root, "main", "longitude", "x", reviewer=reviewer)
    )
    report = janitor.check_report(
        {"commit": "abc", "rows": [swept(AREA)], "findings": list(briefs)}, block
    )
    return janitor.record(
        root, "main", run_id=f"{reviewer.id}-{briefs[:1]}", task=f"{reviewer.id}-run",
        block=block, report=report, now=NOW,
    )


def waiting(root: Path) -> dict[str, str]:
    return {f["name"]: f["reviewer"] for f in janitor.findings(root)}


def tasks(root: Path) -> list[str]:
    return [t["task"] for t in list_queue(root, "main")]


def test_its_findings_are_tagged_and_keep_the_tag_when_promoted(root: Path) -> None:
    # The agent is not asked to tag them, and cannot do it for the Janitor.
    record(root, QUANT_REVIEW, brief("Theta is per year"))
    record(root, JANITOR, brief("Dead code", "quant: true\n"))
    assert {f["name"]: f["review"] for f in janitor.findings(root)} == {
        "theta-is-per-year": "quant", "dead-code": None,
    }
    assert all(f["new"] for f in janitor.findings(root))
    janitor.promote(root, "main", ["theta-is-per-year"])
    (task,) = list_queue(root, "main")
    assert task["review"] == "quant"


def test_a_tag_does_not_get_a_janitor_finding_past_the_limit(root: Path) -> None:
    save(root, JANITOR, max_findings=1)
    with pytest.raises(ValueError, match="2 findings, but the limit is 1"):
        record(root, JANITOR, brief("A"), brief("B", "quant: true\n"))


@BOTH
def test_auto_promote_leaves_the_others_findings(
    root: Path, one: Reviewer, other: Reviewer
) -> None:
    record(root, other, brief("Theirs"))
    record(root, one, brief("Waiting"))
    save(root, one, auto_promote=True)
    assert tasks(root) == ["waiting"] and waiting(root) == {"theirs": other.id}
    record(root, one, brief("Later"))
    assert tasks(root) == ["waiting", "later"] and waiting(root) == {"theirs": other.id}


def test_a_mixed_promotion_uses_each_ones_priority(root: Path) -> None:
    save(root, QUANT_REVIEW, finding_priority=1)
    save(root, JANITOR, finding_priority=4)
    record(root, JANITOR, brief("Old"))
    record(root, QUANT_REVIEW, brief("Wrong"))
    janitor.promote(root, "main", ["old", "wrong"])
    found = {n: read_task(root, n, "main")["frontmatter_raw"]["priority"] for n in tasks(root)}
    assert {name: int(p) for name, p in found.items()} == {"old": 4, "wrong": 1}


@BOTH
def test_a_run_leaves_the_others_inventory_and_last_run(
    root: Path, one: Reviewer, other: Reviewer
) -> None:
    before = janitor.inventory(root, "main", other)
    record(root, one, brief("A"))
    assert janitor.inventory(root, "main", one)["rows"][0]["last_swept"]
    assert janitor.inventory(root, "main", other) == before
    assert janitor.last_run(root, "main", other) is None
    last = janitor.last_run(root, "main", one)
    assert last is not None and last["findings"] == 1


@BOTH
def test_removed_findings_are_forgotten_separately_but_known_to_both(
    root: Path, one: Reviewer, other: Reviewer
) -> None:
    record(root, one, brief("Mine"))
    record(root, other, brief("Theirs"))
    janitor.remove(root, "main", ["mine", "theirs"], now=NOW)
    filed = {f["title"] for f in janitor.filed_work(root, "longitude")}
    assert filed == {"Mine", "Theirs"}
    janitor.forget_removed(root, "main", one)
    assert janitor.removed_count(root, "main", one) == 0
    assert janitor.removed_count(root, "main", other) == 1


def test_neither_ones_run_is_open_work(root: Path) -> None:
    for reviewer in (JANITOR, QUANT_REVIEW):
        janitor.run_now(root, "main", NOW, reviewer=reviewer)
    assert len(tasks(root)) == 2
    assert janitor.open_work(root) == {"findings": 0, "queued": 0}
    assert janitor.filed_work(root, "longitude") == []


def test_each_is_held_by_its_own_limit(root: Path) -> None:
    save(root, QUANT_REVIEW, max_open=1)
    record(root, JANITOR, brief("A"))
    later = NOW + timedelta(days=2)
    assert janitor.fire(root, "main", QUANT_REVIEW.id, later) is None
    assert janitor.fire(root, "main", JANITOR.id, later)


def test_its_id_is_reserved(root: Path) -> None:
    with pytest.raises(ValueError, match="reserved for the Quant review"):
        schedules.delete_schedule(root, "main", QUANT_REVIEW.id)


def test_a_run_from_before_there_were_two_is_the_janitors(root: Path) -> None:
    block = {"rows": [AREA], "survey": False, "max_findings": 3, "repo": "longitude"}
    report = janitor.check_report({"rows": [swept(AREA)], "findings": [brief("A")]}, block)
    janitor.record(root, "main", run_id="r", task="t", block=block, report=report, now=NOW)
    assert waiting(root) == {"a": JANITOR.id}


# ----- through the manager ------------------------------------------------- #


def state(client: TestClient, path: str = "/api/quant") -> dict[str, Any]:
    r = client.get(f"{path}?queue=")
    assert r.status_code == 200, r.text
    return r.json()


def test_its_settings_are_its_own(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        r = client.put("/api/quant?queue=", json={
            "on": True, "schedule": "every 6h", "max_findings": 5, "instructions": "Mind theta.",
        })
        assert r.status_code == 200 and r.json()["on"]
        quant, other = state(client), state(client, "/api/janitor")
        assert quant["settings"]["max_findings"] == 5
        assert quant["timing"]["schedule"] == "every 6h"
        assert quant["timing"]["open_run"]["task"].startswith("_quant-")
        assert not other["on"] and other["settings"]["max_findings"] == 3
        # It has no further reviews, in what it shows or in what it takes.
        assert not {"thermo", "max_thermo", "cleanup", "max_cleanup"} & {
            *quant["settings"], *quant["limits"]
        }
        assert client.put("/api/quant?queue=", json={"thermo": True}).status_code == 400
        assert client.delete("/api/schedules/_quant?queue=").status_code == 400
        on = {r["id"]: r["on"] for r in state(client, "/api/findings")["reviewers"]}
        assert on == {"_janitor": False, "_quant": True}


def test_a_new_repo_turns_both_off(workspace: Path) -> None:
    with client_for(workspace, Clock()) as client:
        for path in ("/api/janitor", "/api/quant"):
            assert client.put(f"{path}?queue=", json={"on": True}).json()["on"]
        assert client.put("/api/queue/config?queue=", json={"repo": "other"}).status_code == 200
        assert not state(client)["on"] and not state(client, "/api/janitor")["on"]


def test_from_the_survey_to_a_tagged_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = Agent()
    monkeypatch.setattr(backends, "require_backend", lambda _provider: agent)
    workspace = build_workspace(
        tmp_path, tasks={}, config={"default_model": "claude-code/haiku"}
    )
    path = workspace / ".nightshift" / "manager.json"
    path.write_text(json.dumps(
        {**json.loads(path.read_text()), "quant_model": "claude-code/sonnet"}
    ))
    root = workspace / "nightshift-tasks"
    with client_for(workspace, Clock()) as client:
        assert client.put(
            "/api/quant?queue=", json={"on": True, "instructions": "Mind theta."}
        ).status_code == 200
        loop, _ = worker(client, workspace)
        assert loop.run_once()
        rows = janitor.inventory(root, "main", QUANT_REVIEW)["rows"]
        assert [r["name"] for r in rows] == [AREA["name"], IDEA["name"]]
        assert janitor.inventory(root)["rows"] == []

        agent.findings = [brief("EV omits commissions")]
        janitor.run_now(
            root, "main", datetime.now(UTC) + timedelta(minutes=1), reviewer=QUANT_REVIEW
        )
        tick(client)
        assert loop.run_once()
        (finding,) = state(client, "/api/findings")["findings"]
        assert finding["review"] == "quant" and queue(client) == []
    prompt = agent.prompts[1]
    assert "# Quant review" in prompt and "# Janitor" not in prompt
    assert "Mind theta." in prompt and "Then do the" not in prompt
    # Its own model, for routing and for the run.
    assert agent.models == ["sonnet", "sonnet"]
