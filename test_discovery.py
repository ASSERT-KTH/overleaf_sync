"""A local text file created while the sync runs is created on Overleaf and joined."""

from __future__ import annotations

import sys
import threading
import time
from types import SimpleNamespace

import pytest

from overleaf_sync import OverleafSync


class FakeSession:
    def __init__(self, cookie):
        pass

    def get_project_bootstrap(self, project_id):
        pass


class FakeWS:
    """One Overleaf project: main.tex at the root, an empty folder gen/."""

    def __init__(self, session=None, project_id=None):
        self.created: list[tuple[str, str, str]] = []
        self.joined: list[str] = []
        self.fail_create: Exception | None = None
        self.block_create: threading.Event | None = None
        self.connected = True
        self.root = {
            "_id": "root", "name": "rootFolder",
            "docs": [{"_id": "d1", "name": "main.tex"}],
            "folders": [{"_id": "f-gen", "name": "gen", "docs": [], "folders": []}],
        }

    def on(self, event, handler):
        pass

    def connect(self):
        pass

    def run_forever(self):
        pass

    def join_project(self):
        return {"_public_id": "P.discovery-test", "rootFolder": [self.root]}

    def _folder(self, folder_id, folder=None):
        folder = folder or self.root
        if folder["_id"] == folder_id:
            return folder
        for sub in folder["folders"]:
            found = self._folder(folder_id, sub)
            if found:
                return found
        return None

    def create_folder(self, parent_folder_id, name):
        self.created.append(("folder", parent_folder_id, name))
        folder = {"_id": f"f-{name}", "name": name, "docs": [], "folders": []}
        self._folder(parent_folder_id)["folders"].append(folder)
        return folder

    def create_doc(self, parent_folder_id, name):
        if self.block_create is not None:
            self.block_create.wait(timeout=5)
        if self.fail_create is not None:
            raise self.fail_create
        self.created.append(("doc", parent_folder_id, name))
        doc = {"_id": f"d-{name}", "name": name}
        self._folder(parent_folder_id)["docs"].append(doc)
        return doc

    def join_doc(self, doc_id):
        self.joined.append(doc_id)
        return (["main"] if doc_id == "d1" else [""]), (5 if doc_id == "d1" else 0)

    def is_connected(self):
        return self.connected


@pytest.fixture
def started(tmp_path, monkeypatch):
    """A sync connected to FakeWS, ready to poll, with main.tex in sync."""
    (tmp_path / "main.tex").write_text("main", encoding="utf-8")
    ws = FakeWS()
    monkeypatch.setitem(sys.modules, "overleaf_cli", SimpleNamespace(OverleafSession=FakeSession))
    monkeypatch.setattr("overleaf_sync.TrackingSocketIOClient", lambda session, project_id: ws)
    sync = OverleafSync("project", "cookie", str(tmp_path))
    sync._connect_and_sync_state(initial=True)
    assert ws.created == []
    return sync, ws


def discover(sync):
    """Two scans: a new file is created only once it has survived one scan."""
    return sync._discover_new_docs() + sync._discover_new_docs()


def test_new_root_file_is_created_joined_and_pushed(started, tmp_path):
    sync, ws = started
    (tmp_path / "intro.tex").write_text("intro\n", encoding="utf-8")
    assert discover(sync) == ["intro.tex"]
    assert ws.created == [("doc", "root", "intro.tex")]
    assert ws.joined[-1] == "d-intro.tex"
    assert sync._docs["d-intro.tex"] == {"content": "", "version": 0, "path": "intro.tex"}
    assert sync._collect_local_changes() == [("d-intro.tex", "", "intro\n")]


def test_new_nested_file_creates_missing_folders_once(started, tmp_path):
    sync, ws = started
    (tmp_path / "sections" / "deep").mkdir(parents=True)
    (tmp_path / "sections" / "deep" / "a.tex").write_text("a", encoding="utf-8")
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "stats.tex").write_text("s", encoding="utf-8")
    assert sorted(discover(sync)) == ["gen/stats.tex", "sections/deep/a.tex"]
    (tmp_path / "sections" / "b.tex").write_text("b", encoding="utf-8")
    assert discover(sync) == ["sections/b.tex"]
    assert ws.created == [
        ("doc", "f-gen", "stats.tex"),
        ("folder", "root", "sections"),
        ("folder", "f-sections", "deep"),
        ("doc", "f-deep", "a.tex"),
        ("doc", "f-sections", "b.tex"),
    ]


def test_known_and_already_created_paths_are_never_created_again(started, tmp_path):
    sync, ws = started
    (tmp_path / "intro.tex").write_text("intro\n", encoding="utf-8")
    discover(sync)
    assert discover(sync) == []
    assert ws.created == [("doc", "root", "intro.tex")]


def test_remote_doc_not_joined_is_not_created(tmp_path, monkeypatch):
    """--tex-only leaves remote notes.md alone; a local notes.md is not re-created."""
    ws = FakeWS()
    ws.root["docs"].append({"_id": "d2", "name": "notes.md"})
    monkeypatch.setitem(sys.modules, "overleaf_cli", SimpleNamespace(OverleafSession=FakeSession))
    monkeypatch.setattr("overleaf_sync.TrackingSocketIOClient", lambda session, project_id: ws)
    sync = OverleafSync("project", "cookie", str(tmp_path), tex_only=True)
    sync._connect_and_sync_state(initial=True)
    assert "d2" not in sync._docs
    (tmp_path / "notes.md").write_text("local notes", encoding="utf-8")
    assert discover(sync) == []
    assert ws.created == []


def test_transient_file_is_not_created(started, tmp_path):
    """An editor's temporary file that is gone by the next scan never reaches Overleaf."""
    sync, ws = started
    tmp = tmp_path / "4913"
    tmp.write_text("", encoding="utf-8")
    assert sync._discover_new_docs() == []
    tmp.unlink()
    assert sync._discover_new_docs() == []
    assert ws.created == []


@pytest.mark.parametrize("name", ["main.tex~", "#main.tex#", ".main.tex.swp", "x.aux"])
def test_editor_backups_and_build_outputs_are_not_created(started, tmp_path, name):
    sync, ws = started
    (tmp_path / name).write_text("junk", encoding="utf-8")
    assert discover(sync) == []
    assert ws.created == []


def test_binary_file_is_not_created(started, tmp_path):
    sync, ws = started
    (tmp_path / "fig.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    assert discover(sync) == []
    assert ws.created == []


def test_git_directory_is_not_scanned(started, tmp_path):
    sync, ws = started
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert discover(sync) == []
    assert ws.created == []


def test_symlink_escaping_output_dir_is_skipped_with_one_warning(started, tmp_path, capsys):
    sync, ws = started
    outside = tmp_path.parent / f"{tmp_path.name}-outside.tex"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "link.tex").symlink_to(outside)
    capsys.readouterr()
    assert discover(sync) == []
    assert discover(sync) == []
    assert ws.created == []
    assert capsys.readouterr().out.count("outside the output directory") == 1


def test_failed_creation_is_retried_only_after_a_delay(started, tmp_path, monkeypatch):
    sync, ws = started
    clock = [1000.0]
    monkeypatch.setattr("overleaf_sync._time.monotonic", lambda: clock[0])
    ws.fail_create = RuntimeError("500 Server Error")
    (tmp_path / "intro.tex").write_text("intro\n", encoding="utf-8")
    assert discover(sync) == []
    assert discover(sync) == []
    ws.fail_create = None
    clock[0] += sync.CREATE_RETRY_SECS - 1
    assert discover(sync) == []
    assert ws.created == []
    clock[0] += 2
    assert discover(sync) == ["intro.tex"]
    assert ws.created == [("doc", "root", "intro.tex")]


def test_doc_created_while_connection_drops_is_left_to_reconnect(started, tmp_path):
    sync, ws = started
    real_join = ws.join_doc

    def join_and_drop(doc_id):
        ws.connected = False
        return [], 0

    ws.join_doc = join_and_drop
    (tmp_path / "intro.tex").write_text("intro\n", encoding="utf-8")
    assert discover(sync) == []
    assert "d-intro.tex" not in sync._docs
    # Nothing is created twice once the connection is back.
    ws.join_doc, ws.connected = real_join, True
    assert discover(sync) == []
    assert ws.created == [("doc", "root", "intro.tex")]


def test_no_discovery_while_disconnected(started, tmp_path):
    sync, ws = started
    sync._ws_ready.clear()
    (tmp_path / "intro.tex").write_text("intro\n", encoding="utf-8")
    assert discover(sync) == []
    assert ws.created == []


def test_reconnect_waits_for_running_discovery(started, tmp_path):
    """Discovery and reconnect both create docs: they must never interleave."""
    sync, ws = started
    (tmp_path / "intro.tex").write_text("intro\n", encoding="utf-8")
    sync._discover_new_docs()
    ws.block_create = threading.Event()
    discovery = threading.Thread(target=sync._discover_new_docs)
    discovery.start()
    time.sleep(0.2)  # discovery is now blocked inside create_doc
    joined_before = list(ws.joined)
    reconnect = threading.Thread(target=sync._connect_and_sync_state, kwargs={"initial": False})
    reconnect.start()
    time.sleep(0.2)
    assert ws.joined == joined_before, "reconnect ran while discovery was creating a doc"
    ws.block_create.set()
    discovery.join(5)
    reconnect.join(5)
    assert ws.created == [("doc", "root", "intro.tex")]


def test_watch_loop_discovers_new_files(started, tmp_path, monkeypatch):
    sync, ws = started
    monkeypatch.setattr(sync, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(sync, "DISCOVERY_INTERVAL", 0.01)
    sync._ws_ready_at -= 10  # connection already settled
    pushed = []
    monkeypatch.setattr(sync, "_push_change", lambda doc_id, old, new: pushed.append((doc_id, old, new)))
    (tmp_path / "intro.tex").write_text("intro\n", encoding="utf-8")
    sync._running = True
    watcher = threading.Thread(target=sync._watch_files, daemon=True)
    watcher.start()
    deadline = time.monotonic() + 5
    while not pushed and time.monotonic() < deadline:
        time.sleep(0.01)
    sync._running = False
    watcher.join(5)
    assert ("d-intro.tex", "", "intro\n") in pushed
