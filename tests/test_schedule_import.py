"""Schedules published as briefs in a repo's ``.tasks/`` inbox."""

from __future__ import annotations

from pathlib import Path

import pytest

from _schedules import Clock, client_for, finish, queue, tasks_log, tick, view
from _workspace import build_workspace, git, git_commit_all
from nightshift import schedules
from nightshift.auto_import import set_auto_import
from nightshift.manager.store_sqlite import SqliteStore
from nightshift.spawn_daily import split_frontmatter


TIMING = "schedule: daily at 17:00\ntimezone: Pacific/Guam"


def brief(timing: str = TIMING, body: str = "Audit it.", title: str = "Audit") -> str:
    return f"---\ntitle: {title}\n{timing}\n---\n\n{body}\n"


class Inbox:
    """A repo's inbox and the two ways its briefs reach the queue."""

    def __init__(self, ws: Path, client, clock: Clock, auto: bool) -> None:
        self.ws, self.client, self.clock, self.auto = ws, client, clock, auto
        self.repo, self.store = ws / "longitude", ws / "nightshift-tasks"

    def publish(self, text: str, name: str = "audit") -> None:
        path = self.repo / f".tasks/main/{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git_commit_all(self.repo, "publish")

    def pull(self) -> None:
        if self.auto:
            self.client.app.state.reconciler._auto_import_checked_at.clear()
            tick(self.client)
        else:
            r = self.client.post("/api/queue/repo-tasks/import?queue=", json={})
            assert r.status_code == 200, r.text
        assert tasks_log(self.ws) == ""

    def source(self, name: str = "audit") -> str | None:
        """The published text on ``main``, or None once it was drained."""
        path = f".tasks/main/{name}.md"
        if path not in git(self.repo, "ls-tree", "-r", "--name-only", "main").split("\n"):
            return None
        return git(self.repo, "show", f"main:{path}")

    def meta(self) -> dict:
        path = self.store / "main/schedules/audit.md"
        return split_frontmatter(path.read_text())[0]


@pytest.fixture(params=[True, False], ids=["auto", "manual"])
def inbox(request, tmp_path: Path):
    ws, clock = build_workspace(tmp_path, tasks={}), Clock()
    if request.param:
        set_auto_import(ws / "nightshift-tasks", "longitude", True)
        git_commit_all(ws / "nightshift-tasks", "auto-import on")
    with client_for(ws, clock, SqliteStore()) as client:
        yield Inbox(ws, client, clock, request.param)


def test_a_brief_with_a_schedule_becomes_a_schedule(inbox: Inbox) -> None:
    inbox.publish(brief(TIMING + "\npriority: 2\nlast_slot: 2020-01-01T00:00:00Z\nfailed: true"))
    inbox.pull()
    item = view(inbox.client)
    assert (item["id"], item["title"], item["active"]) == ("audit", "Audit", True)
    assert (item["schedule"], item["timezone"]) == ("daily at 17:00", "Pacific/Guam")
    assert inbox.meta()["priority"] == 2 and "failed" not in inbox.meta()
    assert queue(inbox.client) == [] and inbox.source() is None
    # Its first run waits for the next slot, and is an ordinary scheduled run.
    inbox.clock.forward(days=1)
    tick(inbox.client)
    (run,) = queue(inbox.client)
    raw = split_frontmatter((inbox.store / f"main/{run}.md").read_text())[0]
    assert (raw["kind"], raw["schedule"]) == ("scheduled", "audit")
    assert not {"imported_from", "imported_digest", "timezone"} & set(raw)


def test_quoted_values_and_an_interval_without_a_timezone(inbox: Inbox) -> None:
    inbox.publish(brief('schedule: "every 6h"\nno_change: \'failure\''))
    inbox.pull()
    item = view(inbox.client)
    assert (item["schedule"], item["timezone"], item["no_change"]) == (
        "every 6h", "UTC", "failure"
    )


@pytest.mark.parametrize(("timing", "reason"), [
    ("schedule: hourly", "not a schedule: 'hourly'"),
    ("schedule:", "not a schedule: ''"),
    ("schedule: daily at 17:00", "timezone is required"),
    ("schedule: daily at 17:00\ntimezone: Mars/Base", "unknown timezone"),
    (TIMING + "\nno_change: maybe", "no_change must be"),
    (TIMING + "\nloop: true", "cannot use loop"),
])
def test_a_bad_schedule_is_reported_at_its_source(
    inbox: Inbox, timing: str, reason: str
) -> None:
    inbox.publish(brief(timing))
    inbox.publish("Do beta.\n", "beta")
    inbox.pull()
    assert queue(inbox.client) == ["beta"] and inbox.source("beta") is None
    assert inbox.client.get("/api/schedules?queue=").json() == []
    meta = split_frontmatter(inbox.source() or "")[0]
    assert reason in meta["import_error"] and "disabled" not in meta
    # Reported once; a second pass changes nothing.
    head = git(inbox.repo, "rev-parse", "main")
    inbox.pull()
    assert git(inbox.repo, "rev-parse", "main") == head
    # Correcting the line is enough, with the report still in the file.
    inbox.publish(brief(TIMING + f"\nimport_error: {meta['import_error']}"))
    inbox.pull()
    assert view(inbox.client)["active"] and "import_error" not in inbox.meta()


def test_republishing_updates_the_schedule_and_keeps_its_position(inbox: Inbox) -> None:
    inbox.publish(brief(TIMING + "\npriority: 2"))
    inbox.pull()
    inbox.clock.forward(days=1)
    tick(inbox.client)
    (run,) = queue(inbox.client)
    before = inbox.meta()
    inbox.publish(brief("timezone: Pacific/Guam\nschedule: Daily at 17:00", "New text."))
    inbox.pull()
    after = inbox.meta()
    for key in ("anchor", "last_slot", "last_task", "status"):
        assert after[key] == before[key], key
    assert "priority" not in after or after["priority"] != 2
    text = (inbox.store / "main/schedules/audit.md").read_text()
    assert "New text." in text and "Audit it." not in text
    # The open run keeps the brief it was created with.
    assert "Audit it." in (inbox.store / f"main/{run}.md").read_text()
    assert queue(inbox.client) == [run] and inbox.source() is None


def test_republishing_new_timing_restarts_the_position(inbox: Inbox) -> None:
    inbox.publish(brief())
    inbox.pull()
    path = inbox.store / "main/schedules/audit.md"
    old = inbox.meta()["last_slot"]
    path.write_text(path.read_text().replace(old, "2026-01-01T00:00:00Z"))
    git_commit_all(inbox.store, "age it")
    inbox.publish(brief("schedule: every 1h"))
    inbox.pull()
    assert not inbox.meta()["last_slot"].startswith("2026-01-01")
    assert queue(inbox.client) == []


def test_a_brief_can_pause_a_schedule_but_never_reactivate_it(inbox: Inbox) -> None:
    inbox.publish(brief(TIMING + "\ndisabled: true"))
    inbox.pull()
    assert view(inbox.client)["paused_reason"] == schedules.BY_OPERATOR
    inbox.publish(brief(TIMING + "\ndisabled: false", "v2"))
    inbox.pull()
    assert view(inbox.client)["active"] is False


def test_a_source_whose_removal_failed_is_drained_without_a_rewrite(inbox: Inbox) -> None:
    inbox.publish(brief())
    inbox.pull()
    path = inbox.store / "main/schedules/audit.md"
    path.write_text(path.read_text().replace("Audit it.", "Edited in the UI."))
    git_commit_all(inbox.store, "edit")
    inbox.publish(brief())  # the same text, published still
    inbox.pull()
    assert "Edited in the UI." in path.read_text() and inbox.source() is None


def test_a_schedule_brief_replaces_a_queued_task(inbox: Inbox) -> None:
    inbox.publish("---\ntitle: Audit\n---\n\nOnce.\n")
    inbox.pull()
    assert queue(inbox.client) == ["audit"]
    inbox.publish(brief())
    inbox.pull()
    assert queue(inbox.client) == [] and view(inbox.client)["id"] == "audit"


def test_a_schedule_brief_does_not_replace_a_started_task(inbox: Inbox) -> None:
    inbox.publish("---\ntitle: Audit\n---\n\nOnce.\n")
    inbox.pull()
    finish(inbox.client, status="error")
    inbox.publish(brief())
    inbox.pull()
    assert queue(inbox.client) == ["audit"]
    assert inbox.client.get("/api/schedules?queue=").json() == []
    assert "disabled: true" in (inbox.source() or "")


def test_an_ordinary_brief_does_not_replace_a_schedule(inbox: Inbox) -> None:
    inbox.publish(brief())
    inbox.pull()
    inbox.publish("Just once.\n")
    inbox.pull()
    assert queue(inbox.client) == [] and view(inbox.client)["active"]
    assert "import_error: a schedule named 'audit'" in (inbox.source() or "")


def test_the_preview_and_result_name_schedules_and_errors(tmp_path: Path) -> None:
    ws = build_workspace(tmp_path, tasks={})
    with client_for(ws, Clock()) as client:
        inbox = Inbox(ws, client, Clock(), False)
        inbox.publish(brief())
        inbox.publish(brief("schedule: hourly"), "bad")
        rows = client.get("/api/queue/repo-tasks?queue=").json()["tasks"]
        assert [(t["task"], t["schedule"], bool(t["error"])) for t in rows] == [
            ("audit", "daily at 17:00", False), ("bad", "hourly", True),
        ]
        out = client.post("/api/queue/repo-tasks/import?queue=", json={}).json()
        assert [t["kind"] for t in out["imported"]] == ["schedule"]
        assert out["refused"] == [] and out["invalid"][0]["task"] == "bad"


def test_a_leftover_schedule_line_does_not_stop_repeat(tmp_path: Path) -> None:
    ws = build_workspace(tmp_path, tasks={"audit": brief()})
    with client_for(ws, Clock()) as client:
        r = client.patch(
            "/api/tasks/audit?queue=", json={"schedule": "every 1h", "timezone": "UTC"}
        )
        assert r.json() == {"kind": "schedule", "id": "audit"}


def test_the_authors_guide_shows_only_what_the_importer_accepts() -> None:
    guide = (Path(__file__).parents[1] / "docs/specs/adding-tasks.md").read_text()
    examples = [split_frontmatter(e.split("```")[0])[0] for e in guide.split("```markdown\n")[1:]]
    assert [schedules.published_error("example", m) for m in examples if "schedule" in m] == [None]
    table = guide.split("### The rule")[1].split("Times are")[0]
    forms = [line.split("`")[1] for line in table.splitlines() if line.startswith("| `")]
    assert len(forms) == 4
    for form in [*forms, "every 15m", "every 366d"]:
        schedules.parse_rule(form)
