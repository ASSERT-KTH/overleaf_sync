"""Reconnects back off, and stop when the Overleaf session is dead.

Real incident (2026-12-22): a logout elsewhere ended the session; the sync
retried every 2 s for hours (9000 requests, half of them answered 429).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import overleaf_remote
import overleaf_sync
from overleaf_sync import OverleafSync, SessionExpired, session_is_dead

HERE = Path(__file__).parent


class HTTPError(Exception):
    def __init__(self, status, **headers):
        super().__init__(f"HTTP {status}")
        self.response = SimpleNamespace(status_code=status, headers=headers)


def http(status, location=""):
    return SimpleNamespace(get=lambda *a, **k: SimpleNamespace(status_code=status, headers={"Location": location}))


@pytest.mark.parametrize("status, location, dead", [
    (302, "/login?", True), (401, "", True),  # seen live, without a valid session
    (200, "", False), (429, "", False), (503, "", False), (403, "", False), (302, "/project", False)])
def test_session_is_dead(status, location, dead):
    assert session_is_dead(http(status, location)) is dead


@pytest.mark.parametrize("project, listing, expected", [
    (403, http(302, "/login?"), SessionExpired), (403, http(200), HTTPError), (429, None, HTTPError)])
def test_403_is_an_expired_session_only_if_the_project_list_agrees(tmp_path, monkeypatch, project, listing, expected):
    def bootstrap(pid):
        raise HTTPError(project)
    session = SimpleNamespace(get_project_bootstrap=bootstrap, session=listing)
    monkeypatch.setitem(sys.modules, "overleaf_cli", SimpleNamespace(OverleafSession=lambda c: session))
    with pytest.raises(expected):
        OverleafSync("p", "c", str(tmp_path))._connect_and_sync_state(initial=True)


@pytest.fixture
def sync(tmp_path, monkeypatch):
    s = OverleafSync("p", "old", str(tmp_path))
    s._running = True
    s.waits = []
    monkeypatch.setattr(overleaf_sync._time, "sleep", s.waits.append)
    return s


def outcomes(sync, *results):
    results = iter(results)

    def connect(initial):
        r = next(results)
        if r is not None:
            raise r
    sync._connect_and_sync_state = connect


def test_wait_doubles_up_to_the_maximum(sync):
    outcomes(sync, *[HTTPError(503)] * 9, None)
    assert sync._reconnect(2.0) == 300
    assert sync.waits == [2, 4, 8, 16, 32, 64, 128, 256, 300, 300]


def test_retry_after_is_obeyed(sync):
    outcomes(sync, HTTPError(429, **{"Retry-After": "90"}), HTTPError(429, **{"Retry-After": "Tue, 22 Dec"}), None)
    sync._reconnect(2.0)
    assert sync.waits == [2, 90, 8]


def test_dead_session_stops_at_once(sync):
    outcomes(sync, SessionExpired("dead"))
    with pytest.raises(SessionExpired):
        sync._reconnect(2.0)
    assert sync.waits == [2]


def test_renewed_cookie_is_picked_up(sync):
    sync._reload_cookie = lambda: "new"
    outcomes(sync, SessionExpired("dead"), None)
    sync._reconnect(2.0)
    assert sync.session_cookie == "new"


@pytest.mark.parametrize("during_startup", [True, False])
def test_run_exits_4_when_the_session_is_dead(sync, capsys, during_startup):
    outcomes(sync, *([] if during_startup else [None]), SessionExpired("dead"))
    sync._watch_files = lambda: None
    with pytest.raises(SystemExit) as exc:
        sync.run()
    assert exc.value.code == 4
    assert "Log in" in capsys.readouterr().err.replace("log in", "Log in")


@pytest.mark.parametrize("age, first_wait", [(1, 4), (100, 2)])
def test_only_a_stable_connection_resets_the_wait(sync, monkeypatch, age, first_wait):
    clock = [1000.0]
    monkeypatch.setattr(overleaf_sync._time, "monotonic", lambda: clock[0])
    up = iter([False, True, False])
    sync._ws = SimpleNamespace(is_connected=lambda: next(up))
    starts = []

    def reconnect(backoff):
        starts.append(backoff)
        if len(starts) == 2:
            sync._running = False
        sync._ws_ready_at = clock[0] - age
        return backoff * 2
    sync._reconnect, sync._watch_files = reconnect, lambda: None
    sync._connect_and_sync_state = lambda initial: None
    sync._disconnect_ws = lambda: None
    sync.run()
    assert starts == [2, first_wait]


# -- the shell wrappers, with a fake python standing in for the sync ------------

@pytest.fixture
def host(tmp_path):
    for name in ("sync_forever.sh", "overleaf_keepalive.sh"):
        (tmp_path / name).write_bytes((HERE / name).read_bytes())
        (tmp_path / name).chmod(0o755)
    py = tmp_path / ".venv/bin/python"
    py.parent.mkdir(parents=True)
    py.write_text(f'#!/bin/sh\necho run >> {tmp_path}/runs\ngrep -q good {tmp_path}/cookie && exit 1\nexit 4\n')
    notify = tmp_path / "notify"
    notify.write_text(f"#!/bin/sh\necho sent >> {tmp_path}/mails\n")
    for f in (py, notify):
        f.chmod(0o755)
    (tmp_path / "cookie").write_text("dead\n")
    env = {**os.environ, "OVERLEAF_COOKIE_FILE": str(tmp_path / "cookie"), "OVERLEAF_NOTIFY": str(notify),
           "SYNC_FOREVER_PAUSE": "0.1"}
    count = lambda name: len((tmp_path / name).read_text().split()) if (tmp_path / name).exists() else 0  # noqa: E731
    return tmp_path, env, count


def test_sync_forever_waits_for_a_new_cookie(host):
    d, env, count = host
    p = subprocess.Popen([d / "sync_forever.sh", "p1"], env=env)
    try:
        time.sleep(1)
        assert count("runs") == 1
        (d / "cookie").write_text("good\n")
        time.sleep(1)
        assert count("runs") >= 3  # restarts as usual after another error
    finally:
        p.kill()
        p.wait()


def test_keepalive_reports_a_dead_cookie_once(host):
    d, env, count = host
    run = lambda: subprocess.run([d / "overleaf_keepalive.sh"], env=env).returncode  # noqa: E731
    assert [run(), run(), count("mails")] == [4, 4, 1]
    (d / "cookie").write_text("dead too\n")
    assert [run(), count("mails")] == [4, 2]


def test_keepalive_falls_back_when_the_host_has_no_email(host):
    d, env, count = host
    notify = d / "notify"
    notify.write_text(f'#!/bin/sh\ncase "$*" in *email*) exit 1;; esac\necho sent >> {d}/mails\n')
    run = lambda: subprocess.run([d / "overleaf_keepalive.sh"], env=env).returncode  # noqa: E731
    assert [run(), run(), count("mails")] == [4, 4, 1]


def test_keepalive_retries_a_report_that_failed(host):
    d, env, count = host
    run = lambda **e: subprocess.run([d / "overleaf_keepalive.sh"], env={**env, **e}).returncode  # noqa: E731
    assert run(OVERLEAF_NOTIFY="/bin/false") == 4
    assert [run(), count("mails")] == [4, 1]


# -- set-cookie ------------------------------------------------------------------

@pytest.mark.parametrize("accepted", [True, False])
def test_set_cookie_stores_only_an_accepted_cookie(tmp_path, monkeypatch, accepted):
    f = tmp_path / "cookie"
    f.write_text("old\n")
    monkeypatch.setenv("OVERLEAF_COOKIE_FILE", str(f))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False, read=lambda: "overleaf_session2=new; Path=/\n"))

    def api():
        assert os.environ["OVERLEAF_COOKIE"] == "new"
        if not accepted:
            raise overleaf_remote.Fail("refused", 4)
    monkeypatch.setattr(overleaf_remote, "Overleaf", api)
    assert overleaf_remote.main(["set-cookie"]) == (0 if accepted else 4)
    assert f.read_text() == ("new\n" if accepted else "old\n")
    assert "OVERLEAF_COOKIE" not in os.environ
