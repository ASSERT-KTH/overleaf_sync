"""Live check: a file created while overleaf_sync.py runs reaches Overleaf and joins OT.

Run from this folder, on a host with an Overleaf cookie: python3 probe_new_files.py
Creates a throwaway project, syncs it into ./probe-<ts>/ (log ./probe-<ts>.log),
and moves the project to the Overleaf trash at the end.
Prints PASS/FAIL lines; exit 0 iff all pass.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from overleaf_cli import OverleafSession  # noqa: E402
from overleaf_remote import Overleaf  # noqa: E402
from overleaf_sync import (TrackingSocketIOClient, collect_project_files,  # noqa: E402
                           read_cookie_file)

ok = True


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok
    ok &= cond
    print(f"{'PASS' if cond else 'FAIL'} {name} {detail}", flush=True)


def wait(pred, secs: float) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.5)
    return pred()


def client(pid: str) -> TrackingSocketIOClient:
    session = OverleafSession(read_cookie_file())
    session.get_project_bootstrap(pid)
    ws = TrackingSocketIOClient(session, pid)
    ws.connect()
    ws.run_forever()
    return ws


def remote_docs(pid: str) -> dict[str, str]:
    ws = client(pid)
    try:
        files = collect_project_files(ws.join_project())
        return {p: "\n".join(ws.join_doc(f["id"])[0]) for p, f in files.items()}
    finally:
        ws.disconnect()


ts = time.strftime("%Y%m%d-%H%M%S")
api = Overleaf()
pid = api.new_project(f"sync-probe-{ts}")
print(f"project {pid}", flush=True)
check("project seeded with main.tex", "main.tex" in remote_docs(pid))  # the sync needs one doc to start

out = Path(f"probe-{ts}")
log = open(f"probe-{ts}.log", "w")
proc = subprocess.Popen([sys.executable, "-u", "overleaf_sync.py", pid, "--output-dir", str(out)],
                        stdout=log, stderr=subprocess.STDOUT)
try:
    logtext = lambda: Path(log.name).read_text()  # noqa: E731
    check("sync started", wait(lambda: "Bidirectional sync active" in logtext(), 60))
    time.sleep(4)  # past the post-connect settle delay

    (out / "sync-probe.tex").write_text(f"probe {ts}\n", encoding="utf-8")
    (out / "gen" / "deep").mkdir(parents=True)
    (out / "gen" / "deep" / "nested.tex").write_text(f"nested {ts}\n", encoding="utf-8")
    (out / "scratch.tex~").write_text("editor backup\n", encoding="utf-8")
    check("new files pushed", wait(lambda: logtext().count("local→overleaf") >= 2, 30))
    docs = remote_docs(pid)
    check("root file on Overleaf", docs.get("sync-probe.tex") == f"probe {ts}\n", repr(docs.get("sync-probe.tex")))
    check("nested file on Overleaf", docs.get("gen/deep/nested.tex") == f"nested {ts}\n",
          repr(docs.get("gen/deep/nested.tex")))
    check("editor backup not on Overleaf", "scratch.tex~" not in docs, str(sorted(docs)))

    # A coauthor's OT edit on the new doc reaches the local file: the doc is joined live.
    ws = client(pid)
    files = collect_project_files(ws.join_project())
    doc_id = files["sync-probe.tex"]["id"]
    _, v = ws.join_doc(doc_id)
    check("remote OT edit accepted", ws._base.apply_insert(doc_id, 0, "remote ", v))
    ws.disconnect()
    check("remote OT edit reaches local file",
          wait(lambda: (out / "sync-probe.tex").read_text(encoding="utf-8") == f"remote probe {ts}\n", 20),
          repr((out / "sync-probe.tex").read_text(encoding="utf-8")))

    # A later local edit of the new doc is pushed like any other.
    (out / "sync-probe.tex").write_text(f"remote probe {ts}\nlocal line\n", encoding="utf-8")
    time.sleep(5)
    check("later local edit on Overleaf",
          remote_docs(pid).get("sync-probe.tex") == f"remote probe {ts}\nlocal line\n")
    check("sync still running, no restart", proc.poll() is None and logtext().count("Bidirectional sync active") == 1)
    check("each doc created once", logtext().count("created overleaf doc") == 2, "")
finally:
    proc.terminate()
    proc.wait(10)
    r = api.http.post(f"https://www.overleaf.com/project/{pid}/trash", timeout=30)
    print(f"trash project {pid}: HTTP {r.status_code}", flush=True)
print("--- sync log ---")
print(Path(log.name).read_text())
sys.exit(0 if ok else 1)
