#!/usr/bin/env python3
"""
overleaf_login.py — Give a host an Overleaf session of its own
==============================================================

  overleaf_login.py [--host HOST] [--remote-dir DIR] [--timeout SECS]

Opens Firefox on Overleaf's login page in a throwaway profile. You log in
(password and CAPTCHA are yours to do); the window then closes by itself, the
new session goes to the cookie file of HOST (default: this machine) through
`overleaf_remote.py set-cookie`, and the profile is deleted. The session is
never logged out and is shared with no browser, so a logout elsewhere does not
end it.

The cookie travels on stdin only and is never printed.

Exit codes: 0 stored, 1 window closed, timeout or HOST refused, 2 usage.
"""
from __future__ import annotations

import argparse
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

URL = "https://www.overleaf.com"
PREFS = {
    "browser.aboutwelcome.enabled": "false",
    "browser.shell.checkDefaultBrowser": "false",
    "datareporting.policy.dataSubmissionPolicyBypassNotification": "true",
    "signon.rememberSignons": "false",  # the profile is deleted afterwards
}


def read_cookie(profile: Path) -> str | None:
    """overleaf_session2 in a running Firefox's profile (read from a copy: the original is locked)."""
    with tempfile.TemporaryDirectory(dir=profile) as tmp:
        for name in ("cookies.sqlite", "cookies.sqlite-wal"):
            if (profile / name).exists():
                shutil.copy2(profile / name, tmp)
        try:
            db = sqlite3.connect(Path(tmp) / "cookies.sqlite")
            try:
                row = db.execute("SELECT value FROM moz_cookies WHERE name = 'overleaf_session2' "
                                 "ORDER BY lastAccessed DESC LIMIT 1").fetchone()
            finally:
                db.close()
        except sqlite3.Error:  # not created yet, or copied mid-write
            return None
    return row[0] if row else None


def is_logged_in(cookie: str) -> bool:
    """Overleaf also gives anonymous visitors a session: only a logged-in one lists projects."""
    import requests

    try:
        r = requests.get(URL + "/project", cookies={"overleaf_session2": cookie},
                         allow_redirects=False, timeout=30)
    except requests.RequestException:
        return False
    return r.status_code == 200


def wait_for_login(browser: subprocess.Popen, profile: Path, timeout: float, poll: float = 5.0) -> str | None:
    end = time.monotonic() + timeout
    while time.monotonic() < end and browser.poll() is None:
        cookie = read_cookie(profile)
        if cookie and is_logged_in(cookie):
            return cookie
        time.sleep(poll)
    return None


def store(cookie: str, host: str | None, remote_dir: str) -> int:
    if host:
        d = shlex.quote(remote_dir)
        cmd = ["ssh", host, f"cd {d} && py=.venv/bin/python; [ -x $py ] || py=python3; "
                            "$py overleaf_remote.py set-cookie"]
    else:
        cmd = [sys.executable, str(Path(__file__).with_name("overleaf_remote.py")), "set-cookie"]
    return subprocess.run(cmd, input=cookie, text=True).returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", help="ssh host that gets the session (default: this machine)")
    ap.add_argument("--remote-dir", default="workspace/prototypes/overleaf-sync",
                    help="folder of overleaf_remote.py on HOST (default: %(default)s)")
    ap.add_argument("--timeout", type=float, default=900, help="seconds to wait for the login (default: %(default)s)")
    ap.add_argument("--firefox", default="firefox", help="Firefox command (default: %(default)s)")
    a = ap.parse_args(argv)
    profile = Path(tempfile.mkdtemp(prefix="overleaf-login-"))
    try:
        (profile / "user.js").write_text("".join(f'user_pref("{k}", {v});\n' for k, v in PREFS.items()))
        browser = subprocess.Popen([a.firefox, "--new-instance", "--profile", str(profile), URL + "/login"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            cookie = wait_for_login(browser, profile, a.timeout)
        finally:
            browser.terminate()
            try:
                browser.wait(20)
            except subprocess.TimeoutExpired:
                browser.kill()
                browser.wait()
        if not cookie:
            print("error: no login before the window closed or the timeout", file=sys.stderr)
            return 1
        return 0 if store(cookie, a.host, a.remote_dir) == 0 else 1
    finally:
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
