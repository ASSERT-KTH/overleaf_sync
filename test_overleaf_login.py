"""overleaf_login.py with a fake Firefox that writes a cookie jar, as the real one does."""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import time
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
        rc = overleaf_login.main(["--host", "h", "--firefox", str(fake), "--timeout", timeout,
                                  "--firefox-profile", str(tmp_path / "none")])
        assert list((tmp_path / "t").iterdir()) == []  # the profile never outlives the run
        return rc, stored
    return run


COLUMNS = "origin TEXT, guid TEXT, secFields TEXT"


@pytest.fixture
def my_profile(tmp_path):
    """A Firefox profile with saved logins of two sites, in both of Firefox's tables."""
    p = tmp_path / "mine"
    p.mkdir()
    db = sqlite3.connect(p / "logins.db")
    db.executescript(f"""CREATE TABLE loginsL ({COLUMNS}, is_deleted INT DEFAULT 0);
        CREATE TABLE loginsM ({COLUMNS}, is_overridden INT DEFAULT 0);
        CREATE TABLE breachesL (encryptedPassword TEXT); CREATE TABLE loginsSyncMeta (key TEXT, value);""")
    for table in ("loginsL", "loginsM"):
        db.executemany(f"INSERT INTO {table} (origin, guid, secFields) VALUES (?, ?, ?)", [
            ("https://www.overleaf.com", "g1", "OVERLEAF-CIPHERTEXT"),
            ("https://bank.example", "g2", "BANK-CIPHERTEXT")])
    db.execute("INSERT INTO breachesL VALUES ('BREACH-CIPHERTEXT')")
    db.commit()
    db.close()
    (p / "key4.db").write_bytes(b"key")
    return p


def test_saved_overleaf_login_is_available_and_no_other(my_profile, tmp_path):
    new = tmp_path / "new"
    new.mkdir()
    before = (my_profile / "logins.db").read_bytes()
    assert overleaf_login.copy_saved_login(my_profile, new) == 1
    data = (new / "logins.db").read_bytes()
    assert b"OVERLEAF-CIPHERTEXT" in data
    for other in (b"BANK", b"bank.example", b"BREACH"):
        assert other not in data
    assert (new / "key4.db").read_bytes() == b"key"
    assert (my_profile / "logins.db").read_bytes() == before


def test_profiles_are_tried_most_recently_used_first(tmp_path):
    for name, age in (("esr", 300), ("mine", 0), ("test", 100)):
        (tmp_path / name).mkdir()
        jar = tmp_path / name / "cookies.sqlite"
        jar.touch()
        os.utime(jar, (time.time() - age,) * 2)
    (tmp_path / "Crash Reports").mkdir()
    assert [p.name for p in overleaf_login.firefox_profiles(tmp_path)] == ["mine", "test", "esr"]


def test_no_saved_login_copies_nothing_and_warns(login, tmp_path, capsys):
    assert overleaf_login.copy_saved_login(tmp_path, tmp_path) == 0
    assert not (tmp_path / "key4.db").exists()
    login(["user"], 5)
    assert "no saved Overleaf login" in capsys.readouterr().err


def test_kill_closes_the_browser_and_deletes_the_profile(tmp_path, my_profile):
    fake = tmp_path / "firefox"
    fake.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\nexec sleep 60\n")
    fake.chmod(0o755)
    (tmp_path / "t").mkdir()
    p = subprocess.Popen([sys.executable, overleaf_login.__file__, "--firefox", str(fake),
                          "--firefox-profile", str(my_profile)], env={"TMPDIR": str(tmp_path / "t"), "PATH": "/usr/bin:/bin"})
    deadline = time.monotonic() + 10
    while not (tmp_path / "pid").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    p.send_signal(signal.SIGTERM)
    assert p.wait(10) == 1
    assert list((tmp_path / "t").iterdir()) == []
    assert not Path(f"/proc/{(tmp_path / 'pid').read_text().strip()}").exists()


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
