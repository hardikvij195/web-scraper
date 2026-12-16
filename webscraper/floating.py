"""W220 (CRM T1826 / T1843): starts the floating stop / start button with the agent and says whether it is on
the screen. Windows = scripts/floating-control/FloatingControl.exe (run from a copy in data/), macOS =
scripts/floating-control/floating_mac.py (PyObjC). Both write data/floating-control.status.json, which the
self-check sends to the CRM. `ensure()` never raises and never blocks the agent."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from webscraper.config import ROOT

log = logging.getLogger("webscraper.floating")

SRC = ROOT / "scripts" / "floating-control"
DATA = ROOT / "data"
STATUS_FILE = DATA / "floating-control.status.json"
RUN_FILE = DATA / "floating-control.run.json"                     # macOS: {pid, sha} of the running button
EXE = "FloatingControl.exe"
NO_WINDOW = 0x08000000                                            # CREATE_NO_WINDOW


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _win_running() -> bool:
    r = subprocess.run(["tasklist", "/fi", f"imagename eq {EXE}", "/nh"], capture_output=True, text=True,
                       timeout=20, creationflags=NO_WINDOW)
    return EXE.lower() in (r.stdout or "").lower()


def _ensure_windows() -> str:
    src, dst = SRC / EXE, DATA / EXE
    if not dst.exists() or _sha(src) != _sha(dst):
        # run-agent-loop.bat does this too, but only once per login: an update without a login needs it here
        subprocess.run(["taskkill", "/f", "/im", EXE], capture_output=True, timeout=20, creationflags=NO_WINDOW)
        time.sleep(1.0)
        shutil.copyfile(src, dst)
    elif _win_running():
        return "already running"
    subprocess.Popen([str(dst)], cwd=str(DATA), close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=0x00000008 | 0x00000200)       # DETACHED_PROCESS | NEW_PROCESS_GROUP
    return "started"


def _mac_pid() -> tuple[int, str]:
    """(pid, sha) of the live button, (0, "") when none. The command line is checked: pids are reused."""
    try:
        d = json.loads(RUN_FILE.read_text(encoding="utf-8"))
        pid = int(d["pid"])
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=10)
        return (pid, str(d.get("sha") or "")) if "floating_mac.py" in out.stdout else (0, "")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return 0, ""


def _ensure_mac() -> str:
    src = SRC / "floating_mac.py"
    sha = _sha(src)
    pid, running_sha = _mac_pid()
    if pid and running_sha == sha:
        return "already running"
    if pid:
        os.kill(pid, 15)
        time.sleep(1.5)
    # A session of its own: launchd ends the supervisor's process group when the supervisor stops.
    with open(DATA / "floating-control.log", "a", encoding="utf-8") as out:
        p = subprocess.Popen([sys.executable, str(src), "--root", str(ROOT)], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                             stdout=out, stderr=out, start_new_session=True)
    RUN_FILE.write_text(json.dumps({"pid": p.pid, "sha": sha}), encoding="utf-8")
    return "started"


def ensure() -> None:
    if os.getenv("FLOATING_BUTTON", "1").strip() == "0":
        return
    try:
        DATA.mkdir(exist_ok=True)
        if sys.platform == "win32":
            log.info("floating button: %s", _ensure_windows())
        elif sys.platform == "darwin":
            log.info("floating button: %s", _ensure_mac())
    except Exception as e:                                        # noqa: BLE001 - never the agent's problem
        log.warning("floating button could not be started: %s", e)


def _last_log_line() -> str:
    try:
        lines = (DATA / "floating-control.log").read_text(encoding="utf-8", errors="replace").strip().splitlines()
        return lines[-1][:160] if lines else ""
    except OSError:
        return ""


def status(now: float | None = None) -> tuple[bool, str]:
    """(on the screen?, one line) from the button's own report, for the self-check."""
    if sys.platform not in ("win32", "darwin"):
        return True, "n/a"
    try:
        d = json.loads(STATUS_FILE.read_text(encoding="utf-8-sig"))
        age = int((now or time.time()) - float(d["ts"]))
    except (OSError, ValueError, KeyError, TypeError):
        return False, f"floating button has not reported yet; log: {_last_log_line() or 'empty'}"
    if age > 120:
        return False, f"floating button not running (last seen {age // 60} min ago); log: {_last_log_line()}"
    seen = "on screen" if d.get("visible") else "running but hidden"
    return bool(d.get("visible")), (f"floating button v{d.get('version')} {seen} at {d.get('x')},{d.get('y')}, "
                                    f"shows {d.get('state')}")
