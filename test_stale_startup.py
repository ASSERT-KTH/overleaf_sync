"""
A sync started on an old local folder must not undo newer Overleaf content.

Real incident (2026-12-22): a folder last synced in July was synced again; its
stale files replaced five months of coauthors' work and a file they had
renamed was created again.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

import overleaf_sync
from overleaf_sync import OverleafListener, OverleafSync, merge3

BASE = "Intro.\n\nMethod.\n\nEnd.\n"
SERVER = "Intro by Julien.\n\nMethod.\n\nEnd.\n"
LOCAL = "Intro.\n\nMethod.\n\nEnd, edited offline.\n"
BOTH = "Intro by Julien.\n\nMethod.\n\nEnd, edited offline.\n"


class Overleaf:
    """A project that outlives the syncs connected to it."""

    def __init__(self, **docs: str):
        self.docs = {f"{name}.tex": text for name, text in docs.items()}
        self.created: list[str] = []
        self.join_fails = False


class FakeWS:
    def __init__(self, server: Overleaf):
        self.server = server
        self.connected = True

    def on(self, event, handler): pass
    def connect(self): pass
    def run_forever(self): pass
    def leave_doc(self, doc_id): pass
    def is_connected(self): return self.connected
    def disconnect(self): self.connected = False

    def join_project(self):
        docs = [{"_id": f"id-{p}", "name": p} for p in self.server.docs]
        return {"_public_id": "P.me", "rootFolder": [{"_id": "root", "docs": docs, "folders": []}]}

    def join_doc(self, doc_id):
        if self.server.join_fails:
            raise RuntimeError("joinDoc: no answer")
        return self.server.docs[doc_id.removeprefix("id-")].split("\n"), 1

    def create_doc(self, parent, name):
        self.server.docs[name] = ""
        self.server.created.append(name)
        return {"_id": f"id-{name}"}


@pytest.fixture
def start(tmp_path, monkeypatch):
    """start(server) runs a new sync process up to its first pushes."""
    session = SimpleNamespace(get_project_bootstrap=lambda pid: None)
    monkeypatch.setitem(sys.modules, "overleaf_cli", SimpleNamespace(OverleafSession=lambda cookie: session))

    def _start(server, project="p1", **kw):
        monkeypatch.setattr(overleaf_sync, "TrackingSocketIOClient", lambda s, p: FakeWS(server))
        sync = OverleafSync(project, "cookie", str(tmp_path), **kw)
        sync._connect_and_sync_state(initial=True)
        poll(sync, server)
        return sync
    return _start


def poll(sync, server):
    """What the poll loop does: create new docs, push local changes, get the echo."""
    sync._discover_new_docs()
    sync._discover_new_docs()
    for doc_id, old, new in sync._collect_local_changes():
        server.docs[doc_id.removeprefix("id-")] = new
        sync._docs[doc_id]["content"] = new
        sync._on_ot_update([{"doc": doc_id, "v": 1}])


def saved_copies(tmp_path):
    return [p.read_text() for p in (tmp_path / ".overleaf-sync").glob("saved/*/*.tex")]


# -- a folder synced before: the saved base tells stale from edited ------------

def test_stale_file_is_updated_and_nothing_is_pushed(start, tmp_path):
    server = Overleaf(main=BASE)
    start(server)
    server.docs["main.tex"] = SERVER
    start(server)
    assert server.docs["main.tex"] == (tmp_path / "main.tex").read_text() == SERVER
    assert saved_copies(tmp_path) == []


def test_offline_edit_is_pushed(start, tmp_path):
    server = Overleaf(main=BASE)
    start(server)
    (tmp_path / "main.tex").write_text(LOCAL)
    start(server)
    assert server.docs["main.tex"] == (tmp_path / "main.tex").read_text() == LOCAL


def test_offline_edit_and_coauthor_edit_are_merged(start, tmp_path):
    server = Overleaf(main=BASE)
    start(server)
    (tmp_path / "main.tex").write_text(LOCAL)
    server.docs["main.tex"] = SERVER
    start(server)
    assert server.docs["main.tex"] == (tmp_path / "main.tex").read_text() == BOTH


def test_base_follows_edits_of_a_running_sync(start, tmp_path):
    """Pushed edits and coauthors' ops are part of the base of the next start."""
    server = Overleaf(main=BASE)
    sync = start(server)
    (tmp_path / "main.tex").write_text(LOCAL)
    poll(sync, server)
    sync._on_ot_update([{"doc": "id-main.tex", "v": 2, "op": [{"p": 5, "i": " by Julien"}]}])
    assert (tmp_path / "main.tex").read_text() == BOTH
    server.docs["main.tex"] = "rewritten by a coauthor\n"
    start(server)
    assert server.docs["main.tex"] == (tmp_path / "main.tex").read_text() == "rewritten by a coauthor\n"


def test_unacknowledged_push_is_pushed_again_after_a_restart(start, tmp_path):
    server = Overleaf(main=BASE)
    sync = start(server)
    (tmp_path / "main.tex").write_text(LOCAL)
    ws = sync._ws
    ws.send_event = lambda *a, **k: setattr(ws, "connected", False)
    sync._docs["id-main.tex"]["inflight"] = {"ops": [], "base": BASE, "done": None}
    sync._docs["id-main.tex"]["content"] = LOCAL
    sync._on_ot_update([{"doc": "id-main.tex", "v": 2, "op": [{"p": 5, "i": " by Julien"}]}])
    server.docs["main.tex"] = SERVER
    start(server)
    assert server.docs["main.tex"] == BOTH


@pytest.mark.parametrize("edited", [False, True])
def test_doc_deleted_on_overleaf_is_not_created_again(start, tmp_path, capsys, edited):
    server = Overleaf(main=BASE, old=BASE)
    start(server)
    del server.docs["old.tex"]
    if edited:
        (tmp_path / "old.tex").write_text(LOCAL)
    for _ in range(2):  # still not created by a second restart
        start(server)
        assert server.created == []
    assert (tmp_path / "old.tex").exists()  # the local file is never deleted
    assert "old.tex" in capsys.readouterr().out
    start(server, create_missing=True)  # asked for explicitly
    assert server.docs["old.tex"] == (LOCAL if edited else BASE)


def test_doc_deleted_during_an_outage_is_not_created_again(start, tmp_path):
    server = Overleaf(main=BASE, old=BASE)
    sync = start(server)
    del server.docs["old.tex"]
    sync._connect_and_sync_state(initial=False)
    (tmp_path / "old.tex").write_text(LOCAL)
    poll(sync, server)
    assert list(server.docs) == ["main.tex"]


def test_file_created_offline_is_created_on_overleaf(start, tmp_path):
    server = Overleaf(main=BASE)
    start(server)
    (tmp_path / "new.tex").write_text("new\n")
    start(server)
    assert server.docs["new.tex"] == "new\n"


# -- a folder never synced, or by an older version: no base ---------------------

def test_without_base_the_server_wins_and_the_local_file_is_saved(start, tmp_path, capsys):
    server = Overleaf(main=SERVER)
    (tmp_path / "main.tex").write_text(LOCAL)
    start(server)
    assert server.docs["main.tex"] == (tmp_path / "main.tex").read_text() == SERVER
    assert saved_copies(tmp_path) == [LOCAL]
    assert "main.tex" in capsys.readouterr().out


@pytest.mark.parametrize("tex_only", [False, True])
def test_without_base_files_missing_on_overleaf_are_not_created(start, tmp_path, tex_only):
    server = Overleaf(main=BASE)
    (tmp_path / "main-old.tex").write_text("July\n")
    (tmp_path / "notes.md").write_text("July\n")
    start(server, tex_only=tex_only)
    start(server)
    assert server.created == []
    start(server, create_missing=True)
    assert sorted(server.created) == ["main-old.tex", "notes.md"]
    assert server.docs["main-old.tex"] == "July\n"


def test_base_of_another_project_is_not_used(start, tmp_path):
    start(Overleaf(main=BASE), project="p1")
    other = Overleaf(main=SERVER)
    start(other, project="p2")
    assert other.docs["main.tex"] == SERVER


def test_corrupt_base_counts_as_no_base(start, tmp_path):
    server = Overleaf(main=BASE)
    start(server)
    for f in (tmp_path / ".overleaf-sync" / "p1").glob("*.gz"):
        f.write_bytes(b"\x1f\x8b broken")
    server.docs["main.tex"] = SERVER
    start(server)
    assert server.docs["main.tex"] == SERVER


# -- robustness ------------------------------------------------------------------

def test_failed_join_never_empties_a_file(start, tmp_path):
    server = Overleaf(main=BASE)
    sync = start(server)
    (tmp_path / "main.tex").write_text(LOCAL)
    server.join_fails = True
    with pytest.raises(RuntimeError):
        sync._connect_and_sync_state(initial=False)
    sync._resync_doc("id-main.tex", sync._ws)
    assert not sync._ws.is_connected()  # left to the reconnect
    assert (tmp_path / "main.tex").read_text() == LOCAL


@pytest.mark.parametrize("answer, expected", [
    ([None, [], 0, [], {}], ([], 0)),  # a doc just created (seen live)
    ([None, ["a", "b"], 7, [], {}], (["a", "b"], 7)),
    ([{"message": "doc updater could not load requested ops"}], None),  # deleted doc (seen live)
    (None, None),  # timeout
])
def test_join_doc_tells_an_empty_doc_from_a_failure(monkeypatch, answer, expected):
    monkeypatch.delitem(sys.modules, "overleaf_cli", raising=False)
    import overleaf_cli
    client = object.__new__(overleaf_cli.SocketIOClient)
    client.send_event = lambda name, args, callback: answer and callback(answer)
    monkeypatch.setattr(overleaf_cli.threading, "Event", lambda: SimpleNamespace(set=lambda: None, wait=lambda timeout: None))
    if expected is None:
        with pytest.raises(RuntimeError, match="could not join document d1"):
            client.join_doc("d1")
    else:
        assert client.join_doc("d1") == expected


def test_state_folder_is_never_synced(start, tmp_path):
    server = Overleaf(main=BASE)
    (tmp_path / "main.tex").write_text(LOCAL)
    sync = start(server)
    start(server, create_missing=True)
    assert list(server.docs) == ["main.tex"]
    assert overleaf_sync.excluded_paths(tmp_path, [".overleaf-sync/x.tex"]) == {".overleaf-sync/x.tex"}
    assert (tmp_path / ".overleaf-sync" / ".gitignore").read_text() == "*\n"
    assert sync._local_text_paths() == [tmp_path / "main.tex"]


def test_listen_mode_keeps_the_base_current(start, tmp_path):
    server = Overleaf(main=BASE)
    start(server)
    listener = OverleafListener("p1", "cookie", str(tmp_path))
    listener._docs["id-main.tex"] = {"content": BASE, "version": 1, "path": "main.tex"}
    listener._on_ot_update([{"doc": "id-main.tex", "v": 1, "op": [{"p": 5, "i": " by Julien"}]}])
    server.docs["main.tex"] = "rewritten\n"
    start(server)
    assert server.docs["main.tex"] == "rewritten\n"


def test_merge3_applies_an_edit_present_on_both_sides_once():
    """E.g. the local folder was updated by git pull, or a push whose echo was lost."""
    assert merge3(BASE, SERVER, SERVER) == SERVER
    assert merge3(BASE, SERVER, BOTH) == BOTH
    assert merge3(BASE, BOTH, SERVER) == BOTH
    assert merge3("a b c", "a X c", "a X c") == "a X c"
