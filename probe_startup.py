"""Live check: restarting overleaf_sync.py on an old folder never undoes Overleaf content.

Run from this folder, on a host with an Overleaf cookie: python3 probe_startup.py
Creates a throwaway project, syncs it into ./probe-startup-<ts>/ (log ./probe-startup-<ts>.log),
and moves the project to the Overleaf trash at the end.
Prints PASS/FAIL lines; exit 0 iff all pass.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from overleaf_cli import OverleafSession  # noqa: E402
from overleaf_remote import Overleaf  # noqa: E402
from overleaf_sync import (TrackingSocketIOClient, collect_project_files,  # noqa: E402
                           load_overleaf_cookie)

BASE = "Intro.\n\nMethod.\n\nEnd.\n"
ok = True


def check(name: str, got, want) -> None:
    global ok
    ok &= got == want
    print(f"PASS {name}" if got == want else f"FAIL {name}: got {got!r}, want {want!r}", flush=True)


class Coauthor:
    """A second client, connected for one `with` block."""

    def __enter__(self):
        session = OverleafSession(load_overleaf_cookie())
        session.get_project_bootstrap(pid)
        self.ws = TrackingSocketIOClient(session, pid)
        self.ws.connect()
        self.ws.run_forever()
        self.files = collect_project_files(self.ws.join_project())
        return self

    def __exit__(self, *exc):
        self.ws.disconnect()

    def read(self, path: str) -> str:
        return "\n".join(self.ws.join_doc(self.files[path]["id"])[0])

    def insert(self, path: str, pos: int, text: str) -> None:
        doc_id = self.files[path]["id"]
        _, v = self.ws.join_doc(doc_id)
        assert self.ws._base.apply_insert(doc_id, pos, text, v)

    def delete(self, path: str) -> None:
        s = self.ws._base.session
        r = s.session.delete(f"https://www.overleaf.com/project/{pid}/doc/{self.files[path]['id']}",
                             headers=s._json_headers())
        r.raise_for_status()


def sync(*args: str, secs: float = 8) -> str:
    """Run the sync until `secs` after it is active (past the 3 s settle delay); return its output."""
    start = log.stat().st_size if log.exists() else 0
    with open(log, "a") as f:
        proc = subprocess.Popen([sys.executable, "-u", "overleaf_sync.py", pid, "--output-dir", str(out), *args],
                                stdout=f, stderr=subprocess.STDOUT)
        try:
            end = time.monotonic() + 40
            while "Bidirectional sync active" not in log.read_text()[start:]:
                if proc.poll() is not None or time.monotonic() > end:
                    raise RuntimeError("sync did not start:\n" + log.read_text()[start:])
                time.sleep(0.3)
            time.sleep(secs)
        finally:
            proc.terminate()
            proc.wait(10)
    return log.read_text()[start:]


ts = time.strftime("%Y%m%d-%H%M%S")
out, log = Path(f"probe-startup-{ts}"), Path(f"probe-startup-{ts}.log")
api = Overleaf()
pid = api.new_project(f"sync-probe-startup-{ts}")
print(f"project {pid}", flush=True)
try:
    # Fill the project from a local folder.
    out.mkdir()
    for name in ("stale", "edited", "both", "gone"):
        (out / f"{name}.tex").write_text(BASE)
    sync("--create-missing", secs=12)
    with Coauthor() as c:
        check("--create-missing fills the project", [c.read(f"{n}.tex") for n in ("stale", "edited", "both", "gone")],
              [BASE] * 4)
        c.insert("stale.tex", 5, " by Julien")
        c.insert("both.tex", 5, " by Julien")
        c.delete("gone.tex")
    for name in ("edited", "both"):
        (out / f"{name}.tex").write_text(BASE.replace("End", "End offline"))
    (out / "new.tex").write_text("new\n")

    sync(secs=10)
    remote = BASE.replace("Intro", "Intro by Julien")
    want = {"stale.tex": remote, "edited.tex": BASE.replace("End", "End offline"),
            "both.tex": remote.replace("End", "End offline"), "new.tex": "new\n"}
    with Coauthor() as c:
        for path, text in want.items():
            check(f"restart: {path} on Overleaf", c.read(path), text)
            check(f"restart: {path} locally", (out / path).read_text(), text)
        check("restart: deleted doc not created again", "gone.tex" in c.files, False)
        check("restart: its local file is kept", (out / "gone.tex").exists(), True)

    # The incident: a folder without record, holding old text and a file Overleaf no longer has.
    shutil.rmtree(out / ".overleaf-sync")
    (out / "stale.tex").write_text(BASE)
    text = sync()
    with Coauthor() as c:
        check("no record: Overleaf keeps the newer text", c.read("stale.tex"), remote)
        check("no record: local file updated", (out / "stale.tex").read_text(), remote)
        check("no record: missing doc not created", "gone.tex" in c.files, False)
    check("no record: local version saved", [p.read_text() for p in out.glob(".overleaf-sync/saved/*/stale.tex")], [BASE])
    check("no record: user warned", text.count("⚠"), 2)
finally:
    r = api.http.post(f"https://www.overleaf.com/project/{pid}/trash", timeout=30)
    print(f"trash project {pid}: HTTP {r.status_code}", flush=True)
print(f"sync log: {log}")
sys.exit(0 if ok else 1)
