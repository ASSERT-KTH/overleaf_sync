#!/usr/bin/env python3
"""
overleaf_login.py — Give a host an Overleaf session of its own
==============================================================

  overleaf_login.py [--host HOST] [--remote-dir DIR] [--timeout SECS]
                    [--firefox-profile DIR]

Opens Firefox on Overleaf's login page in a throwaway profile that knows your
saved Overleaf login: its (still encrypted) entry and the key store are copied
from your own Firefox profile, no other site's entry is. If your Firefox has a
primary password, the window asks for it. You log in; the window then closes by itself, the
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
import signal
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
    "signon.storage.rust.active": "true",  # read logins.db, not the older logins.json
    "signon.rustMirror.migrationNeeded": "false",
}


def firefox_profiles(root: Path | None = None) -> list[Path]:
    """
    Every Firefox profile, most recently used first.  profiles.ini is no guide:
    it still names the default profile of an install that is long gone.
    """
    root = root or Path.home() / ".mozilla" / "firefox"
    jars = sorted(root.glob("*/cookies.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [jar.parent for jar in jars]


def copy_saved_login(source: Path, profile: Path) -> int:
    """
    Give `profile` the logins that the Firefox profile `source` has saved for
    Overleaf; return how many.  Nothing is decrypted.  Other sites' entries
    are dropped in memory, so they are never written anywhere.
    """
    if not (source / "logins.db").exists() or not (source / "key4.db").exists():
        return 0
    mem = sqlite3.connect(":memory:")
    try:
        live = sqlite3.connect(f"file:{source / 'logins.db'}?mode=ro", uri=True)
        try:
            live.backup(mem)
        finally:
            live.close()
        for table in ("loginsL", "loginsM"):
            mem.execute(f"DELETE FROM {table} WHERE origin NOT IN (?, 'https://overleaf.com')", (URL,))
        for table in ("breachesL", "loginsSyncMeta"):
            mem.execute(f"DELETE FROM {table}")
        mem.commit()
        mem.execute("VACUUM")
        count = mem.execute("SELECT count(*) FROM (SELECT guid FROM loginsL WHERE NOT is_deleted "
                            "UNION SELECT guid FROM loginsM WHERE NOT is_overridden)").fetchone()[0]
        if count:
            out = sqlite3.connect(profile / "logins.db")
            try:
                mem.backup(out)
            finally:
                out.close()
            (profile / "logins.db").chmod(0o600)
            for name in ("key4.db", "cert9.db"):
                if (source / name).exists():
                    shutil.copy2(source / name, profile)
        return count
    finally:
        mem.close()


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
    ap.add_argument("--firefox-profile", type=Path,
                    help="profile that has your saved Overleaf login (default: the most recently used one that has it)")
    a = ap.parse_args(argv)
    sources = [a.firefox_profile] if a.firefox_profile else firefox_profiles()
    # A plain kill must also close the window and delete the profile.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    profile = Path(tempfile.mkdtemp(prefix="overleaf-login-"))
    try:
        (profile / "user.js").write_text("".join(f'user_pref("{k}", {v});\n' for k, v in PREFS.items()))
        for source in sources:
            try:
                if copy_saved_login(source, profile):
                    break
            except (OSError, sqlite3.Error) as e:
                print(f"warning: cannot read the logins of {source}: {e}", file=sys.stderr)
        else:
            print("warning: no saved Overleaf login found in your Firefox: type it in the window", file=sys.stderr)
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
