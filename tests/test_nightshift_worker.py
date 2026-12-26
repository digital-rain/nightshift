"""Worker tests (Phase 2): config + model resolution, and a full worker<->manager
handshake that actually lands a commit on main via the manager (co-located).
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

import nightshift.backends as backends_mod
from _workspace import build_workspace
from nightshift.backends import WorkerResult, WorkerSpec
from nightshift.manager.app import create_app
from nightshift.manager.store_sqlite import SqliteStore
from nightshift.worker.config import WorkerConfig, load_worker_config
from nightshift.worker.execute import execute_work_order
from nightshift.worker.local_store import LocalStore
from nightshift.worker.loop import WorkerLoop
from nightshift.worker.ui_app import create_worker_app


def _seed(tmp_path: Path, tasks: dict[str, str]) -> Path:
    """Build a two-root workspace seeded with ``tasks`` in the default queue.

    Returns the workspace path. The content store is
    ``<workspace>/nightshift-tasks`` and the default target repo (``longitude``)
    is bound to the ``main`` queue, so a dispatched task lands there.
    """
    return build_workspace(tmp_path, tasks=tasks)


def test_worker_info_stamps_server_now(tmp_path: Path) -> None:
    """The worker UI renders "ago" strings from host timestamps, so it needs the
    host's own clock to subtract against -- otherwise a drifted worker host
    inflates every age by the drift."""
    build_workspace(tmp_path, tasks={})
    cfg = WorkerConfig(workspace=tmp_path, worker_id="w1", manager_url="http://x")
    app = create_worker_app(cfg, LocalStore(tmp_path))
    with TestClient(app) as client:
        info = client.get("/api/info").json()
        stamped = datetime.fromisoformat(info["server_now"])
        assert stamped.tzinfo is not None
        assert abs((datetime.now(UTC) - stamped).total_seconds()) < 60


# --------------------------------------------------------------------------- #
# worker UI: /api/backends powers the settings vendor dropdown
# --------------------------------------------------------------------------- #


def test_worker_api_backends_lists_vendors(tmp_path: Path) -> None:
    """The settings vendor dropdown is filled from GET /api/backends, so the
    worker UI must serve every registered backend's name (e.g. cursor)."""
    build_workspace(tmp_path, tasks={})
    cfg = WorkerConfig(workspace=tmp_path, worker_id="w1", manager_url="http://x")
    app = create_worker_app(cfg, LocalStore(tmp_path))
    with TestClient(app) as client:
        resp = client.get("/api/backends")
        assert resp.status_code == 200
        names = [b["name"] for b in resp.json()["backends"]]
        assert names == backends_mod.backend_names()
        assert "cursor" in names


# --------------------------------------------------------------------------- #
# config + model resolution
# --------------------------------------------------------------------------- #


def _cfg(**kw) -> WorkerConfig:
    base: dict[str, Any] = dict(workspace=Path("/tmp"), worker_id="w", manager_url="http://x")
    base.update(kw)
    return WorkerConfig(**base)


def test_worker_config_from_env(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path, {})
    monkeypatch.setenv("NIGHTSHIFT_MANAGER_URL", "http://mgr:8800/")
    monkeypatch.setenv("NIGHTSHIFT_WORKER_ID", "worker-x")
    monkeypatch.setenv("NIGHTSHIFT_WORKER_QUEUES", "main,alpha")
    monkeypatch.setenv("NIGHTSHIFT_WORKER_PRIORITIES", "0,1")
    monkeypatch.setenv("NIGHTSHIFT_WORKER_MODELS", "claude-code/claude-opus-4-8, cursor/gpt-5")
    cfg = load_worker_config(tmp_path)
    assert cfg.worker_id == "worker-x"
    assert cfg.manager_url == "http://mgr:8800"  # trailing slash stripped
    assert cfg.queues == ["main", "alpha"]
    assert cfg.priorities == [0, 1]
    assert cfg.models == ["claude-code/claude-opus-4-8", "cursor/gpt-5"]
    assert cfg.providers() == {"claude-code", "cursor"}


def test_resolve_auto_max_default_qualified() -> None:
    cfg = _cfg()
    assert cfg.resolve_model("auto") == ("claude-code/claude-sonnet-4-6", None)
    assert cfg.resolve_model("max") == ("claude-code/claude-opus-4-8", None)
    assert cfg.resolve_model(None) == ("claude-code/claude-sonnet-4-6", None)


def test_resolve_auto_max_honor_overrides() -> None:
    cfg = _cfg(auto_model="ollama-cloud/gpt-oss:120b", max_model="ollama-cloud/deepseek-v3.1:671b")
    assert cfg.resolve_model("auto") == ("ollama-cloud/gpt-oss:120b", None)
    assert cfg.resolve_model("max") == ("ollama-cloud/deepseek-v3.1:671b", None)


def test_resolve_explicit_qualified_passthrough() -> None:
    cfg = _cfg()
    assert cfg.resolve_model("cursor/gpt-5") == ("cursor/gpt-5", None)


def test_resolve_explicit_alias_remap() -> None:
    cfg = _cfg(model_aliases={"cursor/gpt-5": "cursor/gpt-5.1"})
    assert cfg.resolve_model("cursor/gpt-5") == ("cursor/gpt-5.1", None)


def test_providers_derived_from_models() -> None:
    cfg = _cfg(models=["claude-code/claude-opus-4-8", "ollama-cloud/gpt-oss:120b"])
    assert cfg.providers() == {"claude-code", "ollama-cloud"}


def test_advertised_models_filters_unavailable(monkeypatch) -> None:
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "which", lambda _n: None)
    monkeypatch.setenv("OLLAMA_API_KEY", "k")
    cfg = _cfg(models=["claude-code/claude-opus-4-8", "ollama-cloud/gpt-oss:120b"])
    assert cfg.advertised_models() == ["ollama-cloud/gpt-oss:120b"]


def test_legacy_backend_qualifies_bare_models(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path, {})
    (tmp_path / ".nightshift").mkdir(exist_ok=True)
    (tmp_path / ".nightshift" / "worker.json").write_text(
        '{"backend": "ollama", "models": ["llama3.1", "llama3.1:70b"]}'
    )
    cfg = load_worker_config(tmp_path)
    assert cfg.models == ["ollama/llama3.1", "ollama/llama3.1:70b"]


def test_model_timeout_default_zero() -> None:
    assert _cfg().model_timeout_seconds == 0.0


def test_worker_config_advertises_capabilities(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("NIGHTSHIFT_MANAGER_URL", "http://mgr")
    monkeypatch.setenv("NIGHTSHIFT_WORKER_MODELS", "claude-code/claude-opus-4-8, cursor/gpt-5.5")
    monkeypatch.setenv("NIGHTSHIFT_WORKER_MCPS", "slack,github")
    cfg = load_worker_config(tmp_path)
    assert cfg.models == ["claude-code/claude-opus-4-8", "cursor/gpt-5.5"]
    assert cfg.mcps == ["slack", "github"]


# --------------------------------------------------------------------------- #
# ollama-cloud backend
# --------------------------------------------------------------------------- #


class _FakeOllamaResponse:
    """Minimal stand-in for an ``httpx.stream`` context manager."""

    def __init__(self, lines: list[str], status_code: int = 200, text: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self._lines = lines

    def __enter__(self) -> _FakeOllamaResponse:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def iter_lines(self):
        yield from self._lines

    def read(self) -> bytes:
        return b""


def test_ollama_cloud_registered() -> None:
    assert "ollama-cloud" in backends_mod.backend_names()
    backend = backends_mod.get_backend("ollama-cloud")
    assert isinstance(backend, backends_mod.OllamaCloudBackend)
    assert backend.agentic is False


def test_ollama_cloud_availability(monkeypatch) -> None:
    backend = backends_mod.OllamaCloudBackend()
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    assert backend.available({}) is False
    # Either the env var or a config override makes it available.
    assert backend.available({"ollama_cloud_api_key": "k"}) is True
    monkeypatch.setenv("OLLAMA_API_KEY", "env-key")
    assert backend.available({}) is True


def test_ollama_cloud_model_defaults() -> None:
    cfg = _cfg(auto_model="ollama-cloud/gpt-oss:120b", max_model="ollama-cloud/deepseek-v3.1:671b")
    assert cfg.resolve_model("auto") == ("ollama-cloud/gpt-oss:120b", None)
    assert cfg.resolve_model("max") == ("ollama-cloud/deepseek-v3.1:671b", None)
    # explicit ids pass through unchanged.
    assert cfg.resolve_model("ollama-cloud/qwen3-coder:480b") == ("ollama-cloud/qwen3-coder:480b", None)


def test_ollama_cloud_missing_key_errors(monkeypatch) -> None:
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    spec = WorkerSpec(
        task="t", prompt="hi", model="gpt-oss:120b", max_turns=None,
        cwd=Path("/tmp"), env={}, config={},
    )
    result = backends_mod.OllamaCloudBackend().run(spec, lambda _l: None, lambda: None)
    assert result.returncode == 2
    assert result.error is not None and "OLLAMA_API_KEY" in result.error


def test_ollama_cloud_sends_bearer_to_cloud(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    lines = [
        json.dumps({"response": "Hello"}),
        json.dumps({
            "response": " world", "done": True,
            "prompt_eval_count": 5, "eval_count": 7,
        }),
    ]

    def fake_stream(method, url, *, json=None, headers=None, timeout=None):
        captured.update(method=method, url=url, headers=headers, body=json)
        return _FakeOllamaResponse(lines)

    monkeypatch.setattr(backends_mod.httpx, "stream", fake_stream)
    monkeypatch.setenv("OLLAMA_API_KEY", "test-key-123")
    spec = WorkerSpec(
        task="t", prompt="why is the sky blue?", model="gpt-oss:120b",
        max_turns=None, cwd=Path("/tmp"), env={}, config={},
    )
    logs: list[str] = []
    result = backends_mod.OllamaCloudBackend().run(spec, logs.append, lambda: None)

    assert result.returncode == 0
    assert result.turns == 1
    assert (result.input_tokens, result.output_tokens) == (5, 7)
    assert captured["url"] == "https://ollama.com/api/generate"
    assert captured["headers"] == {"Authorization": "Bearer test-key-123"}
    assert captured["body"]["model"] == "gpt-oss:120b"
    output = "".join(logs)
    assert output.startswith("  [ollama-cloud] gpt-oss:120b @ https://ollama.com")
    assert "Hello world" in output


def test_ollama_cloud_config_overrides_host_and_key(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    lines = [json.dumps({"response": "ok", "done": True})]

    def fake_stream(method, url, *, json=None, headers=None, timeout=None):
        captured.update(url=url, headers=headers, body=json)
        return _FakeOllamaResponse(lines)

    monkeypatch.setattr(backends_mod.httpx, "stream", fake_stream)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    spec = WorkerSpec(
        task="t", prompt="hi", model="auto", max_turns=None,
        cwd=Path("/tmp"), env={},
        config={
            "ollama_cloud_host": "https://proxy.internal/",
            "ollama_cloud_model": "qwen3-coder:480b",
            "ollama_cloud_api_key": "cfg-key",
        },
    )
    result = backends_mod.OllamaCloudBackend().run(spec, lambda _l: None, lambda: None)
    assert result.returncode == 0
    assert captured["url"] == "https://proxy.internal/api/generate"
    assert captured["headers"] == {"Authorization": "Bearer cfg-key"}
    assert captured["body"]["model"] == "qwen3-coder:480b"


# --------------------------------------------------------------------------- #
# Full handshake: poll -> execute (fake backend commits) -> submit -> land
# --------------------------------------------------------------------------- #


class _CommittingBackend:
    """A fake agentic backend that writes a file and commits it in the worktree,
    so the worker produces a landable branch the manager can squash."""

    name = "claude-code"
    agentic = True

    def available(self, config=None) -> bool:
        return True

    def run(self, spec, emit_log, should_abort, on_worker_start=None) -> WorkerResult:
        emit_log(f"fake backend working on {spec.task}\n")
        new_file = spec.cwd / "GENERATED.txt"
        new_file.write_text(f"done by {spec.task}\n")
        subprocess.run(["git", "add", "-A"], cwd=spec.cwd, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", f"work for {spec.task}"],
            cwd=spec.cwd, check=True, capture_output=True,
        )
        return WorkerResult(returncode=0)


class _LoopClient:
    """Adapts the manager TestClient to the ManagerClient surface the loop uses."""

    def __init__(self, client: TestClient) -> None:
        self._c = client

    def checkin(
        self, worker_id, *, backend, queues, priorities,
        models=None, mcps=None, meta=None, lane=None,
    ) -> dict[str, Any]:
        return self._c.post(
            "/api/worker/checkin",
            json={"worker_id": worker_id, "backend": backend, "queues": queues,
                  "priorities": priorities, "models": models, "mcps": mcps,
                  "meta": meta},
        ).json()

    def poll(self, worker_id, *, backend, queues, priorities, models=None, mcps=None, exclude_queues=None, lane=None):
        return self._c.post(
            "/api/worker/poll",
            json={"worker_id": worker_id, "backend": backend, "queues": queues,
                  "priorities": priorities, "models": models, "mcps": mcps,
                  "exclude_queues": exclude_queues},
        ).json()

    def heartbeat(self, worker_id, *, lease_id=None, phase=None) -> None:
        self._c.post(
            "/api/worker/heartbeat",
            json={"worker_id": worker_id, "lease_id": lease_id, "phase": phase},
        )

    def post_events(self, run_id, events) -> None:
        self._c.post(f"/api/worker/runs/{run_id}/events", json={"events": events})

    def submit(self, run_id, payload) -> dict[str, Any]:
        return self._c.post(f"/api/worker/runs/{run_id}/submit", json=payload).json()


def test_worker_lands_a_task_via_manager(tmp_path: Path, monkeypatch) -> None:
    workspace = _seed(tmp_path, {"10.do": "---\nmodel: auto\n---\nDo the thing."})
    repo_root = workspace / "longitude"  # the target repo bound to the main queue
    monkeypatch.setattr(backends_mod, "require_backend", lambda name: _CommittingBackend())

    with TestClient(create_app(workspace, store=SqliteStore())) as tc:
        cfg = WorkerConfig(
            workspace=workspace, worker_id="w1",
            manager_url="http://test",
        )
        local = LocalStore(workspace)
        loop = WorkerLoop(cfg, _LoopClient(tc), local)
        loop.checkin()

        did = loop.run_once()
        assert did is True
        # Phase 7: the submit queues the land on the manager's repo executor
        # and returns; drain before asserting the landed state.
        tc.portal.call(tc.app.state.drain_git_jobs)

        # The task landed on the TARGET repo's main (the generated file is now
        # committed there, not in the workspace or the content store).
        log = subprocess.run(
            ["git", "log", "--oneline"], cwd=repo_root, capture_output=True, text=True
        ).stdout
        assert "task: " in log
        assert (repo_root / "GENERATED.txt").exists()

        # The run is recorded completed with a commit + backend/model captured.
        runs = tc.get("/api/runs").json()
        assert len(runs) == 1
        assert runs[0]["status"] == "completed"
        assert runs[0]["commit_sha"]
        assert runs[0]["backend"] == "claude-code"
        # The run carries the target repo it landed against.
        assert runs[0]["repo"] == "longitude"

        # The per-phase timings (Outcome.timings) rode the submit onto the
        # attempt row: the worker + validate phases were measured (the seeded
        # config's validate is `true`), with total covering the whole execute.
        timings = runs[0]["timings"]
        assert set(timings) >= {"worker", "validate", "total"}
        assert timings["total"] >= timings["worker"] >= 0
        assert timings["validate"] >= 0

        # Local worker history reflects the landed run, same timings split.
        assert local.history()[0]["status"] == "completed"
        assert local.history()[0]["timings"] == timings

        # A second poll finds nothing left to do.
        assert loop.run_once() is False


def test_worker_loop_processes_chained_doc_steps(tmp_path: Path, monkeypatch) -> None:
    """Phase 7: a single ``run_once`` walks the chained doc steps a workflow's
    submit responses hand back (``next_order``) — no re-poll per step."""
    workspace = _seed(tmp_path, {
        "10.wf": "---\nworkflow: plan-review-implement\nmodel: auto\n---\nBuild it.",
    })

    seen_steps: list[str] = []

    class _DocBackend:
        name = "claude-code"
        agentic = True
        tool_capable = True

        def available(self, config=None) -> bool:
            return True

        def run(self, spec, emit_log, should_abort, on_worker_start=None):
            out = None
            for line in spec.prompt.splitlines():
                if line.startswith("The OUTPUT_FILE variable is: "):
                    out = line.split(": ", 1)[1]
            if out is not None:  # a doc step
                Path(out).write_text("# Artifact\nbody.\n")
            else:  # a code step: leave a landable commit in the worktree
                wt = Path(spec.cwd)
                (wt / "GENERATED.txt").write_text("done\n")
                subprocess.run(["git", "add", "-A"], cwd=wt, check=True, capture_output=True)
                subprocess.run(
                    ["git", "commit", "-m", "impl"], cwd=wt, check=True, capture_output=True,
                )
            return WorkerResult(returncode=0, turns=1)

    monkeypatch.setattr(backends_mod, "require_backend", lambda p: _DocBackend())

    with TestClient(create_app(workspace, store=SqliteStore())) as tc:
        cfg = WorkerConfig(
            workspace=workspace, worker_id="w1", manager_url="http://test",
            models=["claude-code/claude-sonnet-4-6"],
        )
        local = LocalStore(workspace)

        class _RecordingClient(_LoopClient):
            def submit(self, run_id, payload):
                resp = super().submit(run_id, payload)
                # The submit response's workflow_step is the next step the
                # cursor advanced to (review → revise → implement).
                seen_steps.append(resp.get("workflow_step") or "")
                return resp

        loop = WorkerLoop(cfg, _RecordingClient(tc), local)
        loop.checkin()

        # One run_once walks plan → review → revise (chained doc steps) and on
        # into the implement code step (a doc step may chain to a code order);
        # the code step lands async and does not chain further.
        did = loop.run_once()
        assert did is True
        tc.portal.call(tc.app.state.drain_git_jobs)
        # Four steps executed+submitted in a single run_once (3 doc + 1 code).
        assert len(local.history()) == 4
        # The doc submits advanced the cursor; the final code submit queued.
        assert seen_steps == ["review", "revise", "implement", ""]


# --------------------------------------------------------------------------- #
# Dispatch by provider
# --------------------------------------------------------------------------- #


def test_execute_dispatches_by_model_provider(tmp_path: Path, monkeypatch) -> None:
    """A qualified model routes to that provider's backend; outcome.backend == provider."""
    workspace = build_workspace(tmp_path, tasks={"00.demo": "Do a thing."})
    seen: dict[str, Any] = {}

    class _FakeBackend:
        name = "ollama-cloud"
        agentic = False

        def available(self, config=None) -> bool:
            return True

        def run(self, spec, emit_log, should_abort, on_worker_start=None):
            seen["model"] = spec.model
            seen["timeout"] = spec.timeout
            emit_log("ok\n")
            return WorkerResult(returncode=0, turns=1)

    monkeypatch.setattr(backends_mod, "require_backend", lambda p: _FakeBackend())
    cfg = WorkerConfig(
        workspace=workspace, worker_id="w", manager_url="http://x",
        models=["ollama-cloud/gpt-oss:120b"], model_timeout_seconds=42.0,
    )
    order = {
        "task": "00.demo", "repo": "longitude", "queue": "main",
        "body": "Do a thing.", "base_ref": "HEAD",
        "config": {"model": "ollama-cloud/gpt-oss:120b", "validate": ""},
    }
    outcome = execute_work_order(cfg, order, on_phase=lambda _p: None, on_log=lambda _l: None)
    assert seen["model"] == "gpt-oss:120b"      # bare model handed to the backend
    assert seen["timeout"] == 42.0
    assert outcome.backend == "ollama-cloud"     # provider recorded on the outcome
    assert outcome.model == "ollama-cloud/gpt-oss:120b"


def test_execute_passes_through_cache_splits_and_usage_payload(
    tmp_path: Path, monkeypatch
) -> None:
    """The tele dict execute_work_order builds carries the WorkerResult's
    cache-split + raw usage fields through to the Outcome (token-usage-
    granularity plan, wire plumbing)."""
    workspace = build_workspace(tmp_path, tasks={"00.demo": "Do a thing."})
    usage_payload = {"input_tokens": 1000, "cache_read_input_tokens": 300}

    class _FakeBackend:
        name = "nightshift"
        agentic = True

        def available(self, config=None) -> bool:
            return True

        def run(self, spec, emit_log, should_abort, on_worker_start=None):
            return WorkerResult(
                returncode=0, turns=2, input_tokens=1000, output_tokens=50,
                cache_read_input_tokens=300, cache_creation_input_tokens=0,
                usage=usage_payload,
            )

    monkeypatch.setattr(backends_mod, "require_backend", lambda p: _FakeBackend())
    cfg = WorkerConfig(
        workspace=workspace, worker_id="w", manager_url="http://x",
        models=["nightshift/anthropic/claude-sonnet-4-6"],
    )
    order = {
        "task": "00.demo", "repo": "longitude", "queue": "main",
        "body": "Do a thing.", "base_ref": "HEAD",
        "config": {"model": "nightshift/anthropic/claude-sonnet-4-6", "validate": ""},
    }
    outcome = execute_work_order(cfg, order, on_phase=lambda _p: None, on_log=lambda _l: None)
    assert outcome.cache_read_input_tokens == 300
    assert outcome.cache_creation_input_tokens == 0
    assert outcome.usage == usage_payload


# --------------------------------------------------------------------------- #
# Worker-local two-failure backoff
# --------------------------------------------------------------------------- #


def test_worker_backs_off_a_queue_after_two_consecutive_failures(tmp_path: Path) -> None:
    root = _seed(tmp_path, {})
    cfg = load_worker_config(root)
    loop = WorkerLoop(cfg, None, LocalStore(root))
    loop._note_submit_outcome("main", "error")
    assert loop._backoff_queues == set()
    loop._note_submit_outcome("main", "error")
    assert loop._backoff_queues == {"main"}


def test_success_resets_the_backoff_counter(tmp_path: Path) -> None:
    root = _seed(tmp_path, {})
    cfg = load_worker_config(root)
    loop = WorkerLoop(cfg, None, LocalStore(root))
    loop._note_submit_outcome("main", "error")
    loop._note_submit_outcome("main", "completed")
    loop._note_submit_outcome("main", "error")
    assert loop._backoff_queues == set()


def test_backoff_clears_when_queue_absent_from_pauses(tmp_path: Path) -> None:
    root = _seed(tmp_path, {})
    cfg = load_worker_config(root)
    loop = WorkerLoop(cfg, None, LocalStore(root))
    loop._backoff_queues = {"main"}
    loop._sync_backoff_with_manager({})
    assert loop._backoff_queues == set()


# --------------------------------------------------------------------------- #
# Workflow doc steps (spec §7.1)
# --------------------------------------------------------------------------- #


def _doc_order(model: str = "claude-code/claude-sonnet-4-6") -> dict[str, Any]:
    return {
        "task": "10.wf", "repo": "longitude", "queue": "main",
        "body": "Do the thing.", "base_ref": "HEAD",
        "config": {
            "model": model, "validate": "",
            "workflow": {
                "name": "plan-review-implement", "step": "plan", "kind": "doc",
                "prompt": "workflow-plan.md", "output": "plan",
                "artifacts": {}, "signals": ["plan-trivial"],
            },
        },
    }


def _worktree_gone(workspace: Path) -> bool:
    from nightshift.git.worktrees import worktree_dir

    return not worktree_dir(workspace, "longitude", "10.wf", None).exists()


def test_doc_step_writes_document_and_tears_down(tmp_path: Path, monkeypatch) -> None:
    workspace = build_workspace(tmp_path, tasks={"10.wf": "Do the thing."})

    class _DocBackend:
        name = "claude-code"
        agentic = True
        tool_capable = True

        def available(self, config=None) -> bool:
            return True

        def run(self, spec, emit_log, should_abort, on_worker_start=None):
            # The output file path is injected in the header.
            out = None
            for line in spec.prompt.splitlines():
                if line.startswith("The OUTPUT_FILE variable is: "):
                    out = line.split(": ", 1)[1]
            assert out is not None
            Path(out).write_text("# The Plan\nDo step 1.\n")
            emit_log("NIGHTSHIFT_SIGNAL: plan-trivial\n")
            return WorkerResult(returncode=0, turns=3)

    monkeypatch.setattr(backends_mod, "require_backend", lambda p: _DocBackend())
    cfg = WorkerConfig(
        workspace=workspace, worker_id="w", manager_url="http://x",
        models=["claude-code/claude-sonnet-4-6"],
    )
    outcome = execute_work_order(
        cfg, _doc_order(), on_phase=lambda _p: None, on_log=lambda _l: None,
    )
    assert outcome.status.value == "completed"
    assert outcome.landable is False
    assert outcome.document.startswith("# The Plan")
    assert outcome.signal == "plan-trivial"
    assert "doc step 'plan' produced 'plan'" in outcome.result_line
    assert _worktree_gone(workspace)


def test_doc_step_missing_output_is_worker_error(tmp_path: Path, monkeypatch) -> None:
    workspace = build_workspace(tmp_path, tasks={"10.wf": "Do the thing."})

    class _NoOutputBackend:
        name = "claude-code"
        agentic = True
        tool_capable = True

        def available(self, config=None) -> bool:
            return True

        def run(self, spec, emit_log, should_abort, on_worker_start=None):
            emit_log("did nothing useful\n")
            return WorkerResult(returncode=0, turns=1)

    monkeypatch.setattr(backends_mod, "require_backend", lambda p: _NoOutputBackend())
    cfg = WorkerConfig(
        workspace=workspace, worker_id="w", manager_url="http://x",
        models=["claude-code/claude-sonnet-4-6"],
    )
    outcome = execute_work_order(
        cfg, _doc_order(), on_phase=lambda _p: None, on_log=lambda _l: None,
    )
    assert outcome.status.value == "error"
    assert outcome.failure_kind.value == "worker_error"
    assert "no document" in outcome.failure_reason
    # worktree still torn down even on failure
    assert _worktree_gone(workspace)


def test_doc_step_toolless_backend_fails_before_worktree(tmp_path: Path, monkeypatch) -> None:
    workspace = build_workspace(tmp_path, tasks={"10.wf": "Do the thing."})

    class _ToollessBackend:
        name = "anthropic"
        agentic = False
        tool_capable = False

        def available(self, config=None) -> bool:
            return True

        def run(self, spec, emit_log, should_abort, on_worker_start=None):
            raise AssertionError("must not run a tool-less backend for a doc step")

    monkeypatch.setattr(backends_mod, "require_backend", lambda p: _ToollessBackend())
    cfg = WorkerConfig(
        workspace=workspace, worker_id="w", manager_url="http://x",
        models=["anthropic/claude-sonnet-4-6"],
    )
    outcome = execute_work_order(
        cfg, _doc_order("anthropic/claude-sonnet-4-6"),
        on_phase=lambda _p: None, on_log=lambda _l: None,
    )
    assert outcome.status.value == "error"
    assert outcome.failure_kind.value == "backend_unavailable"
    assert "tool-capable" in outcome.failure_reason
    assert _worktree_gone(workspace)


# --------------------------------------------------------------------------- #
# Session resume (spec §7.5)
# --------------------------------------------------------------------------- #


def test_stream_parser_captures_session_id() -> None:
    from nightshift.backends import AgentStreamParser, WorkerResult

    p = AgentStreamParser()
    p.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-abc"}))
    p.feed(json.dumps({"type": "result", "num_turns": 3, "session_id": "sess-abc"}))
    result = p.apply(WorkerResult(returncode=0))
    assert result.session_id == "sess-abc"


def test_claude_argv_includes_resume() -> None:
    from nightshift.prompts import build_claude_argv

    argv = build_claude_argv("hi", "claude-sonnet-4-6", None, resume="sess-1")
    assert "--resume" in argv and argv[argv.index("--resume") + 1] == "sess-1"
    # Absent by default.
    assert "--resume" not in build_claude_argv("hi", "m", None)


def test_cursor_argv_includes_resume() -> None:
    from nightshift.backends import build_cursor_argv

    argv = build_cursor_argv("hi", "sonnet-4", {"resume_session_id": "sess-2"})
    assert "--resume" in argv and argv[argv.index("--resume") + 1] == "sess-2"
    assert "--resume" not in build_cursor_argv("hi", "sonnet-4", {})


def test_local_store_stats_split_actual_from_notional_spend(tmp_path: Path) -> None:
    """The worker's own rollup applies the same rule as the manager's views: a
    ``subscription`` run's cost is notional list price, everything else — an
    ``api`` stamp or none at all — is actual money. ``unattributed_runs`` counts
    the rows carrying a cost the backend could not attribute, so the operator
    can see how much of "actual" is really just unknown."""
    root = _seed(tmp_path, {})
    local = LocalStore(root)
    for run_id, cost, billing in (
        ("r1", 2.00, "subscription"),
        ("r2", 1.00, "api"),
        ("r3", 4.00, None),          # predates the field / backend can't say
        ("r4", None, None),          # no cost at all: not unattributed spend
    ):
        local.finish({
            "run_id": run_id, "task": run_id, "status": "completed",
            "loc": 1, "cost_usd": cost, "billing": billing,
        })

    stats = local.stats()
    assert stats["total_runs"] == 4
    assert stats["completed"] == 4
    assert round(stats["actual_cost_usd"], 2) == 5.00
    assert round(stats["notional_cost_usd"], 2) == 2.00
    # Only r3: a dollar figure with nothing saying who paid it.
    assert stats["unattributed_runs"] == 1


def test_local_store_session_memory_roundtrip_and_drop(tmp_path: Path) -> None:
    root = _seed(tmp_path, {})
    local = LocalStore(root)
    assert local.session_for("10.x", "planner") is None
    local.remember_session("10.x", "planner", "sess-9")
    local.remember_session("10.y", "planner", "sess-other")
    assert local.session_for("10.x", "planner") == "sess-9"
    # Never across tasks.
    assert local.session_for("10.x", "reviewer") is None
    local.drop_sessions("10.x")
    assert local.session_for("10.x", "planner") is None
    assert local.session_for("10.y", "planner") == "sess-other"


# --------------------------------------------------------------------------
# Poll-loop supervision. Observed live (2026-09-01): the loop runs on a daemon
# thread nothing supervises, so one un-retried failure -- a check-in racing a
# manager restart by five seconds -- killed the thread while uvicorn kept
# serving the worker UI. The worker looked healthy and never polled again.
# --------------------------------------------------------------------------

import threading
import time as _time

import nightshift.worker.loop as loop_mod


class _FlakyClient:
    """check-in fails ``failures`` times then succeeds; poll hands out nothing."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.checkins = 0
        self.polls = 0

    def checkin(self, worker_id, *, backend, queues, priorities,
                models=None, mcps=None, meta=None, lane=None):
        self.checkins += 1
        if self.checkins <= self.failures:
            raise ConnectionError("manager not accepting connections yet")
        return {"cadences": {"poll_seconds": 0.01, "heartbeat_seconds": 0.01}}

    def poll(self, worker_id, **kw):
        self.polls += 1
        return {}

    def heartbeat(self, worker_id, **kw):
        return None


def _run_loop(tmp_path, monkeypatch, client):
    monkeypatch.setattr(loop_mod, "_LOOP_BACKOFF_START", 0.01)
    monkeypatch.setattr(loop_mod, "_LOOP_BACKOFF_CAP", 0.02)
    cfg = WorkerConfig(workspace=tmp_path, worker_id="w1", manager_url="http://test")
    loop = WorkerLoop(cfg, client, LocalStore(tmp_path))
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    return loop, thread


def _wait_for(cond, timeout=5.0):
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if cond():
            return True
        _time.sleep(0.005)
    return False


def test_loop_survives_a_failed_checkin_and_recovers(tmp_path, monkeypatch):
    client = _FlakyClient(failures=2)
    loop, thread = _run_loop(tmp_path, monkeypatch, client)
    try:
        assert _wait_for(lambda: client.polls >= 1), (
            "the loop must retry check-in and reach polling, not die"
        )
        assert client.checkins >= 3  # two failures + the success
        health = loop.loop_health()
        assert health["checked_in"] is True
        assert health["consecutive_errors"] == 0
        assert "ConnectionError" in (health["last_error"] or "")
    finally:
        loop.stop()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_loop_reports_ill_health_while_stuck(tmp_path, monkeypatch):
    client = _FlakyClient(failures=10**9)
    loop, thread = _run_loop(tmp_path, monkeypatch, client)
    try:
        assert _wait_for(lambda: loop.consecutive_errors >= 2)
        health = loop.loop_health()
        assert health["checked_in"] is False
        assert "manager not accepting connections" in health["last_error"]
        assert health["last_error_at"] is not None
        assert thread.is_alive(), "retrying, not dead"
    finally:
        loop.stop()
        thread.join(timeout=5)
    assert not thread.is_alive()
