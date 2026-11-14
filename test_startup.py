"""Startup must preserve local edits made while the sync was stopped."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from overleaf_sync import OverleafSync


class FakeSession:
    def __init__(self, cookie):
        pass

    def get_project_bootstrap(self, project_id):
        pass


class FakeWS:
    server_content = ""

    def __init__(self, session, project_id):
        pass

    def on(self, event, handler):
        pass

    def connect(self):
        pass

    def run_forever(self):
        pass

    def join_project(self):
        return {
            "_public_id": "P.startup-test",
            "rootFolder": [{
                "docs": [{"_id": "d1", "name": "main.tex"}],
                "folders": [],
            }],
        }

    def join_doc(self, doc_id):
        assert doc_id == "d1"
        return self.server_content.split("\n"), 1

    def is_connected(self):
        return True


def connect(tmp_path, monkeypatch, local: str | None, server: str, initial: bool):
    sync = OverleafSync("project", "cookie", str(tmp_path))
    if local is not None:
        (tmp_path / "main.tex").write_text(local, encoding="utf-8")
    monkeypatch.setitem(sys.modules, "overleaf_cli", SimpleNamespace(OverleafSession=FakeSession))
    monkeypatch.setattr("overleaf_sync.TrackingSocketIOClient", FakeWS)
    monkeypatch.setattr(FakeWS, "server_content", server)
    sync._connect_and_sync_state(initial=initial)
    return sync


@pytest.mark.parametrize("initial", [True, False])
def test_connect_preserves_only_local_edit(tmp_path, monkeypatch, initial):
    sync = connect(tmp_path, monkeypatch, "local edit\n", "remote base\n", initial)
    assert (tmp_path / "main.tex").read_text(encoding="utf-8") == "local edit\n"
    assert sync._docs["d1"]["content"] == "remote base\n"
    assert sync._collect_local_changes() == [("d1", "remote base\n", "local edit\n")]


def test_startup_writes_remote_into_empty_folder(tmp_path, monkeypatch):
    sync = connect(tmp_path, monkeypatch, None, "remote base\n", initial=True)
    assert (tmp_path / "main.tex").read_text(encoding="utf-8") == "remote base\n"
    assert sync._collect_local_changes() == []


def test_startup_keeps_local_file_as_the_base_for_its_first_push(tmp_path, monkeypatch):
    sync = connect(tmp_path, monkeypatch, "local\nbase\n", "base\nremote\n", initial=True)
    assert (tmp_path / "main.tex").read_text(encoding="utf-8") == "local\nbase\n"
    assert sync._docs["d1"]["content"] == "base\nremote\n"
    assert sync._collect_local_changes() == [("d1", "base\nremote\n", "local\nbase\n")]
