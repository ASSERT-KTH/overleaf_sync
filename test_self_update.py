"""self_update.sh against a local origin, with fake python, systemctl and notifier."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent / "self_update.sh"


@pytest.fixture
def h(tmp_path):
    return Host(tmp_path)


class Host:
    def __init__(self, tmp: Path):
        self.tmp, self.dev, self.host = tmp, tmp / "dev", tmp / "host"
        self.env = {"HOME": str(tmp), "PATH": f"{tmp}/bin:{os.environ['PATH']}", "OVERLEAF_NOTIFY": str(tmp / "bin/notify"),
                    "SELF_UPDATE_WAIT": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t",
                    "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.git(tmp, "init", "-q", "-b", "main", str(self.dev))
        (self.dev / "self_update.sh").write_bytes(SCRIPT.read_bytes())
        (self.dev / "self_update.sh").chmod(0o755)
        (self.dev / ".gitignore").write_text(".venv/\n*.log\n")
        self.push("v1")
        self.git(tmp, "clone", "-q", str(self.dev), str(self.host))
        (self.host / "p1.log").write_text("Bidirectional sync active (before the restart)\n")
        self.script(self.host / ".venv/bin/python", f"pwd >> {tmp}/tested; ! grep -q broken code")
        self.script(tmp / "bin/notify", f'echo "$*" >> {tmp}/mails')
        self.systemctl("Bidirectional sync active")

    def script(self, path: Path, body: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def systemctl(self, after_restart: str) -> None:
        self.script(self.tmp / "bin/systemctl", f"""case "$2" in
list-units) echo "overleaf-sync@p1.service loaded active running x";;
restart) echo "$3" >> {self.tmp}/restarts; echo "{after_restart}" >> {self.host}/p1.log;; esac""")

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=self.env).stdout

    def push(self, code: str) -> None:
        (self.dev / "code").write_text(code)
        self.git(self.dev, "add", "-A")
        self.git(self.dev, "commit", "-qm", code)

    def run(self) -> int:
        self.out = subprocess.run([self.host / "self_update.sh"], env=self.env, capture_output=True, text=True)
        return self.out.returncode

    def lines(self, name: str) -> list[str]:
        f = self.tmp / name
        return f.read_text().splitlines() if f.exists() else []

    @property
    def code(self) -> str:
        return (self.host / "code").read_text()


def test_up_to_date_does_nothing_silently(h):
    assert (h.run(), h.out.stdout + h.out.stderr) == (0, "")
    assert h.lines("restarts") == h.lines("tested") == h.lines("mails") == []


def test_tested_version_is_installed_and_the_sync_restarted(h):
    h.push("v2")
    assert (h.run(), h.out.stdout + h.out.stderr, h.code) == (0, "", "v2")
    assert h.lines("restarts") == ["overleaf-sync@p1.service"]
    assert h.lines("tested")[0] != str(h.host)  # tested aside, before being installed
    assert h.git(h.host, "worktree", "list").count("\n") == 1
    assert h.run() == 0 and len(h.lines("restarts")) == 1


def test_failing_version_is_refused_and_reported_once(h):
    h.push("broken")
    assert [h.run(), h.run(), h.code, h.lines("restarts")] == [1, 1, "v1", []]
    assert len([m for m in h.lines("mails") if "its tests fail" in m]) == 1
    assert h.git(h.host, "worktree", "list").count("\n") == 1
    h.push("v3")  # the fix goes through
    assert (h.run(), h.code) == (0, "v3")


def test_local_changes_are_never_overwritten(h):
    h.push("v2")
    (h.host / "code").write_text("edited here")
    assert (h.run(), h.code, h.lines("restarts")) == (1, "edited here", [])
    assert "changed locally" in h.lines("mails")[0]


def test_local_commits_are_never_dropped(h):
    h.push("v2")
    h.git(h.host, "commit", "-q", "--allow-empty", "-m", "local")
    assert (h.run(), h.code) == (1, "v1")
    assert "not on origin/main" in h.lines("mails")[0]


@pytest.mark.parametrize("log, rc", [("Error: crashed", 1), ("Overleaf session dead, waiting", 0)])
def test_a_sync_that_does_not_come_back_is_reported(h, log, rc):
    h.systemctl(log)
    h.push("v2")
    assert h.run() == rc
    assert len(h.lines("mails")) == rc


def test_unreachable_origin_changes_nothing(h):
    h.git(h.host, "remote", "set-url", "origin", str(h.tmp / "gone"))
    assert (h.run(), h.code, h.lines("mails")) == (1, "v1", [])
