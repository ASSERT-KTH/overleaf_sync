"""overleaf_login.py with a fake Firefox that writes a cookie jar, as the real one does."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

import overleaf_login

FAKE = """#!{python}
import pathlib, sqlite3, sys, time
profile = pathlib.Path(sys.argv[sys.argv.index("--profile") + 1])
db = sqlite3.connect(profile / "cookies.sqlite")
db.execute("PRAGMA journal_mode=WAL")
db.execute("CREATE TABLE moz_cookies (name, value, lastAccessed)")
for i, value in enumerate({values}):
    db.execute("DELETE FROM moz_cookies")
    db.execute("INSERT INTO moz_cookies VALUES ('overleaf_session2', ?, ?)", (value, i))
    db.commit()
    time.sleep(0.5)
time.sleep({stay})
"""


@pytest.fixture
def login(tmp_path, monkeypatch):
    monkeypatch.setattr(overleaf_login, "is_logged_in", lambda c: c == "user")
    monkeypatch.setattr(overleaf_login.tempfile, "tempdir", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    wait = overleaf_login.wait_for_login
    monkeypatch.setattr(overleaf_login, "wait_for_login", lambda b, p, t: wait(b, p, t, poll=0.1))
    stored = []
    monkeypatch.setattr(overleaf_login, "store", lambda c, h, d: stored.append((c, h)) or 0)

    def run(values, stay, timeout="5"):
        fake = tmp_path / "firefox"
        fake.write_text(FAKE.format(python=sys.executable, values=values, stay=stay))
        fake.chmod(0o755)
        rc = overleaf_login.main(["--host", "h", "--firefox", str(fake), "--timeout", timeout])
        assert list((tmp_path / "t").iterdir()) == []  # the profile never outlives the run
        return rc, stored
    return run


def test_only_the_logged_in_session_is_stored(login):
    assert login(["anonymous", "user"], 30) == (0, [("user", "h")])


def test_window_closed_without_login(login, capsys):
    assert login(["anonymous"], 0) == (1, [])


def test_timeout(login):
    assert login(["anonymous"], 30, timeout="1") == (1, [])


def test_cookie_goes_through_stdin_not_argv(monkeypatch):
    calls = []
    monkeypatch.setattr(overleaf_login.subprocess, "run",
                        lambda cmd, input, text: calls.append((cmd, input)) or type("R", (), {"returncode": 0}))
    overleaf_login.store("s3cret", "h", "dir")
    overleaf_login.store("s3cret", None, "dir")
    assert all(i == "s3cret" and "s3cret" not in " ".join(c) for c, i in calls) and len(calls) == 2
    assert Path(calls[1][0][1]).name == "overleaf_remote.py"
