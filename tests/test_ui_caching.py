"""The operator UI must never run from a stale browser cache."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from _workspace import build_workspace
from nightshift.manager.app import create_app
from nightshift.manager.store_sqlite import SqliteStore


@pytest.mark.parametrize("path", ["/", "/app.js", "/style.css"])
def test_ui_files_are_revalidated_on_every_load(tmp_path: Path, path: str) -> None:
    app = create_app(build_workspace(tmp_path, tasks={}), store=SqliteStore())
    with TestClient(app) as client:
        first = client.get(path)
        assert first.headers["cache-control"] == "no-cache"
        again = client.get(path, headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304
        assert again.headers["cache-control"] == "no-cache"
