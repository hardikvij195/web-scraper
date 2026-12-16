"""Agent mode: mirror cloud jobs into the local pipeline and report back.

Reuses the local Worker (webscraper/server.py) untouched: each cloud job becomes a local
jobs row (phase 'queued', cloud_id set); the Worker thread picks it up exactly as if the
local UI had created it. This loop watches local state and mirrors it up.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
import os
import time
from typing import Any, Callable, NamedTuple

import httpx

from webscraper.config import settings
from datetime import datetime, timezone

from webscraper import eta
from webscraper import remote_access as _remote_access
from webscraper import server as srv
from webscraper.store import Store, now_iso
from webscraper.lanes import STAGE_GATES

log = logging.getLogger("webscraper.agent")


class ProgressReply(NamedTuple):
    """Result of a `progress` ping. W114 (CRM T624): `reassigned` means the CRM refused the
    write because this device is no longer the job's owner (another machine claimed it after
    the 30-min stale-reclaim) -- `agent_device` names the current owner. `bool()` on this
    stays True only for `cancelled`, so existing `if cloud.progress(...):` call sites keep
    their old meaning unchanged."""
    cancelled: bool
    reassigned: bool = False
    agent_device: str | None = None

    def __bool__(self) -> bool:
        return self.cancelled


class Cloud:
    def __init__(self, base: str, token: str):
        self.c = httpx.Client(base_url=base.rstrip("/"), timeout=60,
                              headers={"X-Agent-Token": token, "Content-Type": "application/json"})

    def jobs(self) -> list[dict]:
        r = self.c.get("/api/agent/jobs")
        r.raise_for_status()
        return r.json()

    def claim(self, jid: int) -> dict | None:
        r = self.c.post(f"/api/agent/jobs/{jid}/claim")
        if r.status_code == 409:
            return None
        r.raise_for_status()
        return r.json()

    def progress(self, jid: int, phase: str | None, progress: dict) -> ProgressReply:
        """Cancelled / reassigned (W114, CRM T624) status from the CRM."""
        r = self.c.post(f"/api/agent/jobs/{jid}/progress", json={"phase": phase, "progress": progress})
        r.raise_for_status()
        d = r.json()
        return ProgressReply(bool(d.get("cancelled")), bool(d.get("reassigned")), d.get("agent_device"))

    def done(self, jid: int, status: str, error: str | None = None) -> None:
        self.c.post(f"/api/agent/jobs/{jid}/done", json={"status": status, "error": error}).raise_for_status()

    def sync(self, jid: int, rows: list[dict]) -> dict:
        r = self.c.post("/api/agent/sync", json={"cloud_job_id": jid, "rows": rows})
        r.raise_for_status()
        return r.json()

    def logs(self, jid: int, rows: list[dict]) -> None:
        """Ship job_logs lines up. The SaaS API may not implement this yet — a 404 here is
        expected and handled by the caller, never fatal to the job."""
        self.c.post(f"/api/agent/jobs/{jid}/logs", json={"rows": rows}).raise_for_status()

    def ai_usage(self, jid: int, rows: list[dict]) -> None:
        """Ship one row per LLM call (provider, model, tokens, ok/error) — 2026-09-04.
        Same 'may 404 on an older/different API' contract as logs()."""
        self.c.post(f"/api/agent/jobs/{jid}/ai_usage", json={"rows": rows}).raise_for_status()

    def config(self) -> dict:
        return {}  # SaaS members set AI keys in their cloud Settings tab, not here


def _device_name_path():
    from webscraper.config import ROOT
    return ROOT / "data" / "device_name"


def _inspect_folder(raw: str) -> dict:
    """`verify_folder` (T221): what a path on THIS machine is, before the CRM asks us to
    move there. {'ok': bool, 'path': str, 'text': str} — text is what the card shows."""
    import os
    from pathlib import Path
    from webscraper.config import ROOT
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return {"ok": False, "path": "", "text": "empty path"}
    p = Path(os.path.expandvars(os.path.expanduser(s)))
    try:
        p = p.resolve()
    except OSError:
        p = p.absolute()
    if p == ROOT:
        return {"ok": True, "path": str(p), "text": "this is the current folder — nothing to move"}
    if p.is_file():
        return {"ok": False, "path": str(p), "text": "that is a file, not a folder"}
    if p.is_dir():
        if (p / "webscraper" / "agent.py").exists():
            git = "git checkout" if (p / ".git").exists() else "no .git (updates by re-install only)"
            venv = "venv present" if (p / ".venv").exists() else "no venv yet"
            return {"ok": True, "path": str(p), "text": f"holds the scraper ({git}, {venv}) — the agent will run from here"}
        try:
            empty = not any(p.iterdir())
        except OSError as e:
            return {"ok": False, "path": str(p), "text": f"cannot read it: {e}"}
        if empty:
            return {"ok": True, "path": str(p), "text": "empty folder — the scraper will be cloned into it"}
        return {"ok": False, "path": str(p), "text": "exists, is not empty, and is not the scraper — pick another folder or a new sub-folder"}
    parent = p.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not parent.is_dir():
        return {"ok": False, "path": str(p), "text": f"no such drive/folder: {parent}"}
    if not os.access(parent, os.W_OK):
        return {"ok": False, "path": str(p), "text": f"cannot create it — no write access to {parent}"}
    return {"ok": True, "path": str(p), "text": f"does not exist yet — will be created under {parent}"}


def _relocate(target: str, device: str) -> str:
    """`relocate` (T221): move this agent to `target` by running our own installer with
    -Dir/--dir. The installer pulls-or-clones there, builds the venv, writes .env, re-points
    the autostart (task / launchd) at the new folder and starts it — and kills THIS process
    on the way (step 5), so the caller must command_done BEFORE calling this. data/ (SQLite,
    device_name, WhatsApp profiles) is copied first when the target has none, so linked
    WhatsApp sessions survive the move. The old folder is left in place, untouched."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    from webscraper.config import ROOT
    dst = Path(target)
    dst.mkdir(parents=True, exist_ok=True)
    if (ROOT / "data").is_dir() and not (dst / "data").exists():
        shutil.copytree(ROOT / "data", dst / "data",
                        ignore=shutil.ignore_patterns("*.log", "*.log.*", "relocate.log"))
    token = os.getenv("CRM_AGENT_TOKEN") or ""
    crm_url = os.getenv("VITE_SUPABASE_URL") or ""
    (ROOT / "data").mkdir(exist_ok=True)
    out = open(ROOT / "data" / "relocate.log", "ab")
    if sys.platform == "win32":
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(ROOT / "scripts" / "install-agent.ps1"),
               "-Token", token, "-Device", device, "-Dir", str(dst), "-SkipWaLogin"]
        if crm_url:
            cmd += ["-CrmUrl", crm_url]
        flags = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(cmd, cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT, creationflags=flags)
    else:
        cmd = ["bash", str(ROOT / "scripts" / "install-agent.sh"),
               "--token", token, "--device", device, "--dir", str(dst), "--skip-wa-login"]
        if crm_url:
            cmd += ["--crm-url", crm_url]
        subprocess.Popen(cmd, cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT, start_new_session=True)

    # W50b (2026-08-31): stop the OLD supervisor from resurrecting us mid-move.
    #
    # The caller exits ~2s after this returns, but run-agent-loop restarts the
    # agent 15s later while the installer at `dst` is still building a venv —
    # minutes of work. The old agent therefore came back, kept reporting
    # `root <old folder>`, and the CRM's Folder: line never changed. It looked
    # like a display bug; it was two agents and the old one winning.
    #
    # Reuses the stop sentinel: the loop here exits instead of restarting. Written
    # AFTER the data/ copytree above, so the new folder never inherits it. If the
    # install fails, this machine is left with no agent — deliberately visible as
    # "offline" in the CRM rather than silently running from the wrong folder;
    # running run-agent-loop by hand clears the sentinel and revives it.
    try:
        (ROOT / "data" / "agent.stop").write_text(
            f"relocating to {dst} at " + time.strftime("%Y-%m-%d %H:%M:%S") + "\n",
            encoding="utf-8")
    except OSError:
        pass                                   # best effort; the move still proceeds
    return f"moving to {dst} — installer running there (log: {ROOT / 'data' / 'relocate.log'}); back online in a few minutes"


def _remember_device_name(name: str) -> None:
    """Persist the label so it survives reboots — see _device_name."""
    try:
        p = _device_name_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists() or p.read_text(encoding="utf-8").strip() != name:
            p.write_text(name + "\n", encoding="utf-8")
    except OSError:
        pass


def _device_name() -> str:
    """This machine's label, sent on every CRM call so the job can be pinned to it.

    Order: `data/device_name` (what this machine called itself last time, incl. a rename
    from the CRM) → `LEAD_FINDER_DEVICE` (installer --device) → macOS ComputerName →
    hostname. The winner is written back to `data/device_name` so it never changes again:
    under launchd a Mac's hostname came back as `Unknown_26:e5:…` and then
    `Unknown_ba:67:…` on the next boot, so every restart registered a NEW device and
    orphaned the jobs pinned to the old one (2026-08-26)."""
    import os
    import socket
    import subprocess
    name = ""
    try:
        name = _device_name_path().read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if not name:
        name = (os.getenv("LEAD_FINDER_DEVICE") or "").strip()
    if not name:
        for args in (["scutil", "--get", "ComputerName"], ["scutil", "--get", "LocalHostName"]):
            try:
                out = subprocess.run(args, capture_output=True, text=True, timeout=5).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                out = ""
            if out and not out.startswith("Unknown"):
                name = out
                break
    if not name:
        name = socket.gethostname() or "agent"
    name = name.strip()[:120]
    _remember_device_name(name)
    return name


#: Computed once — the hostname does not change while the agent runs.
DEVICE_NAME = _device_name()
# W181b: exported so `chrome_args.device_name()` (per-device diet flags) never has to import
# this module from inside a Chrome launch — the old import-only path failed silently on MAC.
__import__("os").environ["HVT_AGENT_DEVICE"] = DEVICE_NAME


def _running_git() -> str:
    try:
        from .healthcheck import _git_rev
        return _git_rev()
    except Exception:                                       # noqa: BLE001
        return ""


#: The commit THIS PROCESS was started from (T214). `checks.git` is re-read on every
#: self-check and reflects the checkout on disk — after a `git pull` the two differ until
#: the agent restarts, which is exactly what the CRM's "outdated" badge is about.
RUNNING_GIT = _running_git()


#: T1348-b (CRM 20261022T1500): every lead-finder-agent reply carries `x-lf-cmd` (a CRM command is
#: waiting for this machine), `x-lf-enabled` (its Systems switch) and, on `jobs`, `x-lf-next-poll`
#: (seconds until asking for jobs again: 60 while switched off, 15 when nothing is offered). The agent
#: calls `command` only when flagged (or the hint is stale) and skips `jobs` until the hint is due -
#: a parked machine fell from ~20 calls/min to ~3.5, a busy one from ~24 to ~10. An old edge
#: function sends no headers: the hint never becomes fresh and every call happens as before.
_HINT = {"cmd": False, "cmd_at": 0.0, "enabled": None, "jobs_next_at": 0.0}
HINT_FRESH_SEC = 45.0
JOBS_HINT_MAX_SEC = 120.0


def _read_hints(action, r) -> None:
    try:
        h = r.headers
        if "x-lf-cmd" in h:
            _HINT["cmd"] = h["x-lf-cmd"] == "1"
            _HINT["cmd_at"] = time.monotonic()
            en = h.get("x-lf-enabled")
            was, _HINT["enabled"] = _HINT["enabled"], None if en is None else en == "1"
            if was is not None and was != _HINT["enabled"]:
                _last_pause_refresh[0] = 0.0                      # W220: switched on / off — read the pause now
        if action == "jobs":
            np = float(h.get("x-lf-next-poll") or 0)
            _HINT["jobs_next_at"] = time.monotonic() + min(max(np, 0.0), JOBS_HINT_MAX_SEC)
    except Exception:                                             # noqa: BLE001 - a hint, never fatal
        pass


def _command_hint_says_idle() -> bool:
    """True when a fresh server hint says no command is waiting, so `command` need not be called."""
    return (not _HINT["cmd"]) and time.monotonic() - _HINT["cmd_at"] < HINT_FRESH_SEC


def _jobs_due() -> bool:
    return time.monotonic() >= _HINT["jobs_next_at"]


# -- W209 (T1490 #6): heartbeat independent of the main loop -------------------------------
#: ASUS (#59, 1,610 sites) and DELL went OFFLINE on the CRM on 2026-10-31 while the main loop was
#: busy pulling/rebuilding a big job ("pulled 1054 lead(s) from the CRM"): the only heartbeat was the
#: main loop's own CRM calls, so the CRM's auto-heal unpinned their jobs. A daemon thread now sends
#: a bare `config` call whenever NO thread has reached the CRM for AGENT_HEARTBEAT_SEC (default 45;
#: the CRM writes last_seen_at at most once per 60 s). 0 = off.
_LAST_CRM_OK = [time.monotonic()]
HEARTBEAT_SEC = 45.0
HEARTBEAT_POLL_SEC = 10.0


def _heartbeat_interval() -> float:
    try:
        return float(os.environ.get("AGENT_HEARTBEAT_SEC", str(HEARTBEAT_SEC)) or 0)
    except ValueError:
        return HEARTBEAT_SEC


def _heartbeat_due(now: float, last_ok: float, interval: float) -> bool:
    """Pure decision: ping when nothing reached the CRM for `interval` s (<= 0 disables)."""
    return interval > 0 and now - last_ok >= interval


def _heartbeat_once(cloud, now: float | None = None) -> bool:
    """One side-heartbeat pass; True when a ping was sent. Never raises."""
    now = time.monotonic() if now is None else now
    try:
        if CrmCloud.token_revoked() or not _heartbeat_due(now, _LAST_CRM_OK[0], _heartbeat_interval()):
            return False
        cloud.ping()
        return True
    except Exception as e:                                        # noqa: BLE001
        log.debug("side heartbeat failed: %s", e)
        return False


def _start_heartbeat(cloud) -> threading.Thread:
    def _run() -> None:
        while True:
            time.sleep(HEARTBEAT_POLL_SEC)
            _heartbeat_once(cloud)

    t = threading.Thread(target=_run, name="agent-heartbeat", daemon=True)
    t.start()
    log.info("side heartbeat armed: ping the CRM after %ds without any call", int(_heartbeat_interval()))
    return t


#: W210/T1491: every CRM call — read up to 60 s (a big `results`/`sync` on the Micro DB),
#: but connect / pool waits are short so a half-dead network fails fast.
CRM_HTTP_TIMEOUT = httpx.Timeout(60.0, connect=15.0, pool=20.0)


def crm_payload(action: str, **kw) -> dict:
    # `device` rides on every call: it is both the heartbeat that puts this machine in the
    # CRM's "Run on" list and the key the CRM uses to route a targeted job here.
    return {"action": action, "device": DEVICE_NAME, **kw}


class CrmCloud:
    """Same interface as Cloud, but speaks the CRM Edge Function protocol
    (single POST endpoint, {action: ...} bodies)."""

    def __init__(self, base: str, token: str):
        self.url = base.rstrip("/") + "/lead-finder-agent"
        # W210/T1491: explicit per-phase limits — a dead TCP connect or a pool wait no longer
        # gets the full read allowance.
        self.c = httpx.Client(timeout=CRM_HTTP_TIMEOUT, headers={"X-Agent-Token": token,
                                                   "Content-Type": "application/json"})

    #: W69 — consecutive 401/403 answers from the CRM. A token that has been revoked or
    #: deleted answers this way for ever, and the agent used to keep going: the cloud
    #: calls failed, but the LOCAL worker carried on running its job, opening browsers on
    #: the machine long after the CRM had cut it off ("I revoked the Mac token and it is
    #: still opening websites", 2026-09-08).
    _denied = 0

    def _post(self, payload: dict) -> httpx.Response:
        try:
            r = self.c.post(self.url, json=payload)
        except httpx.HTTPError:
            _loop_wd_answer_failed()                              # W210: alive, CRM unreachable
            raise
        if r.status_code >= 500:
            _loop_wd_answer_failed()                              # W210: 503 from the Micro DB
        if r.status_code in (401, 403):
            CrmCloud._denied += 1
            if CrmCloud._denied == 1 or CrmCloud._denied % 20 == 0:
                log.error("the CRM rejected this agent's token (%s) — it has been revoked or "
                          "deleted. Stopping local work; run the installer again with a new "
                          "token, or delete data/agent.stop and re-register.", r.status_code)
        elif r.status_code < 400:
            CrmCloud._denied = 0
            _LAST_CRM_OK[0] = time.monotonic()                    # W209: any thread, any action
            _read_hints(payload.get("action"), r)
            # W142b (2026-10-05 17:27): every successful CRM call made from the loop's own
            # thread is a heartbeat. `_tick` can legitimately run for many minutes (hydrating
            # a re-queued job with thousands of saved places page by page), and the watchdog
            # saw one "attempt" with no "ok" for 300 s and restarted MI/ASUS/DELL/MAC every
            # 6 min — each restart re-hydrated from scratch. Lane/command threads do NOT
            # stamp it, so a dead main loop with live lanes (the Mac, 15:11) still trips.
            if threading.current_thread() is threading.main_thread():
                _loop_wd_mark("ok")
        return r

    #: W209/T1490 #6: the side heartbeat's own client — short timeout, never queued behind a
    #: long `results`/`sync` call on the main client.
    _ping_client: "httpx.Client | None" = None

    def ping(self) -> bool:
        """W209: a bare heartbeat (`config` is read-only; every call carrying `device` refreshes
        `last_seen_at`). Does NOT stamp the loop watchdog or `agent.alive` — a hung main loop must
        still be caught by W142/W182."""
        if self._ping_client is None:
            self._ping_client = httpx.Client(timeout=20, headers={
                "X-Agent-Token": self.c.headers.get("X-Agent-Token", ""),
                "Content-Type": "application/json"})
        r = self._ping_client.post(self.url, json=crm_payload("config"))
        if r.status_code < 400:
            _LAST_CRM_OK[0] = time.monotonic()
            return True
        return False

    @classmethod
    def token_revoked(cls) -> bool:
        """True once the CRM has refused this token often enough to mean it, not a blip."""
        return cls._denied >= 3

    #: Self-check cadence. The checks are cheap but there is no point re-sending an
    #: unchanged picture every second while a job is busy.
    CHECKS_EVERY_SEC = 300.0
    _checks_sent_at = 0.0
    #: W203 (CRM T1466): while a job runs, re-send the last self-check with fresh CPU every this
    #: many seconds (the full checks stay on CHECKS_EVERY_SEC).
    LIVE_CHECKS_SEC = 90.0
    _live_at = 0.0
    _last_checks: dict | None = None

    #: W122: set by `run_agent` to `srv.worker.capacity` so the CRM Edge Function can see
    #: whether this machine has room (and a free discovery slot) for another job. `None`
    #: on any caller that never wires it up (e.g. a test using CrmCloud directly).
    capacity_fn: Callable[[], dict] | None = None

    def jobs(self) -> list[dict]:
        # T920: this agent now uses `claim()`'s response for every job field it acts on
        # (see `_tick` / `_requeue_rerun`), never the list row — tell the Edge Function so
        # it can drop `query`/`progress`/other big columns from this call's payload. An
        # older, un-updated Edge Function ignores an unknown key and just returns `*`.
        extra: dict = {"slim": True}
        cap: dict | None = None
        if self.capacity_fn is not None:
            try:
                cap = self.capacity_fn()
                extra["capacity"] = cap
            except Exception:                                     # noqa: BLE001
                log.debug("capacity() failed", exc_info=True)
        now = time.monotonic()
        busy = bool(cap and (cap.get("inflight") or cap.get("started")))
        if (now - self._checks_sent_at < self.CHECKS_EVERY_SEC and busy and self._last_checks
                and now - self._live_at >= self.LIVE_CHECKS_SEC):
            # W203 (CRM T1466): live CPU while a job runs — the last full self-check with fresh
            # load/processes from the cached sample (refreshed on a thread, never blocks the poll).
            try:
                from .sysload import load as _sl_load, processes as _sl_procs
                live = dict(self._last_checks)
                live["load"] = _sl_load(wait=False)
                live["processes"] = _sl_procs(wait=False) or live.get("processes")
                extra["checks"] = live
            except Exception:                                     # noqa: BLE001
                log.debug("live load failed", exc_info=True)
            self._live_at = now
        elif now - self._checks_sent_at >= self.CHECKS_EVERY_SEC:
            try:
                try:                                      # W202: orphan Chrome / 2nd agent / proc_kill
                    from .sysload import reap
                    reap("self-check")
                except Exception:                         # noqa: BLE001
                    log.debug("W202 reap failed", exc_info=True)
                from .healthcheck import run_checks
                extra["checks"] = run_checks()
                extra["checks"]["running_git"] = RUNNING_GIT
                self._last_checks = extra["checks"]
            except Exception:                                     # noqa: BLE001
                log.debug("self-check failed", exc_info=True)
            self._checks_sent_at = self._live_at = time.monotonic()
        r = self._post(crm_payload("jobs", **extra))
        r.raise_for_status()
        return r.json()

    def claim(self, jid: int) -> dict | None:
        extra: dict = {}
        if self.capacity_fn is not None:
            try:
                extra["capacity"] = self.capacity_fn()
            except Exception:                                     # noqa: BLE001
                log.debug("capacity() failed", exc_info=True)
        r = self._post(crm_payload("claim", job_id=jid, **extra))
        if r.status_code == 409:
            return None
        r.raise_for_status()
        return r.json()

    def claim_verdict(self, jid: int) -> tuple[dict | None, str | None]:
        """W184 (CRM T1104): `claim` that keeps the CRM's refusal text — `(row, None)` when the CRM
        gave (or re-gave) this machine the job, `(None, error)` on 404/409 (`job is for X`, `kept off`,
        `job is done`, `claimed by another agent`, …). Raises when the CRM can't be reached."""
        extra: dict = {}
        if self.capacity_fn is not None:
            try:
                extra["capacity"] = self.capacity_fn()
            except Exception:                                     # noqa: BLE001
                log.debug("capacity() failed", exc_info=True)
        r = self._post(crm_payload("claim", job_id=jid, **extra))
        if r.status_code in (404, 409):
            try:
                err = str((r.json() or {}).get("error") or "")
            except Exception:                                     # noqa: BLE001
                err = ""
            return None, err or f"HTTP {r.status_code}"
        r.raise_for_status()
        return r.json(), None

    #: T1348-b: an unchanged-phase progress ping goes out at most every PROGRESS_MIN_SEC per job (was every
    #: 10 s tick). A CRM Stop / reassignment still lands within ~30 s; terminal phases always go out.
    PROGRESS_MIN_SEC = 20.0
    _last_progress: dict = {}

    def progress(self, jid: int, phase: str | None, progress: dict) -> ProgressReply:
        """Cancelled / reassigned (W114, CRM T624) status from the CRM."""
        last = self._last_progress.get(jid)
        if (last and last[0] == phase and phase not in ("done", "stopped", "failed")
                and time.monotonic() - last[1] < self.PROGRESS_MIN_SEC
                and not last[2].cancelled and not last[2].reassigned):
            return last[2]
        r = self._post(crm_payload("progress", job_id=jid, phase=phase, progress=progress))
        r.raise_for_status()
        d = r.json()
        reply = ProgressReply(bool(d.get("cancelled")), bool(d.get("reassigned")), d.get("agent_device"))
        if len(self._last_progress) > 200:
            self._last_progress.clear()
        self._last_progress[jid] = (phase, time.monotonic(), reply)
        return reply

    def done(self, jid: int, status: str, error: str | None = None) -> None:
        self._post(crm_payload("done", job_id=jid, status=status, error=error)).raise_for_status()

    def sync(self, jid: int, rows: list[dict]) -> dict:
        r = self._post(crm_payload("sync", job_id=jid, rows=rows))
        r.raise_for_status()
        # CRM has no quota — normalize to the Cloud.sync result shape _tick expects
        d = r.json()
        return {"accepted": d.get("accepted", 0), "rejected_quota": 0}

    def logs(self, jid: int, rows: list[dict]) -> None:
        """Append this job's new log lines to the CRM (`lead_gen_job_logs`).

        Deliberately NOT folded into `progress`: progress is overwritten every tick, the
        log is append-only, and a rejected log batch must be retried without also
        re-sending (or losing) a progress update. The CRM side of this action may not be
        deployed yet — the caller treats any failure as "retry next tick".
        """
        self._post(crm_payload("logs", job_id=jid, rows=rows)).raise_for_status()

    def ai_usage(self, jid: int, rows: list[dict]) -> None:
        """Ship one row per LLM call this job made — 2026-09-04 (`lead_gen_ai_usage`).
        Same append-only, retry-safe contract as logs(); a 404 (old CRM) is fine."""
        self._post(crm_payload("ai_usage", job_id=jid, rows=rows)).raise_for_status()

    def config(self) -> dict:
        """API keys set on the CRM Lead Finder Setup tab (gemini_api_key, ...)."""
        r = self._post(crm_payload("config"))
        r.raise_for_status()
        d = r.json()
        return d if isinstance(d, dict) else {}

    def self_pause(self) -> None:
        """W220 (CRM T1843): the same call the floating button makes (T1826). Raises on failure."""
        self._post(crm_payload("self_pause")).raise_for_status()

    def map_cells(self, op: str, **kw) -> dict | None:
        """W218 (CRM T1816): the Maps grid ledger + job squares (`map_cells` action, ops status / record /
        seed / claim / complete / take_cards / help). None on any failure or an Edge Function without the
        action — the caller then runs the old local plan."""
        try:
            r = self._post(crm_payload("map_cells", op=op, **kw))
            if r.status_code >= 400:
                return None
            d = r.json()
            return d if isinstance(d, dict) else None
        except (httpx.HTTPError, ValueError):
            return None

    def known_keys(self, country: str | None) -> set[str]:
        """W118 (CRM T765): place keys ANY machine has already sent the CRM, optionally
        narrowed to one job's country (a UK job does not download Australian keys). Merged
        into `unique_new` jobs on top of this machine's own local set. An old Edge Fn without
        this action, a timeout, or any other failure all degrade to "no cloud keys" — a job
        must never fail because the cloud side of this cross-check is unavailable."""
        try:
            r = self._post(crm_payload("known_keys", country=country))
            if r.status_code >= 400:
                return set()
            d = r.json()
            keys = d.get("keys") if isinstance(d, dict) else None
            return set(keys) if isinstance(keys, list) else set()
        except httpx.HTTPError:
            log.debug("known_keys fetch failed (cloud down?) — local keys only", exc_info=True)
            return set()

    def agent_logs(self, rows: list[dict]) -> None:
        """Ship device-level log lines (T208). A 404 from an older Edge Fn is fine."""
        self._post(crm_payload("agent_logs", rows=rows)).raise_for_status()

    def command(self) -> dict | None:
        """Pop the one out-of-band command the CRM may have left for THIS device
        (T202: `wa_login`). None when there is nothing, or on an Edge Fn that predates it."""
        r = self._post(crm_payload("command"))
        if r.status_code >= 400:
            return None
        d = r.json()
        return d if isinstance(d, dict) and d.get("command") else None

    def command_done(self, cid: int, ok: bool, result: str | None = None) -> None:
        self._post(crm_payload("command_done", id=cid, status="done" if ok else "failed",
                               result=result)).raise_for_status()

    def results(self, jid: int) -> list[dict]:
        """Existing results of a job (for on-demand WhatsApp re-verify)."""
        r = self._post(crm_payload("results", job_id=jid))
        r.raise_for_status()
        d = r.json()
        return d if isinstance(d, list) else []

    def wa_budget(self, number: str, n: int) -> dict | None:
        """W215 (CRM T1557): reserve `n` checks on WhatsApp NUMBER `number` (RPC `wa_number_take`).
        Short timeout — it sits in the check path; any failure -> None (local fail-safe counter)."""
        try:
            r = self.c.post(self.url, json=crm_payload("wa_budget", number=number, n=int(n)),
                            timeout=httpx.Timeout(15.0, connect=8.0))
        except httpx.HTTPError:
            return None
        if r.status_code >= 400:
            return None
        try:
            d = r.json()
        except ValueError:
            return None
        return d if isinstance(d, dict) and "allowed" in d else None

    def wa_logout(self, number: str) -> dict | None:
        """W216 (CRM T1580): WhatsApp logged NUMBER out here -> RPC `wa_number_logout` rests it on every
        machine. Any failure -> None (the number still rests on this machine)."""
        try:
            r = self.c.post(self.url, json=crm_payload("wa_logout", number=number),
                            timeout=httpx.Timeout(15.0, connect=8.0))
            return r.json() if r.status_code < 400 else None
        except (httpx.HTTPError, ValueError):
            return None

    def set_wa(self, jid: int, updates: list[dict]) -> None:
        self._post(crm_payload("set_wa", job_id=jid, updates=updates)).raise_for_status()


def _flat(r: dict) -> dict:
    """One CRM `sync` row.

    Keys whose value is None are DROPPED. Since 2026-08-23 the Edge Function treats sync
    as a partial patch — absent key = leave the stored value alone, present-and-null =
    deliberately clear it — so emitting every column unconditionally (what `_row` does for
    the SaaS table) would wipe good CRM data with nulls the local row simply does not
    carry. That is not theoretical: `wa_verified` and `whatsapp_source` are both in the
    function's column list, so a re-enrich batch would have erased WhatsApp verification
    results for every lead it touched.

    Empty strings go too, for the same reason one step subtler: `fmt_team(None)` returns
    `""`, not None, so `team` was present in EVERY row and would have overwritten a real
    team list with blank on any partial sync.

    Nothing is lost by dropping them: a brand-new lead's omitted columns take their column
    defaults, and the only path that must genuinely clear a value — a WhatsApp miss — goes
    through the `set_wa` action, never through `sync`.
    """
    from webscraper.supa import _row
    if r.get("detail_status") == "far":
        # A retired far stub (`store.drop_stub`): tell the CRM to remove the provisional
        # row it may already hold instead of re-sending a blank lead. The Edge Function's
        # `sync` action deletes rows flagged `_delete` (2026-09-05).
        return {"place_key": r["place_key"], "_delete": True}
    out = {k: v for k, v in _row(r).items() if v is not None and v != ""}
    if r.get("wa_verify_account"):                                # W215 (CRM T1557): account of the last check
        out["wa_checked_by"] = str(r["wa_verify_account"])
    # W56 (2026-09-07): `site_phones` was never in `_row` (`supa._COLS` is the SaaS table's
    # shape, which lacks the column), so the CRM held NO website phone numbers at all —
    # 47 of 72 leads the CRM showed as "done, nothing found" had numbers sitting in the
    # local DB. The CRM's `sync` action has accepted `site_phones` (jsonb) since
    # 20260825T1200; only the CRM path gets it, the SaaS push stays as it was.
    phones = r.get("site_phones")
    if isinstance(phones, str):
        try:
            phones = json.loads(phones)
        except (TypeError, ValueError):
            phones = None
    if isinstance(phones, list) and phones:
        out["site_phones"] = phones
    # T535 (2026-09-10): how many crawls the website has had. `supa._COLS` (the SaaS
    # table's shape) lacks the column, so it never reached the CRM: every row the agent
    # had given up on (dns, http_404, …) sat at attempts=0 there and counted as pending
    # work forever. The CRM's `sync` accepts it since the same-day Edge Function deploy;
    # 0 is a real value here (a fresh lead), so only a missing key is dropped.
    att = r.get("enrich_attempts")
    if att is not None:
        try:
            out["enrich_attempts"] = int(att)
        except (TypeError, ValueError):
            pass
    return out


#: Log lines shipped per tick. Bounded so a job that logged for an hour while the CRM was
#: unreachable cannot post a multi-megabyte body when it comes back; the rest goes next tick.
LOG_BATCH = 200


def _local_progress(row: Any, store: Store | None = None) -> dict:
    """Counters the CRM's progress bars read, plus the phase/lane/ETA block (T136 W2+W4).

    The ETA is computed here rather than CRM-side on purpose: only this machine knows
    how fast it actually scrapes, and `eta.summarise` reads the rolling per-phase
    averages out of the local SQLite. The CRM just renders what it is told, and shows
    "estimating…" wherever `eta_sec` is null.

    `lanes` is the truthful picture since the 2026-08-23 rewrite — three concurrent lanes,
    each with its own runtime and end reason. It rides inside the same `progress` jsonb, so
    the CRM needs no schema change; `phases` stays alongside it for the strip the CRM
    already renders, and an older CRM that ignores `lanes` keeps working unchanged.
    """
    out = {"scraped_count": row["scraped_count"], "links_found": row["links_found"],
           "enrich_done": row["enrich_done"], "enrich_total": row["enrich_total"],
           "research_done": row["research_done"], "research_total": row["research_total"],
           "wa_verify_done": row["wa_verify_done"], "wa_verify_total": row["wa_verify_total"],
           # W143 (CRM T1021): yes/no verdicts only — `wa_verify_done` counts every attempt.
           "wa_decided": int(_col(row, "wa_decided", 0) or 0)}
    # Discovery stats for the card's info dialog (T172): what Maps offered, what was
    # opened, what was skipped and why. Best-effort — an old store has no job_links.
    try:
        offered, opened = store.link_counts(row["id"]) if store is not None else (0, 0)
        # W61: how many of the saved places are stubs (no panel to read). Reported in its
        # own right now that the lane's `done` counts them, so the card can say "145 / 145
        # · 9 saved as stubs" instead of implying nine went missing.
        stubs = 0
        if store is not None:
            # W111: only real stubs — a `far` row (outside the radius) is never opened, so counting
            # it kept a finished job "incomplete" and its follow-ups empty.
            stubs = int(store.count_places_stub(row["id"]))
        out.update({"links_offered": offered, "links_opened": opened, "places_stub": stubs,
                    "skipped_known": int(_col(row, "skipped_known", 0) or 0),
                    "skipped_far": int(_col(row, "skipped_far", 0) or 0)})
    except Exception:                                             # noqa: BLE001
        pass
    # W112 (CRM T608): Maps coverage — steps searched, areas covered with the top keywords, pace.
    try:
        cs = _col(row, "collect_stats", None)
        if cs:
            import json as _j
            out["collect"] = _j.loads(cs) if isinstance(cs, str) else cs
    except Exception:                                             # noqa: BLE001
        pass
    s = eta.summarise(row, store)
    out.update({"phases": s["phases"], "lanes": s["lanes"], "eta_sec": s["eta_sec"],
                "phase_eta_sec": s["phase_eta_sec"], "estimating": s["estimating"],
                "budget_left_sec": (round(s["budget_left_sec"])
                                    if s["budget_left_sec"] is not None else None)})
    # W143: the WhatsApp lane's `done` (count of wa_checks rows) advances on 'unknown' too; `useful`
    # is the decided count, so a lane that only ever "could not decide" reads as no useful output.
    for ln in out.get("lanes") or []:
        if isinstance(ln, dict) and ln.get("key") == "whatsapp":
            ln["useful"] = out["wa_decided"]
    # W124 (CRM T788): a job whose lanes are queued on the W122 stage gates has a frozen lanes
    # block, and the CRM's lead_gen_stop_stuck_jobs (T746) stops any job whose progress JSON
    # does not change for 10 min — five jobs died that way on 2026-09-19 while waiting for
    # another job's enrichment. Report what they wait on, with a minute counter, so the
    # progress row keeps changing while the wait is real.
    try:
        from .lanes import STAGE_GATES
        waits = {k: g.waiting_on(int(row["id"])) for k, g in STAGE_GATES.items()}
        waits = {k: v for k, v in waits.items() if v}
        if waits:
            out["waiting"] = {**waits, "minute": int(time.time() // 60)}
    except Exception:                                             # noqa: BLE001
        pass
    # W135 (CRM T1011): liveness. Cloud job #21760 (a reenrich_only run hydrated onto another
    # machine) sat 25 min at local 'queued' behind the Worker's in-flight cap — no lane thread
    # existed yet, so there was no gate wait to report, the payload froze, and the CRM's
    # stuck-job alert fired. Every non-terminal row now carries a minute counter plus the
    # lane threads actually alive, so the progress JSON changes at least once a minute
    # whether the job is mid-batch, queued on a gate, or still waiting for the Worker.
    try:
        if str(_col(row, "phase", "") or "") not in _TERMINAL_PHASES:
            from .lanes import alive_lanes
            out["alive"] = {"minute": int(time.time() // 60), "lanes": alive_lanes(int(row["id"]))}
    except Exception:                                             # noqa: BLE001
        pass
    return out


def _maps_done_before(claimed: dict) -> bool:
    """W157 (CRM T1047): did this job's Google Maps lane already run to completion on an earlier
    pass? Read from the CRM row's `progress.lanes` (the resume hydrates from the CRM, so the local
    `disc_reason` may belong to another machine or not exist)."""
    try:
        lanes = (claimed.get("progress") or {}).get("lanes") or claimed.get("lanes") or []
        for l in lanes:
            if isinstance(l, dict) and l.get("key") == "discovery":
                return str(l.get("status") or "") in ("done", "completed") or str(l.get("reason") or "") == "completed"
    except Exception:                                             # noqa: BLE001
        return False
    return False


def _discovery_pending_for(claimed: dict) -> bool:
    """W157: `discovery_pending` asks for a Maps RESUME (T746: the lane stopped at `maps_cap`, or
    stubs were saved without details). When the Maps lane had already COMPLETED, a resume only
    re-walks every tile for +0 links — MAC's #22556 and #22562 (2026-10-07) spent ~10 min each on
    33 empty tiles while their websites lane idled at "100 %". A completed Maps lane is not resumed."""
    want = bool(claimed.get("discovery_pending", False))
    if want and _maps_done_before(claimed):
        log.info("cloud job #%s: discovery_pending dropped — its Maps lane already completed (W157)", claimed.get("id"))
        return False
    return want


def _no_maps_rerun(claimed: dict) -> bool:
    """W188 (CRM T1247-e): does this claimed cloud job need NO Maps tab? True for a WhatsApp-only
    re-verify, a re-enrich pass that is not a real `discovery_pending` resume, and a
    `discovery_pending` resume whose Maps lane already completed (W157 drops the resume; the CRM's
    auto-heal re-queue writes `reenrich_only=false, wa_verify_only=false, discovery_pending=true`,
    so without this the local row read "full Maps run" and, with Maps paused (W186) on every
    machine, W155 released it "discovery lane has no free slot" every 5 min - #21574 / #21594)."""
    if claimed.get("wa_verify_only"):
        return True
    if _discovery_pending_for(claimed):
        return False
    return bool(claimed.get("reenrich_only")) or bool(claimed.get("discovery_pending"))


_TERMINAL_PHASES = ("done", "stopped", "failed", "error", "cancelled")


def _cloud_phase(row: Any) -> str:
    """W135 (CRM T1011): the phase the CRM should show, from what the lanes are DOING.

    `jobs.phase` is set to 'scraping' when the Worker starts a job and stays there until it
    ends, so 13 follow-up runs (discovery disabled or done, only enrichment / WhatsApp left)
    all read "scraping" on the CRM while three of them were merely queued for a slot.
    Priority: a running discovery lane -> `scraping`; running enrichment -> `enriching`
    (`researching` once every website is crawled and only the AI pass is left); running
    WhatsApp -> `verifying_wa`; every live lane queued on a gate -> `waiting`; otherwise the
    stored phase (`queued` before the Worker picks it up, terminal phases as they are)."""
    phase = str(_col(row, "phase", "") or "")
    if phase in _TERMINAL_PHASES or phase in ("queued", "waiting", "draft"):
        return phase
    try:
        from .lanes import lane_states
        states = lane_states(int(row["id"]))
    except Exception:                                             # noqa: BLE001
        return phase
    if not states:
        return phase
    if states.get("discovery") == "running":
        return "scraping"
    if states.get("enrichment") == "running":
        try:
            if _col(row, "do_research", 0) and int(_col(row, "enrich_total", 0) or 0) > 0 \
                    and int(_col(row, "enrich_done", 0) or 0) >= int(_col(row, "enrich_total", 0) or 0):
                return "researching"
        except (TypeError, ValueError):
            pass
        return "enriching"
    if states.get("whatsapp") == "running":
        return "verifying_wa"
    if all(v in ("queued", "idle", "paused") for v in states.values()):   # W186: paused = waiting
        return "waiting"
    return phase


def _col(row: Any, key: str, default: Any = None) -> Any:
    """Read a column that may not exist yet (sqlite3.Row raises IndexError, dict KeyError)."""
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def _ship_logs(cloud: "Cloud | CrmCloud", store: Store, row: Any) -> None:
    """Send this job's unsent `job_logs` lines up, then move the watermark.

    Order matters: `jobs.logs_synced_upto` advances ONLY after the POST returned 2xx, so a
    failed tick re-sends the same lines next time instead of dropping them silently. The
    id of the last row in the batch is the watermark (ids are monotonic per SQLite
    AUTOINCREMENT), which also means a partially-consumed batch is simply resent — the CRM
    upserts, so a duplicate line is harmless where a lost one is not.

    Failure is never fatal: the CRM's `logs` action may not be deployed yet (404), or the
    network may be down. A job must not die because its diary could not be filed.
    """
    cid = _col(row, "cloud_id")
    if not cid:
        return
    job_id = int(row["id"])
    rows = store.logs(job_id, after_id=int(_col(row, "logs_synced_upto", 0) or 0),
                      limit=LOG_BATCH)
    if not rows:
        return
    final = _col(row, "phase", None) in ("done", "stopped", "failed")
    if (not final and len(rows) < LOG_BATCH
            and time.monotonic() - _log_shipped_at.get(job_id, 0.0) < LOG_SHIP_SEC):
        return                                  # T1348-b: batch lines, ship every LOG_SHIP_SEC
    _log_shipped_at[job_id] = time.monotonic()
    try:
        cloud.logs(int(cid), [{"ts": r["ts"], "lane": r["lane"], "level": r["level"],
                               "message": r["message"]} for r in rows])
    except Exception as e:                                       # noqa: BLE001
        # Broad on purpose — see the docstring. httpx raises HTTPError, but a malformed
        # response body or a JSON error would raise something else entirely.
        log.warning("log ship to #%s failed (%d line(s) held for the next tick): %s",
                    cid, len(rows), e)
        return
    store.update_job(job_id, logs_synced_upto=int(rows[-1]["id"]))


def _ship_ai_usage(cloud: "Cloud | CrmCloud", store: Store, row: Any) -> None:
    """Send this job's unshipped ai_usage rows up — same watermark-after-2xx pattern as
    _ship_logs(): job_id is a LOCAL id here, but ai_usage.job_id must be the CLOUD id
    (what the CRM's lead_gen_jobs.id actually is), so translate before sending."""
    cid = _col(row, "cloud_id")
    if not cid:
        return
    job_id = int(row["id"])
    rows = store.ai_usage_since(job_id, after_id=int(_col(row, "ai_usage_synced_upto", 0) or 0),
                                limit=LOG_BATCH)
    if not rows:
        return
    try:
        cloud.ai_usage(int(cid), [{"kind": r["kind"], "provider": r["provider"], "model": r["model"],
                                   "prompt_tokens": r["prompt_tokens"], "completion_tokens": r["completion_tokens"],
                                   "ok": bool(r["ok"]), "status_code": r["status_code"], "error": r["error"],
                                   "ts": r["ts"], "key_index": r["key_index"]} for r in rows])
    except Exception as e:                                       # noqa: BLE001
        log.warning("ai_usage ship to #%s failed (%d row(s) held for the next tick): %s",
                    cid, len(rows), e)
        return
    store.update_job(job_id, ai_usage_synced_upto=int(rows[-1]["id"]))


#: A claimed job the worker has not started in this long is failed with a reason (user
#: rule 2026-08-27: "if worker does not start in 5 mins, stop the job and give reason").
START_GRACE_SEC = 5 * 60


#: W66 — how long a running job may show no sign of life before it is stopped. The
#: signal is deliberately broad: any counter moving, or any new log line. Every lane
#: narrates what it is doing every few seconds, so two minutes of total silence is a
#: hang, not slow work — a Maps panel that takes a minute, a paced WhatsApp check and a
#: slow site crawl all still log.
#: W132 (2026-09-19): 600 s, not 120. W126 made this watchdog actually work again — and it
#: immediately killed a HEALTHY job (#19882 on the DELL): a WhatsApp verdict that ends in
#: "could not decide" spends its full ~25 s timeout, and with pacing a few of those in a row
#: leave a 3-minute gap between log lines. Nothing is wrong in that window. A truly hung lane
#: is still caught well before the CRM's own 30-min stuck-job cron.
STALL_SEC = 600.0

#: job id -> (signature, first time we saw it)
_STALL_SEEN: dict[int, tuple[str, float]] = {}


def _lanes_all_ended(store, jid: int) -> bool:
    """Every lane the job ran has an end stamp; a lane the job never asked for (no start
    stamp) counts as ended.

    W126 (2026-09-19): this used to read `ok is None` as "never asked for" — but `ok` is
    also None for a lane that is still RUNNING (it is only stamped at lane_end), so any job
    with a live lane counted as finished and the W66 stall watchdog never fired. The Mac
    sat 45 min on job #7038 with a hung WhatsApp lane and nothing logged. Only a missing
    START stamp means the lane was not asked for."""
    try:
        lanes = store.lanes(jid)
    except Exception:                                             # noqa: BLE001
        return False
    if not lanes:
        return False
    return all(l.get("ended_at") or l.get("started_at") is None for l in lanes.values())


def _lanes_all_ok(store, jid: int) -> bool:
    """W83: a job the watchdog or a race marked 'stopped' AFTER every lane finished
    cleanly is a finished job, not a failed one."""
    try:
        lanes = store.lanes(jid)
    except Exception:                                             # noqa: BLE001
        return False
    if not lanes:
        return False
    ran = [l for l in lanes.values() if l.get("ok") is not None]
    return bool(ran) and all(l.get("ok") for l in ran)


def _job_lane_paused(job_id: int) -> bool:
    """W186: does `job_id` have a lane waiting on a manual lane pause right now?"""
    try:
        from webscraper.lanes import paused_jobs
        return job_id in paused_jobs()
    except Exception:                                             # noqa: BLE001
        return False


def _fail_stalled(cloud: "Cloud | CrmCloud", store: Store, kind: str) -> None:
    """Stop a job that has stopped moving, and report why.

    W66 (user request 2026-09-08): "check if there is some progress or not — if not stop
    that job and show error". Job #5839 spent its afternoon looking alive on the ASUS
    while every lane had already ended with nothing to do.
    """
    rows = store.conn.execute(
        "SELECT id, cloud_id, scraped_count, enrich_done, wa_verify_done FROM jobs "
        "WHERE cloud_id IS NOT NULL AND cloud_kind=? AND phase NOT IN "
        "('done','failed','stopped','queued','error','cancelled')", (kind,)).fetchall()
    live = {int(r["id"]) for r in rows}
    for gone in [j for j in _STALL_SEEN if j not in live]:
        _STALL_SEEN.pop(gone, None)

    now = time.monotonic()
    for r in rows:
        jid = int(r["id"])
        # W83: lanes that have all ended are not "stuck" — the worker is doing its
        # after-job housekeeping (WhatsApp probe, Supabase push) and will stamp the
        # final status in a moment. Stopping the job here turned finished runs into
        # Error rows on the CRM (#1619, #1634, 2026-09-09).
        if _lanes_all_ended(store, jid):
            _STALL_SEEN.pop(jid, None)
            continue
        if _job_lane_paused(jid):
            # W186: a lane paused by hand on the CRM is a wait, not a stall — restart the clock.
            _STALL_SEEN.pop(jid, None)
            continue
        try:
            last_log = store.conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(rowid),0) FROM job_logs WHERE job_id=?", (jid,)).fetchone()
        except Exception:                                         # noqa: BLE001 — no job_logs yet
            last_log = (0, 0)
        sig = f"{r['scraped_count']}|{r['enrich_done']}|{r['wa_verify_done']}|{last_log[0]}|{last_log[1]}"
        seen = _STALL_SEEN.get(jid)
        if seen is None or seen[0] != sig:
            _STALL_SEEN[jid] = (sig, now)
            continue
        if now - seen[1] < STALL_SEC:
            continue
        why = (f"no progress for {int(now - seen[1])}s — no counter moved and nothing was "
               f"logged, so the run is stuck")
        log.error("job %s stalled: %s", jid, why)
        try:
            store.log(jid, "job", f"stopped by the watchdog: {why}", level="error")
        except Exception:                                         # noqa: BLE001
            pass
        store.update_job(jid, phase="failed", status="failed", message=why[:300], stop_requested=1)
        store.finish_job(jid, "failed", why[:300])
        try:
            cloud.done(int(r["cloud_id"]), "error", why[:300])
        except Exception as e:                                    # noqa: BLE001
            log.warning("could not report the stall for job %s: %s", jid, e)
        _STALL_SEEN.pop(jid, None)
        _STALL_KILLED[jid] = now


#: W126: job id -> when the watchdog failed it. A lane hung inside a browser call never sees
#: stop_requested, so the worker thread keeps the job (and its W122 stage slot) forever: no
#: further job can run its WhatsApp lane and every update is "deferred" for good. If the
#: lanes have not ended STALL_EXIT_SEC after the kill, the agent restarts itself — the
#: supervisor brings it back and the other jobs resume from sqlite (hydration).
_STALL_KILLED: dict[int, float] = {}
STALL_EXIT_SEC = 180.0


def _restart_if_lane_hung(store: Store, srv) -> None:
    now = time.monotonic()
    for jid, at in list(_STALL_KILLED.items()):
        if _lanes_all_ended(store, jid):
            _STALL_KILLED.pop(jid, None)
            continue
        worker = getattr(srv, "worker", None)
        if worker is not None and jid not in getattr(worker, "inflight_jobs", lambda: [])():
            _STALL_KILLED.pop(jid, None)                     # the thread let go after all
            continue
        if now - at < STALL_EXIT_SEC:
            continue
        log.error("job %s: lanes still running %ds after the watchdog failed it — a lane is hung "
                  "inside a browser call; restarting the agent so the machine can work again", jid, int(now - at))
        try:
            store.log(jid, "job", "agent restarting: a lane did not stop after the watchdog failed the job", "error")
        except Exception:                                         # noqa: BLE001
            pass
        _close_browsers()
        os._exit(3)


#: W135 (CRM T1011): machine-wide stall. W66 fails ONE job whose own counters/log froze; this
#: one restarts the AGENT when every job in flight froze together — which is what a wedged
#: Playwright/sqlite in the shared process looks like (lane threads alive, nothing moving on
#: any job for 20 min). Not armed while a WhatsApp lane is parked on a relink wait
#: (`lanes.RELINK_WAITERS`): that wait is legitimate and the W135 `alive` ping covers it.
#: W136: slot-wait log lines do not count as movement (a deadlock narrates itself forever).
GLOBAL_STALL_SEC = 20 * 60.0
_GLOBAL_STALL: list = [None, 0.0]        # [signature, first seen at]
#: W209 (T1490 #5, DELL 2026-10-31 21:04): 4 enriching jobs, heartbeat green, NO counter moved for
#: 21 min — but log lines kept arriving, so the log-aware rule above never fired and the owner had to
#: press Restart. Second rule: no work counter moved on any job with live lanes for
#: AGENT_COUNTER_STALL_SEC (default 25 min, 0 = off) -> restart, whatever is being logged. Not armed
#: while a discovery lane is alive (collecting Maps links moves no counter) or on the W135 exceptions.
COUNTER_STALL_SEC = 25 * 60.0
_COUNTER_STALL: list = [None, 0.0]


def _counter_stall_limit() -> float:
    try:
        return float(os.environ.get("AGENT_COUNTER_STALL_SEC", str(COUNTER_STALL_SEC)) or 0)
    except ValueError:
        return COUNTER_STALL_SEC


def _restart_if_all_stalled(store: Store, kind: str, now: float | None = None) -> bool:
    """Returns True when it decided to restart (tests stub `_close_browsers`/`os._exit`)."""
    from webscraper.lanes import alive_lanes, RELINK_WAITERS
    now = time.monotonic() if now is None else now
    try:
        rows = store.conn.execute(
            "SELECT id, scraped_count, enrich_done, research_done, wa_verify_done FROM jobs "
            "WHERE cloud_id IS NOT NULL AND cloud_kind=? AND phase NOT IN "
            "('done','failed','stopped','error','cancelled','draft')", (kind,)).fetchall()
    except Exception:                                             # noqa: BLE001
        return False
    lanes_by_job = {int(r["id"]): alive_lanes(int(r["id"])) for r in rows}
    live = [j for j, ls in lanes_by_job.items() if ls]
    if not live or RELINK_WAITERS or any(_job_lane_paused(j) for j in live):   # W186: paused = waiting
        _GLOBAL_STALL[0] = None
        _COUNTER_STALL[0] = None
        return False
    ids = [int(r["id"]) for r in rows]
    # W209: counters only — log chatter is not work. The clock re-arms with the W135 one (a fresh
    # arm after a relink/paused spell) and is judged AFTER it, so W135's own verdict keeps priority.
    csig = "|".join(f"{r['id']}:{r['scraped_count']}:{r['enrich_done']}:{r['research_done']}:{r['wa_verify_done']}"
                    for r in rows)
    climit = _counter_stall_limit()
    counter_due = False
    if (climit <= 0 or _GLOBAL_STALL[0] is None or _COUNTER_STALL[0] != csig
            or any("discovery" in ls for ls in lanes_by_job.values())):
        _COUNTER_STALL[0], _COUNTER_STALL[1] = csig, now
    else:
        counter_due = now - _COUNTER_STALL[1] >= climit
    try:
        # W136 (CRM T1015): the 90-s "waiting for the … slot — held by job #N" lines are NOT
        # movement. DELL's three jobs deadlocked on each other's slots for 21 h and those
        # lines alone kept this signature changing, so the restart never came.
        n_logs, top = store.conn.execute(
            f"SELECT COUNT(*), COALESCE(MAX(rowid),0) FROM job_logs WHERE job_id IN ({','.join('?' * len(ids))}) "
            "AND message NOT LIKE 'waiting for the % slot%' AND message NOT LIKE '%handing the % slot%'",
            ids).fetchone()
    except Exception:                                             # noqa: BLE001
        n_logs, top = 0, 0
    sig = "|".join(f"{r['id']}:{r['scraped_count']}:{r['enrich_done']}:{r['research_done']}:{r['wa_verify_done']}"
                   for r in rows) + f"|{n_logs}|{top}"
    if _GLOBAL_STALL[0] != sig:
        _GLOBAL_STALL[0], _GLOBAL_STALL[1] = sig, now
    if now - _GLOBAL_STALL[1] >= GLOBAL_STALL_SEC:
        mins = int(GLOBAL_STALL_SEC // 60)
        log.error("agent restarting: nothing moved on any job for %d min (live lanes on %s)", mins, live)
        line = f"agent restarting: nothing moved for {mins} min"
    elif counter_due:
        mins = int(climit // 60)
        log.error("agent restarting: no work counter moved on any job for %d min (live lanes on %s)", mins, live)
        line = f"agent restarting: no work output for {mins} min (W209 self-heal)"
    else:
        return False
    _COUNTER_STALL[0] = None
    for jid in live:
        try:
            store.log(jid, "job", line, "error")
        except Exception:                                         # noqa: BLE001
            pass
    _close_browsers()
    os._exit(3)
    return True


#: W130: phrases the agent itself writes onto a job when the CRM (not this machine) ended it —
#: a cancel/pause seen on a progress ping, a park, or a revoked token. A run that ended this way
#: must not report a verdict: the CRM has already moved the row on (often re-queued it).
_CRM_STOP_MARKS = ("cancelled in the crm", "the crm cancelled", "stopped by the crm",
                   "the agent was parked from the crm", "token was revoked",
                   "cancelled while the agent", "paused for scraper update")


def _cancelled_by_crm(store: Store, job_id: int) -> bool:
    try:
        row = store.conn.execute("SELECT message FROM jobs WHERE id=?", (job_id,)).fetchone()
        msg = str((row["message"] if row else "") or "").lower()
    except Exception:                                             # noqa: BLE001
        return False
    if any(m in msg for m in _CRM_STOP_MARKS):
        return True
    try:
        logs = store.conn.execute(
            "SELECT message FROM job_logs WHERE job_id=? ORDER BY rowid DESC LIMIT 12", (job_id,)).fetchall()
    except Exception:                                             # noqa: BLE001
        return False
    return any(any(m in str(l["message"] or "").lower() for m in _CRM_STOP_MARKS) for l in logs)


#: W220: START_GRACE_SEC counts from here: the last time `_fail_unstarted` saw this machine paused, or the
#: start of this process. A job resumed by a restart is hours old, so the Mac failed #23856 in the first
#: minute after an update and restarted itself once more (2026-12-16 13:18).
_UNSTARTED_HOLD = [time.monotonic()]


def _fail_unstarted(cloud: "Cloud | CrmCloud", store: Store, kind: str, srv) -> None:
    """Job #32 on the Dell Vostro (2026-08-27) sat at 'queued' for 11 minutes: the agent
    claimed it, the heartbeat stayed green, and nothing ever ran. Here every mirrored
    job still on 'queued' after START_GRACE_SEC is failed locally + in the cloud with
    the most specific reason we can tell, so the CRM shows a red tag instead of
    'running' for ever."""
    from datetime import datetime, timezone
    rows = store.conn.execute(
        "SELECT id, cloud_id, created_at FROM jobs WHERE cloud_id IS NOT NULL AND cloud_kind=? "
        "AND phase='queued'", (kind,)).fetchall()
    if not rows:
        return
    # W220 (CRM T1843): a paused machine starts nothing on purpose. DELL 2026-12-16: the jobs of a
    # paused + restarted machine were failed here after 5 min and the agent restarted itself in a loop.
    from webscraper.lanes import paused_lanes
    if {"discovery", "enrichment"} & set(paused_lanes()):
        _UNSTARTED_HOLD[0] = time.monotonic()
        return
    if _UNSTARTED_HOLD[0] and time.monotonic() - _UNSTARTED_HOLD[0] < START_GRACE_SEC:
        return                                                    # just started (again): a full grace first
    now = datetime.now(timezone.utc)
    restart = False
    for r in rows:
        try:
            created = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        age = (now - created).total_seconds()
        if age < START_GRACE_SEC:
            continue
        worker = getattr(srv, "worker", None)
        if worker is not None and not worker.is_alive():
            why = "the agent's worker thread is dead"
            restart = True
        elif worker is not None and worker.current_job not in (None, int(r["id"])):
            # W74: busy is not broken. Auto routing (T469) can hand a machine two jobs in
            # one poll; the second is simply queued behind the first and starts the moment
            # the worker frees. Failing it after five minutes — "the worker is still busy
            # with local job #34" on the DELL — turned a queue into an error.
            continue
        else:
            why = "the worker never picked it up (browser launch or SQLite lock hung)"
            # W135: only when the worker is IDLE — busy with this very job (prep before the
            # first phase write) is slow, not broken.
            restart = restart or worker is None or worker.current_job is None
        reason = (f"did not start within {START_GRACE_SEC // 60} min — {why}. "
                  f"The agent restarts itself now; the CRM's auto-heal re-queues the job.")
        store.update_job(int(r["id"]), phase="error", message=reason)
        log.error("job #%s (cloud #%s) %s", r["id"], r["cloud_id"], reason)
        try:
            cloud.done(int(r["cloud_id"]), "error", reason[:300])
        except httpx.HTTPError as e:
            log.warning("could not report the unstarted job to the cloud: %s", e)
    if restart:
        # W135 (CRM T1011): a dead worker thread, or an idle worker that never picked the job
        # up, is this process broken — not this job. Exit 3 so `run-agent-loop` brings a fresh
        # agent back; the jobs still in sqlite resume by hydration, the failed one by auto-heal.
        log.error("agent restarting: a queued job never started and the worker is dead or idle")
        _close_browsers()
        os._exit(3)


def known_profile_dirs() -> list:
    """Every persistent Chrome profile this agent can own (T397)."""
    base = settings.profile_dir.parent
    dirs = [settings.profile_dir, base / "browser-profile-open", base / "fetch-profile",
            base / "camoufox-profile"]
    try:                                                          # W217: parallel Maps slots 2..4
        from webscraper.maps import maps_profile_dirs
        dirs += [d for d in maps_profile_dirs() if d not in dirs]
    except Exception:                                             # noqa: BLE001
        pass
    try:
        dirs += [d for d in settings.wa_profiles_dir.iterdir() if d.is_dir()]
    except OSError:
        pass
    return dirs


def _close_browsers(reason: str = "agent exiting") -> None:
    """T397: `os._exit` skips every finally, so the Chromes the lanes launched would
    outlive us, hold their profiles, and swallow the next agent's launches as blank
    tabs (the Mac's dozen `about:blank`). Kill them by profile before leaving."""
    from webscraper.browser_recovery import kill_profile_holder
    for d in known_profile_dirs():
        try:
            kill_profile_holder(d, reason)
        except Exception:                                         # noqa: BLE001
            pass


def resume_verdict(device: str, *, row: dict | None = None, error: str | None = None) -> tuple[str, str]:
    """W184 (CRM T1104): pure — may this machine resume a local job left mid-run? Fed by
    `CrmCloud.claim_verdict`: `row` = the CRM handed the job (back) to us, `error` = its 409/404 text.
    Returns `("resume" | "drop" | "ask", why)`; "ask" = can't tell from the claim (the CRM says
    "claimed by another agent" for a fresh row, which may be ours) — fall back to the W114 progress ping.
    ASUS kept resuming local #411 = CRM #22708 after the CRM had re-queued it / kept ASUS off it."""
    if row is not None:
        owner = str(row.get("agent_device") or "")
        status = str(row.get("status") or "")
        if owner and device and owner != device:
            return "drop", f"CRM gave it to {owner}"
        if status and status not in ("claimed", "running"):
            return "drop", f"CRM job is {status}"
        return "resume", ""
    err = (error or "").strip()
    low = err.lower()
    if not err:
        return "resume", ""
    if "claimed by another agent" in low:
        return "ask", err
    if low.startswith("job is for "):
        return "drop", f"CRM gave it to {err[len('job is for '):].strip()}"
    if "kept off" in low:
        return "drop", "CRM kept this machine off it (T1101)"
    if low.startswith("job is "):
        return "drop", f"CRM job is {err[len('job is '):].strip()}"
    if "no such job" in low:
        return "drop", "CRM job no longer exists"
    return "drop", f"CRM re-queued it and kept this machine off it — {err}"


def _requeue_orphans(store: Store, kind: str, cloud: "Cloud | CrmCloud | None" = None) -> int:
    """Put jobs the last agent died mid-run back on the Worker's queue.

    The Worker only picks up `phase IN ('queued','waiting')`, so a job killed
    while scraping stays on 'scraping' for ever: nothing restarts it, `_tick`
    keeps mirroring that phase up, and because those progress pings refresh
    `updated_at` the CRM's 30-minute stale-reclaim never opens either. The job
    reads "running" in the UI and does nothing at all.

    Re-running is safe: places upsert on (job_id, place_key) locally and the CRM
    upserts on the same pair, so a resumed job overwrites its own rows instead of
    duplicating them. Jobs already synced or explicitly stopped are left alone.

    W111 (CRM T606): ask the CRM first (one progress ping, the same the loop sends anyway).
    Jobs #169 / #191 were cancelled in the CRM while their agents restarted for an update;
    the restart resumed them regardless, they ran until the first ping said "cancelled", and
    their final report turned the CRM row from "cancelled" into "error". Offline = resume
    as before; the loop's next ping still catches a cancel.
    """
    rows = store.conn.execute(
        "SELECT * FROM jobs WHERE cloud_id IS NOT NULL AND cloud_kind=? "
        "AND phase IN ('scraping','enriching','researching','verifying_wa') "
        "AND (note IS NULL OR note <> 'synced') "
        "AND COALESCE(stop_requested,0)=0", (kind,)).fetchall()
    resumed = 0
    for r in rows:
        # W184 (CRM T1104): does this machine still own the CRM job? A plain progress ping would
        # stamp a re-queued (unowned) row `running` again, so ask with a claim first: the CRM hands a
        # re-queued job back only if it may run here (pin / T1101 keep-off / lane gates), and refuses
        # with the reason otherwise. CRM unreachable = resume as before.
        claim_verdict = getattr(cloud, "claim_verdict", None) if cloud is not None else None
        if claim_verdict is not None:
            try:
                c_row, c_err = claim_verdict(int(r["cloud_id"]))
                verdict, why = resume_verdict(DEVICE_NAME, row=c_row, error=c_err)
            except Exception:                                     # noqa: BLE001
                log.debug("W184: could not ask the CRM who owns job #%s", r["cloud_id"], exc_info=True)
                verdict, why = "resume", ""
            if verdict == "drop":
                msg = f"dropped local job #{r['id']} (CRM #{r['cloud_id']}): {why} (W184)"
                store.update_job(int(r["id"]), phase="stopped", status="stopped", stop_requested=1,
                                 note="synced", message=f"not resumed: {why} (W184)")
                store.log(int(r["id"]), "job", msg, "warn")
                log.warning(msg)
                continue
        if cloud is not None:
            try:
                reply = cloud.progress(int(r["cloud_id"]), r["phase"], _local_progress(r, store))
                if reply.reassigned:
                    # W114 (CRM T624): the stale-reclaim already handed this job to another
                    # device while we were away — resuming here would duplicate its run.
                    store.update_job(int(r["id"]), phase="stopped", status="stopped", stop_requested=1,
                                     note="synced", message=f"job now runs on {reply.agent_device} — not resumed")
                    store.log(int(r["id"]), "job", f"not resumed: job now runs on {reply.agent_device} (W114, CRM T624)", "warn")
                    continue
                if reply.cancelled:
                    store.update_job(int(r["id"]), phase="stopped", status="stopped", stop_requested=1,
                                     note="synced", message="cancelled in the CRM while the agent was down — not resumed")
                    store.log(int(r["id"]), "job", "not resumed: the job was cancelled in the CRM while the agent was down", "warn")
                    continue
            except Exception:                                     # noqa: BLE001
                log.debug("could not ask the CRM about job #%s before resuming", r["cloud_id"], exc_info=True)
        store.update_job(int(r["id"]), phase="queued",
                         message="resuming after agent restart")
        resumed += 1
    return resumed


#: How long the loop waits after a tick that DID something. A user who just pressed
#: "Re-verify" is watching the screen, so the next look must be almost immediate —
#: re-runs used to sit at "queued" for up to a full poll interval (15s in the
#: scheduled task) before anything visibly happened.
#: T920: was 1.0 — at ~20k+ `jobs` calls/day across all machines this was the bulk of the
#: CRM's Supabase egress. 5.0 still feels immediate to a user watching the screen; note
#: this is also the CRM Stop button's worst-case latency WHILE BUSY (the busy branch of
#: the loop below is one plain `time.sleep`, unlike `_idle_sleep` which polls commands
#: every 1s regardless of the interval) — Stop now takes up to ~5s instead of ~1s.
#: T1348 (2026-10-22): 5.0 -> 10.0. Every agent call costs the CRM edge function several logged
#: PostgREST requests (~1.6 GB/day of Supabase logs on a 1 GB Micro). The CRM's tightest
#: "online" window is 3 min and its stale-job rules are 5+ min, so 10 s is far inside them.
BUSY_POLL_SEC = 10.0

#: T1348: how often `_idle_sleep` (the parked/standby loop) looks for a CRM command. Was every
#: 1 s — one parked machine alone made ~86k edge calls/day (ASUS, parked 26 h by W193). A Start /
#: Re-link pressed on the Systems card now reaches a parked machine within ~20 s (T1348-b).
#: T1348-b: the parked loop polls `command` every 20 s (each call is also the heartbeat) and calls
#: `jobs` (which carries the 5-min self-check / version) only every STANDBY_JOBS_SEC.
IDLE_COMMAND_POLL_SEC = 20.0
STANDBY_SLEEP_SEC = 60.0
STANDBY_JOBS_SEC = 120.0
_standby_jobs_at = [0.0]
#: T1348-b: a job's new log lines ship at most every LOG_SHIP_SEC (each line keeps its own ts),
#: unless a full LOG_BATCH is waiting or the job has ended.
LOG_SHIP_SEC = 30.0
_log_shipped_at: dict = {}

#: After work stops, stay in the fast lane this long before going back to the
#: configured interval. Covers the common "finish one job, another is already
#: queued behind it" case without polling hard forever.
FAST_WINDOW_SEC = 30.0


class _CrmLogHandler(logging.Handler):
    """Buffers this process's log lines so the agent loop can ship them to the CRM
    (`lead_gen_agent_logs`, T208). Bounded — a dead link drops the oldest, never blocks."""

    MAX = 500

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.rows: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:                                   # noqa: BLE001
            msg = record.getMessage()
        self.rows.append({
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": "warn" if record.levelno == logging.WARNING else record.levelname.lower(),
            "message": msg[:2000],
        })
        if len(self.rows) > self.MAX:
            del self.rows[: len(self.rows) - self.MAX]

    def drain(self) -> list[dict]:
        rows, self.rows = self.rows[:200], self.rows[200:]
        return rows


def _ship_agent_logs(cloud: "CrmCloud", handler: _CrmLogHandler) -> None:
    rows = handler.drain()
    if not rows:
        return
    try:
        cloud.agent_logs(rows)
    except (httpx.HTTPError, ValueError):
        # Put them back (front) so the next tick retries; the handler cap bounds it.
        handler.rows[:0] = rows


def _start_whoami_server() -> None:
    """T213 — `GET http://127.0.0.1:8766/whoami` → {device, root, git}. The CRM's "Detect
    this PC" button calls it from the browser: a web page cannot know which machine it is
    on, but it CAN reach loopback. CORS + Private-Network-Access headers so an https CRM
    origin may read it. Loopback only; nothing sensitive in the reply."""
    import json as _json
    import os
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from webscraper.config import ROOT
    port = int(os.getenv("LEAD_FINDER_LOCAL_PORT") or 8766)

    class H(BaseHTTPRequestHandler):
        def _cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def do_OPTIONS(self) -> None:                       # noqa: N802
            self.send_response(204); self._cors(); self.end_headers()

        def do_GET(self) -> None:                           # noqa: N802
            if self.path.split("?")[0] != "/whoami":
                self.send_response(404); self._cors(); self.end_headers(); return
            try:
                from .healthcheck import _git_rev
                git = _git_rev()
            except Exception:                               # noqa: BLE001
                git = None
            body = _json.dumps({"device": DEVICE_NAME, "root": str(ROOT), "git": git,
                                "running_git": RUNNING_GIT}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)

        def log_message(self, *a: Any) -> None:            # silence per-request noise
            pass

    def _serve() -> None:
        try:
            HTTPServer(("127.0.0.1", port), H).serve_forever()
        except OSError as e:
            log.info("whoami server not started on 127.0.0.1:%s (%s)", port, e)

    threading.Thread(target=_serve, name="whoami", daemon=True).start()


def _keep_awake() -> None:
    """W149 (CRM T1032): stop Windows from sleeping while the agent runs. DELL slept for 14 min
    mid-job on 2026-10-06 (13:08-13:22 IST, watchdog gap 856 s): every lane froze, two stuck
    alerts fired, its WhatsApp session was logged out on wake. ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    keeps the SYSTEM (not the display) awake for the lifetime of this thread — run_agent is the
    main thread, so it holds until the process exits. `AGENT_KEEP_AWAKE=0` opts out. The Mac
    equivalent is `caffeinate` in run-agent-loop.sh (W146)."""
    if sys.platform != "win32" or (os.getenv("AGENT_KEEP_AWAKE", "1") or "1").strip().lower() in ("0", "false", "no"):
        return
    try:
        import ctypes
        es_continuous, es_system_required = 0x80000000, 0x00000001
        prev = ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required)
        if prev:
            log.info("keep-awake: system sleep blocked while the agent runs (W149; AGENT_KEEP_AWAKE=0 to allow)")
        else:
            log.warning("keep-awake: SetThreadExecutionState refused — keep this machine's sleep off by hand")
    except Exception as e:                                        # noqa: BLE001
        log.warning("keep-awake unavailable: %s", e)


def run_agent(base: str, token: str, poll_sec: int = 15, kind: str = "saas") -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if kind == "crm":
        _start_whoami_server()
    crm_log = _CrmLogHandler()
    if kind == "crm":
        crm_log.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        logging.getLogger().addHandler(crm_log)
        _CRM_LOG[:] = [crm_log]
    cloud = CrmCloud(base, token) if kind == "crm" else Cloud(base, token)
    if isinstance(cloud, CrmCloud):
        from webscraper import wa_budget as _wb                   # W215: per-number budget via the CRM
        _wb.set_remote(cloud.wa_budget, cloud.wa_logout)          # W216: + logout rest
    # W142 (CRM T1020): the Mac stopped heartbeating at 15:11 with the process still alive, so
    # launchd never restarted it and every CRM command sat at "requested". A daemon thread
    # watches the loop's own clock and exits non-zero (the supervisor relaunches) when it goes
    # silent without the network being the reason.
    _LOOP_WD.update(cloud=cloud, ok=time.monotonic())
    if kind == "crm":
        _start_loop_watchdog()
        _start_heartbeat(cloud)                                   # W209/T1490 #6
    _keep_awake()
    # W102 (CRM T545): macOS starts a process with 256 open files. Six Chromes' worth of
    # Playwright drivers, three sqlite lanes, httpx and the log fit — until anything leaks,
    # and job #6619's WhatsApp lane died of `[Errno 24] Too many open files` after ~2 h.
    # Ask for more before the first browser; a no-op on Windows (no such limit).
    from webscraper.fdcount import ensure_launchd_limit, fd_status, raise_fd_limit
    lim = raise_fd_limit()
    if lim is not None:
        old, new = lim
        if new != old:
            log.info("open-files limit raised %d -> %d (%s)", old, new, fd_status())
        else:
            log.info("open-files limit %s (%s)", "unlimited" if old < 0 else old, fd_status())
    # W105 (CRM T553): the Mac's launchd plist gets the same limit written in, once, so the
    # next login starts high too — done here, by the agent, instead of asking someone to
    # re-run the installer on the Mac.
    if sys.platform == "darwin":
        fix = ensure_launchd_limit()
        if fix == "added":
            log.info("launchd plist updated with NumberOfFiles=%d — applies from the next login; this process already raised its own limit", 4096)
        elif fix == "error":
            log.warning("launchd plist could not be updated — re-run scripts/install-agent-autostart-mac.sh once")
    # W118 (CRM T765): CrmCloud has known_keys(); the SaaS Cloud does not — getattr leaves
    # the fetcher None there, so a 'saas' agent behaves exactly as before.
    srv.worker.known_keys_fetcher = getattr(cloud, "known_keys", None)
    from webscraper import ledger as _ledger                      # W218 (CRM T1816): Maps grid ledger
    _ledger.CLOUD_CALL = getattr(cloud, "map_cells", None)
    if isinstance(cloud, CrmCloud):                    # W122
        cloud.capacity_fn = srv.worker.capacity
    from webscraper import floating, pause
    if pause.locally_paused():
        log.warning("this machine is paused (floating button / CRM) — jobs wait until Start (W220)")
    if kind == "crm":
        pause.start_state_writer(srv.worker)
        floating.ensure()
    if not srv.worker.is_alive():
        srv.worker.start()                   # same Worker the local UI uses
    store = Store()
    # T397: a previous agent process that died hard leaves its Chromes running on
    # OUR profile dirs; every launch from here would then land as a blank tab in them.
    from webscraper.browser_recovery import reap_orphan_browsers
    reaped = reap_orphan_browsers(known_profile_dirs(), "agent start")
    if reaped:
        log.warning("killed %d orphan Chrome(s) left by a previous agent process", reaped)
    # W183 (CRM T1101, 2026-10-11): the lock-based reap above misses Playwright node drivers and
    # Chromes whose lock is gone (Windows) — sweep by command line (anchored on this checkout).
    try:
        from webscraper.browser_recovery import reap_strays
        reap_strays("agent start")
    except Exception:                                             # noqa: BLE001
        log.debug("W183 stray sweep failed", exc_info=True)
    orphans = _requeue_orphans(store, kind, cloud)
    if orphans:
        log.info("requeued %d job(s) left mid-run by a previous agent", orphans)
    # Pull API keys from the cloud/CRM (Setup tab) — local .env always wins.
    import os
    from webscraper import pause as _pause
    _pause.push_to_crm(cloud)                                     # W220: clicked while we were off / offline
    _cfg_at = time.time()
    try:
        for k, v in cloud.config().items():
            env = k.upper()  # gemini_api_key -> GEMINI_API_KEY
            if v and not os.getenv(env):
                os.environ[env] = v
                _CLOUD_ENV.add(env)  # W128: eligible for the periodic refresh below
                log.info("config: %s set from cloud", env)
        _apply_machine_pause(_cfg_at)                             # W220
    except httpx.HTTPError as e:
        log.warning("config fetch failed (continuing with local .env): %s", e)
    _apply_stage_slots()                                          # W135
    log.info("agent up (%s) — polling %s every %ss", kind, base, poll_sec)
    _IDLE_WD["offer"] = time.monotonic()                              # W201
    # local job id -> highest places.rowid already streamed up. In memory only: after a
    # restart it starts at 0 and re-sends that job's rows once, which upsert absorbs.
    synced_upto: dict[int, int] = {}
    # Adaptive polling. A flat interval meant a job the user had just created sat at
    # "queued" for up to that whole interval before the agent even looked — with the
    # scheduled task's `--poll 15`, pressing Re-verify did nothing visible for 15s.
    # While there is work in flight (or just finished) we look every second; once
    # everything is quiet we fall back to `poll_sec`.
    ACTIVE_PHASES = ("queued", "waiting", "scraping", "enriching", "researching", "verifying_wa")
    last_busy = 0.0

    def _busy() -> bool:
        """Anything running locally, or anything still waiting to run."""
        if srv.worker.current_job is not None:
            return True
        row = store.conn.execute(
            f"SELECT 1 FROM jobs WHERE phase IN ({','.join('?' * len(ACTIVE_PHASES))}) LIMIT 1",
            ACTIVE_PHASES).fetchone()
        return row is not None

    prev_busy = False  # W115: edge-detect busy->idle so a self-update check fires right
                       # at the job boundary, not just on the 30-min idle timer.

    while True:
        if kind == "crm":
            _poll_command(cloud)
            _ship_agent_logs(cloud, crm_log)
            try:
                now_busy = _busy()
                _maybe_self_update(cloud, force=(prev_busy and not now_busy))
                prev_busy = now_busy
            except Exception:                              # noqa: BLE001
                log.debug("self-update check failed", exc_info=True)
            _refresh_cloud_config(cloud)  # W128: never raises — see its own try/except
        # W69: a revoked token is not a network hiccup. Stop the work this machine is
        # doing — the CRM can no longer see it, so anything it opens is unaccountable —
        # and park, which is the same state Stop leaves the agent in and is recoverable
        # by re-registering.
        if kind == "crm" and isinstance(cloud, CrmCloud) and cloud.token_revoked() and not _STANDBY[0]:
            log.error("standing down: this agent's CRM token is no longer accepted")
            # There is no "stop this job" API on the worker; the flag in its own store is
            # what the lanes poll, and it is what the CRM's Stop button sets too.
            try:
                # W122: flag EVERY job in flight, not just the one-time "current" job —
                # several may be running their lanes at once now.
                for cur in getattr(srv.worker, "inflight_jobs", lambda: [])():
                    store.update_job(int(cur), stop_requested=1,
                                     message="stopped — this agent's CRM token was revoked")
                    store.log(int(cur), "job", "stopped: the CRM no longer accepts this "
                                               "agent's token", level="error")
            except Exception:                                     # noqa: BLE001
                log.debug("could not flag the running job", exc_info=True)
            _close_browsers()
            _STANDBY[0] = True
            _STANDBY_BY_TOKEN[0] = True
        elif _STANDBY[0] and _STANDBY_BY_TOKEN[0] and kind == "crm" and isinstance(cloud, CrmCloud)                 and CrmCloud._denied == 0:
            # W193 (CRM T1344): the 401s were a blip — ASUS took 3 on 2026-10-20 14:18 UTC, parked itself and,
            # while every later call (heartbeat, checks, commands) was accepted again, claimed nothing for 26 h.
            # A token-revoke standby ends the moment the CRM accepts the token again; a manual Stop never does.
            log.warning("CRM accepts this agent's token again — leaving the token-revoked standby (W193)")
            _STANDBY[0] = False
            _STANDBY_BY_TOKEN[0] = False

        # W220: "Start" on the floating button after a CRM "Stop agent". The button switches the machine
        # on in the CRM but cannot send the `start` command a parked agent waits for.
        if not _STANDBY[0]:
            _standby_off_seen[0] = False
        elif _HINT["enabled"] is False:
            _standby_off_seen[0] = True
        elif _HINT["enabled"] and _standby_off_seen[0] and not _STANDBY_BY_TOKEN[0]:
            log.info("switched on again in the CRM — leaving standby (W220)")
            _STANDBY[0] = _standby_off_seen[0] = False

        if _STANDBY[0]:
            # Parked: heartbeat and commands only. `jobs()` is what carries the
            # heartbeat and the periodic self-check, and with `enabled` off in the CRM
            # it comes back empty, so calling it here keeps the machine visible (and
            # startable) without offering to do any work.
            try:
                _loop_wd_mark("attempt")
                if not isinstance(cloud, CrmCloud) or time.monotonic() - _standby_jobs_at[0] >= STANDBY_JOBS_SEC:
                    cloud.jobs()
                    _standby_jobs_at[0] = time.monotonic()
                else:
                    _poll_command(cloud, force=True)              # T1348-b: heartbeat + command check
                _loop_wd_mark("ok")                               # W142
            except httpx.HTTPError as e:
                _loop_wd_mark("err")
                log.debug("standby heartbeat failed: %s", e)
            # W100: a Stop that parked us also stopped the job the update was waiting
            # for — a parked machine takes its update now, like an idle one would.
            try:
                _run_deferred(cloud)
            except Exception as e:                                # noqa: BLE001
                log.error("deferred command failed: %s", e)
            _idle_sleep(cloud, kind, max(poll_sec, STANDBY_SLEEP_SEC) if kind == "crm" else poll_sec)
            continue
        try:
            _fail_unstarted(cloud, store, kind, srv)
        except Exception as e:                                    # noqa: BLE001
            log.warning("start-watchdog: %s", e)
        try:
            _fail_stalled(cloud, store, kind)                     # W66
            _restart_if_lane_hung(store, srv)                     # W126
            _restart_if_all_stalled(store, kind)                  # W135
        except Exception as e:                                    # noqa: BLE001
            log.warning("stall-watchdog: %s", e)
        try:
            _loop_wd_mark("attempt")
            _tick(cloud, store, kind, synced_upto)
            _loop_wd_mark("ok")                                   # W142: `_tick` carries the heartbeat
            _warn_if_starved()                                    # W201
        except httpx.HTTPError as e:
            _loop_wd_mark("err")
            log.warning("cloud unreachable: %s", e)
        # W100: the job boundary. `_tick` above has just mirrored a finished job's final
        # status and leads up, so an update/restart parked behind it can run now.
        if kind == "crm":
            try:
                _run_deferred(cloud)
            except Exception as e:                                # noqa: BLE001
                log.error("deferred %s failed: %s", _DEFERRED_CMD[0] or "command", e)
        try:
            if _busy():
                last_busy = time.monotonic()
        except Exception:                                  # noqa: BLE001
            # A busy-check failure must never stop the loop; fall back to the
            # configured interval, which is the old behaviour.
            log.debug("busy check failed", exc_info=True)
        fast = (time.monotonic() - last_busy) < FAST_WINDOW_SEC
        time.sleep(BUSY_POLL_SEC if fast else poll_sec)


#: W58 — "Stop agent" parks the agent instead of killing it.
#:
#: The old Stop exited the process and stopped the supervisor, which meant NOTHING on
#: that machine was talking to the CRM any more — so there was no way to start it again
#: from the CRM, only by hand on the machine. Stop now leaves this loop alive and doing
#: exactly two things: heartbeat, and ask for commands. It takes no jobs (the CRM also
#: flips the machine's `enabled` switch off, so it is offered none), runs no browsers,
#: and waits for `start`.
#:
#: The old behaviour is still there as `stop --release`: that one is for freeing the
#: folder so it can be moved or deleted, and it is one-way by definition.
#:
#: Standby lives in this process only. A reboot (or anything that restarts the
#: supervisor) comes back up running — "stopped" is not meant to outlive the machine.
_STANDBY = [False]
#: W193: True while _STANDBY was set by a revoked token (not a manual Stop) — cleared on the next accepted call.
_STANDBY_BY_TOKEN = [False]
#: W220: the CRM said `enabled = false` since this standby began (so a later `true` is a real Start).
_standby_off_seen = [False]


# -- W142 (CRM T1020): main-loop watchdog ----------------------------------------------------
#: The loop's own clock, monotonic(): the last heartbeat that succeeded (`ok`), the last one
#: that was started (`attempt`), the last one that failed on the network (`err`); `cloud` is
#: the CrmCloud the restart line is shipped through. Written only by the main loop.
_LOOP_WD: dict = {"ok": time.monotonic(), "attempt": 0.0, "err": 0.0, "cloud": None}
LOOP_WATCHDOG_POLL_SEC = 30.0


def _alive_path() -> "Path":
    from webscraper.config import ROOT
    return ROOT / "data" / "agent.alive"


def _touch_alive() -> None:
    """W182 (T1078, DELL 2026-10-08 19:00): touch `data/agent.alive` on every successful CRM
    poll. `scripts/agent-autostart.vbs` reads its mtime: a `run-agent-loop.bat` cmd.exe that is
    alive but whose agent has not polled for 30 min (the loop hung in `git pull`/`pip` on a
    half-dead network after a watchdog `os._exit(3)`) is killed and relaunched instead of
    blocking every relaunch for ever. Best effort — never let a disk hiccup fail the poll."""
    try:
        p = _alive_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    except Exception:                                             # noqa: BLE001
        log.debug("could not touch agent.alive", exc_info=True)


def _loop_wd_mark(key: str) -> None:
    _LOOP_WD[key] = time.monotonic()
    if key == "ok":
        _touch_alive()


def _loop_wd_answer_failed() -> None:
    """W210/T1491: a CRM call from the main loop came back with an error (network / 5xx). That is
    the loop ALIVE and the CRM unreachable — stamp `err` so the watchdog's "offline" rule holds.
    Before this only an HTTPError escaping `_tick` stamped it, while `_cloud_retry` and the lead
    streams swallow theirs: a slow / 503-ing CRM during a big re-enrich left `ok` and `err` both
    stale for 600 s and the watchdog restarted a perfectly alive loop (MAC #6629, 4x in 1 h)."""
    if threading.current_thread() is threading.main_thread():
        _loop_wd_mark("err")


def _loop_wd_progress() -> None:
    """W210/T1491: main-loop work that is not a CRM call (hydrating thousands of rows into SQLite
    under the lanes' write load) is still the loop running."""
    if threading.current_thread() is threading.main_thread():
        _loop_wd_mark("ok")


def _watchdog_should_restart(now: float, last_ok: float, last_attempt: float, last_err: float,
                             limit: float) -> bool:
    """Pure decision. Restart only when the loop stopped RUNNING — never because the network is
    down (an offline machine must not restart-loop):
      * `limit` <= 0 disables; a heartbeat within `limit` is fine;
      * a FAILED attempt within `limit` means the loop is alive and the CRM is unreachable: no;
      * except when an attempt started after the last answer (ok or err) and has not come
        back in `limit` — that call is hung: yes;
      * no attempt and no error for `limit` while the last success is older: the loop is
        simply not running (the Mac, 2026-10-05 15:11): yes."""
    if limit <= 0 or now - last_ok <= limit:
        return False
    hung = last_attempt > max(last_ok, last_err) and now - last_attempt > limit
    offline = now - last_err <= limit
    return hung or not offline


def _watchdog_restart(silent_sec: int) -> None:
    """Log the restart on every in-flight job WITHOUT flagging `stop_requested` (same choice as
    the W137 `restart now` path): the relaunched agent's `_requeue_orphans` resumes them where
    they stood instead of parking them for the CRM's 30-min auto-heal (owner 2026-10-05: lanes
    24x7). Kill our Chromes so the next agent's launches are not swallowed, exit 3 — the
    supervisor (`run-agent-loop.sh` / `.bat`) relaunches in 15 s."""
    log.error("watchdog: CRM loop silent for %ds — restarting the agent", silent_sec)
    # W210/T1491: the clean-up (ship logs over HTTP, a sqlite Store per job, kill Chromes) runs
    # in a helper thread with a hard deadline. ASUS went 36 min silent on 2026-11-01 with a 600 s
    # watchdog: the exit path itself can wait on the same CRM / sqlite lock the loop hung on.
    # Whatever the clean-up does, the process is gone WATCHDOG_CLEANUP_SEC later.
    t = threading.Thread(target=_watchdog_cleanup, args=(silent_sec,), name="watchdog-cleanup",
                         daemon=True)
    t.start()
    t.join(WATCHDOG_CLEANUP_SEC)
    if t.is_alive():
        log.error("watchdog: clean-up still running after %ds — exiting anyway", int(WATCHDOG_CLEANUP_SEC))
    os._exit(3)


#: W210/T1491: hard cap on the watchdog's pre-exit clean-up.
WATCHDOG_CLEANUP_SEC = 45.0


def _watchdog_cleanup(silent_sec: int) -> None:
    cloud = _LOOP_WD.get("cloud")
    if cloud is not None and _CRM_LOG:
        try:
            _ship_agent_logs(cloud, _CRM_LOG[0])
        except Exception:                                         # noqa: BLE001
            pass
    try:
        # W101: this thread has no Store — sqlite connections are thread-bound; open one here.
        for cur in getattr(srv.worker, "inflight_jobs", lambda: [])():
            _st = Store()
            try:
                _st.log(int(cur), "job", "the agent's CRM loop hung for "
                                         f"{silent_sec}s — the watchdog restarted it; "
                                         "this job resumes on the relaunch", level="warn")
            finally:
                _st.close()
    except Exception:                                             # noqa: BLE001
        log.debug("watchdog could not log on the running jobs", exc_info=True)
    _close_browsers("watchdog restart")


def _start_loop_watchdog() -> threading.Thread | None:
    """Daemon thread, every LOOP_WATCHDOG_POLL_SEC. `AGENT_LOOP_WATCHDOG_SEC` (default 300, 0 = off)."""
    def _limit() -> float:
        # W142b: re-read every poll so the cloud-refreshed knob (`agent_loop_watchdog_sec`
        # in lead_gen_settings) applies without a restart. Default 600, 0 = off.
        try:
            return float(os.environ.get("AGENT_LOOP_WATCHDOG_SEC", "600") or 0)
        except ValueError:
            return 600.0

    limit = _limit()
    if limit <= 0:
        log.info("loop watchdog disabled (AGENT_LOOP_WATCHDOG_SEC=0)")
        return None

    def _run() -> None:
        wall = time.time()
        while True:
            time.sleep(LOOP_WATCHDOG_POLL_SEC)
            now = time.monotonic()
            # W146: a wall-clock jump far beyond the poll interval means the machine was
            # suspended (the Mac slept twice on 2026-10-05) — say so, and do not count the
            # gap as loop silence.
            gap = time.time() - wall - LOOP_WATCHDOG_POLL_SEC
            wall = time.time()
            if gap > 2 * LOOP_WATCHDOG_POLL_SEC:
                log.warning("watchdog: this machine was asleep/suspended for ~%ds — keep it "
                            "awake (plugged in, lid open; Windows: W149 keep-awake is on unless "
                            "AGENT_KEEP_AWAKE=0; the Mac loop runs caffeinate)", int(gap))
                _loop_wd_mark("ok")
                continue
            lim = _limit()
            if _watchdog_should_restart(now, _LOOP_WD["ok"], _LOOP_WD["attempt"], _LOOP_WD["err"], lim):
                _watchdog_restart(int(now - _LOOP_WD["ok"]))

    t = threading.Thread(target=_run, name="agent-loop-watchdog", daemon=True)
    t.start()
    log.info("loop watchdog armed: restart after %ds without a heartbeat", int(limit))
    return t

#: W201 (CRM T1451, 2026-10-27): "offered nothing" silence. `3 - ASUS` / `5 - MI` polled the CRM for
#: 30+ min with 40 / 28 jobs pinned to them and logged NOTHING after their startup banner: the loop was
#: alive the whole time (its heartbeat and 5-min self-check kept arriving) but `jobs` came back empty on
#: every call, because the CRM classifies those re-enrich jobs as WhatsApp-next from the PREVIOUS run's
#: `progress.lanes` and withholds a WhatsApp-next job from a machine whose `wa_free` is false — which is
#: every machine with its whatsapp lane paused (`lane_pause__<device>`). Nothing here can make the CRM
#: offer that work, but an idle machine that has been offered nothing for this long now says so, with the
#: lane flags the CRM decides on, instead of looking hung. Seconds; 0 = off.
IDLE_STARVE_SEC = float(os.environ.get("AGENT_IDLE_STARVE_SEC", "900") or 0)
#: monotonic(): the last `jobs` answer that contained at least one job, and the last warning.
_IDLE_WD = {"offer": 0.0, "warn": 0.0}


def _starve_due(now: float, last_offer: float, last_warn: float, limit: float) -> bool:
    """Pure: should the starvation warning go out? Only once per `limit`, and never before the
    first `jobs` answer has been seen (`last_offer` is stamped when the loop starts)."""
    if limit <= 0 or last_offer <= 0:
        return False
    return (now - last_offer) >= limit and (now - last_warn) >= limit


def _warn_if_starved(srv_mod=None) -> None:
    """W201: log loudly while this machine is idle and the CRM keeps offering it nothing."""
    worker = getattr(srv_mod or srv, "worker", None)
    try:
        if worker is not None and (worker.current_job is not None
                                  or getattr(worker, "inflight_jobs", lambda: [])()):
            _IDLE_WD["offer"] = time.monotonic()                  # working, not starved
            return
    except Exception:                                             # noqa: BLE001
        return
    now = time.monotonic()
    if not _starve_due(now, _IDLE_WD["offer"], _IDLE_WD["warn"], IDLE_STARVE_SEC):
        return
    _IDLE_WD["warn"] = now
    cap: dict = {}
    try:
        cap = worker.capacity() if worker is not None else {}
    except Exception:                                             # noqa: BLE001
        cap = {}
    log.warning("idle: the CRM has offered this machine no job for %d min while it is polling normally "
                "— maps_free=%s enrich_free=%s wa_free=%s lanes_paused=%s inflight=%s/%s. A job the CRM "
                "reads as WhatsApp-next is never offered to a machine with wa_free=false (W201), so check "
                "this machine's queue on the CRM and its lane_pause setting.",
                int((now - _IDLE_WD["offer"]) // 60), cap.get("maps_free"), cap.get("enrich_free"),
                cap.get("wa_free"), ",".join(cap.get("lanes_paused") or []) or "none",
                cap.get("inflight"), cap.get("max_inflight"))


#: The one command thread allowed at a time (a second QR window would only confuse).
_cmd_thread = None
_cmd_started = 0.0
_cmd_id = None
#: W85: a command thread that has not finished in this long is abandoned — the poller
#: stops waiting on it so later commands (update, restart, start) still run. A wa_login
#: whose Chrome never came up on the Mac held the slot for an hour and starved every
#: command after it (2 - MAC, 2026-09-09).
CMD_MAX_SEC = 900.0


def _cmd_stuck(started: float, now: float, alive: bool) -> bool:
    return alive and started > 0 and (now - started) > CMD_MAX_SEC
#: The CRM log handler, so an `update` can flush its last lines before exiting.
_CRM_LOG: list = []

#: W100 (CRM T538): an `update` / `restart` that lands while this machine is running a job
#: is NOT executed on the spot. Both end in `os._exit`, which kills the in-flight Chromes,
#: throws away the WhatsApp batch in progress and costs a full boot — and on 2026-09-10
#: (job #1618, `1 - PC`) the restart itself was survivable (`_requeue_orphans` resumed the
#: job) but the roll script's pause three minutes later was not. The command is acknowledged
#: to the CRM as done ("deferred — will update after job #1618 finishes"; the CRM never
#: re-sends a done command, so nothing may depend on a second request) and remembered here
#: as the command name; `_run_deferred` executes it from the main loop the moment
#: `worker.current_job` is None. One slot: a later update/restart simply replaces the name.
_DEFERRED_CMD: list = [None]

#: W108 (CRM T566): the WhatsApp-only re-verify runs on its own thread. It used to run inside
#: `_tick` on the main loop, and the main loop is what heartbeats and polls commands — so a
#: long re-check (the Mac, 2026-09-10 17:43–17:49: a relaunched profile waiting out WhatsApp's
#: sync splash) showed the machine as offline and left Restart unanswered for 6 minutes.
_REVERIFY: dict = {"thread": None, "job": None, "stop": None, "why": None, "ended": False, "stop_at": None}

#: W192 (CRM T1320): how long a re-verify thread may outlive its stop request before the claim loop
#: stops treating it as busy. Env `REVERIFY_STOP_GRACE_SEC`, default 20 min.
REVERIFY_STOP_GRACE_SEC = 1200.0


def _reverify_release(jid: int | None, why: str) -> None:
    """W192: forget a re-verify that is over (or hung past its stop) and give its whatsapp stage
    slot back, so the claim loop and the next lane are never blocked by a dead/hung thread."""
    log.warning("re-verify #%s %s — no longer counted as busy; the WhatsApp slot is released", jid, why)
    gate = STAGE_GATES.get("whatsapp")
    if gate is not None and jid is not None:
        try:
            gate.release(-int(jid))
        except Exception:                                         # noqa: BLE001
            log.debug("could not release the whatsapp slot of #%s", jid, exc_info=True)
    _REVERIFY.update(thread=None, job=None, stop=None, why=None, ended=False, stop_at=None)


def _reverify_busy() -> int | None:
    """The CRM job id of the re-verify running on this machine, or None.

    W192 (CRM T1320): 2 - MAC, 2026-10-20 — #22581 crashed at 06:12 IST on CRM read timeouts, its
    crash report reached the CRM, yet the machine claimed nothing for 6 h with 12+ jobs queued for
    it: the `reverify-22581` thread never ended, so this returned 22581 on every tick. A re-verify
    whose work is over (`ended`, set first thing on crash/finish) is never busy, whatever its thread
    is still blocked on; one that outlives its stop request by REVERIFY_STOP_GRACE_SEC is released."""
    t = _REVERIFY.get("thread")
    jid = _REVERIFY.get("job")
    if t is None or not t.is_alive():
        return None
    if _REVERIFY.get("ended"):
        _reverify_release(jid, "ended but its thread is still alive (blocked in cleanup)")
        return None
    stop_at = _REVERIFY.get("stop_at")
    if stop_at is not None:
        try:
            grace = float(os.environ.get("REVERIFY_STOP_GRACE_SEC", REVERIFY_STOP_GRACE_SEC))
        except ValueError:
            grace = REVERIFY_STOP_GRACE_SEC
        if time.monotonic() - stop_at > grace:
            _reverify_release(jid, f"still running {int(grace // 60)} min after it was asked to stop")
            return None
    return jid


def _start_reverify(cloud: "CrmCloud", jid: int, leads_verify: bool) -> None:
    """Run `_reverify_wa` for `jid` on a background thread with its own Store (sqlite
    connections are not thread-safe); the main loop keeps heartbeating and polling."""
    def _run() -> None:
        st = Store()
        # W127 (CRM T788, 2026-09-19): a re-verify drives the same WhatsApp profiles as a running
        # job's WhatsApp lane; started beside one it died on "profile is already in use by another
        # instance of Chromium" (#21475 on the Mac). Take the W122 whatsapp stage slot first — the
        # lane ahead finishes, the lanes behind wait — under a key no job id can collide with.
        gate = STAGE_GATES.get("whatsapp")
        slot = -int(jid)
        stop_ev = _REVERIFY.get("stop")
        got = True

        def _mark_ended() -> None:
            """W192: the work is over — the claim loop may move on even if cleanup below hangs."""
            if _REVERIFY.get("job") == jid:
                _REVERIFY["ended"] = True

        try:
            def _waiting(m: str) -> None:
                """W133 (CRM T788): the wait for the WhatsApp slot must reach the CRM, not just
                this machine's log. A re-verify has no lanes to tick, so while it queued behind
                another job's WhatsApp lane its row never changed and `lead_gen_stop_stuck_jobs`
                marked it incomplete after 30 min (#21476 on the PC, 2026-09-20). Ping progress
                with a minute counter so the row moves for exactly as long as the wait is real."""
                log.info("re-verify #%s %s", jid, m)
                try:
                    cloud.progress(jid, "waiting", {"waiting": {"whatsapp": m,
                                                               "minute": int(time.time() // 60)}})
                except Exception:                                 # noqa: BLE001
                    log.debug("could not report the re-verify wait for #%s", jid, exc_info=True)

            if gate is not None:
                got = gate.acquire(slot, lambda: bool(stop_ev and stop_ev.is_set()), _waiting)
            if got:
                _reverify_wa(cloud, st, jid, leads_verify=leads_verify)
            else:
                log.info("re-verify #%s stopped while waiting for the WhatsApp slot", jid)
        except Exception:                                         # noqa: BLE001
            _mark_ended()
            log.exception("re-verify #%s crashed", jid)
            # W189 (CRM T1235): tell the CRM, or the row reads 'running' until the stuck alert.
            # 'error' is picked up by the CRM's re-queue; checked numbers are skipped on the re-run.
            try:
                _crm_retry(lambda: cloud.done(jid, "error", "re-verify crashed on this machine — "
                                                            "re-queued; numbers already checked are skipped"),
                           f"re-verify #{jid}: crash report")
            except Exception:                                     # noqa: BLE001
                log.warning("re-verify #%s: could not report the crash to the CRM", jid, exc_info=True)
        finally:
            _mark_ended()
            if gate is not None:
                gate.release(slot)
            try:
                st.close()
            except Exception:                                     # noqa: BLE001
                pass
    t = threading.Thread(target=_run, name=f"reverify-{jid}", daemon=True)
    # T596: the stop a re-verify never had — park and a CRM cancel both set it.
    _REVERIFY["stop"], _REVERIFY["why"] = threading.Event(), None
    _REVERIFY["ended"], _REVERIFY["stop_at"] = False, None
    _REVERIFY["thread"], _REVERIFY["job"] = t, jid
    t.start()


def _stop_reverify(why: str) -> bool:
    """T596: ask the running re-verify to stop after the number in hand. True if one was running."""
    ev = _REVERIFY.get("stop")
    if ev is None or _reverify_busy() is None:
        return False
    _REVERIFY["why"] = _REVERIFY.get("why") or why
    if _REVERIFY.get("stop_at") is None:
        _REVERIFY["stop_at"] = time.monotonic()                 # W192: the stop-grace clock
    ev.set()
    return True


def _stop_parks(arg: str | None, platform: str) -> bool:
    """T596: does a CRM `stop` park the agent (keeps polling) rather than release it (exit +
    autostart off)? Always park on macOS: a Mac never locks the folder, so there is nothing to
    release, and unloading the launchd job stranded the Mac for two days (2026-09-12) — no CRM
    command can reach an agent that is not running."""
    return str(arg or "").strip().lower() != "release" or platform == "darwin"

#: Commands that end the process and therefore wait for the running job (W100).
_EXIT_COMMANDS = ("update", "restart")


def _should_defer(cmd: dict, current_job: int | None) -> bool:
    """W100: decide whether `cmd` waits for the job in flight instead of running now.

    W137 (CRM T1016): `restart` with arg `now` never waits — it is what the CRM's frozen-machine
    backstop (`lead_gen_restart_frozen_agents`) sends, and a wedged job is the whole reason for
    it. `_requeue_orphans` resumes the in-flight jobs after the relaunch (W46)."""
    name = str(cmd.get("command") or "")
    if name in ("restart", "update") and str(cmd.get("arg") or "").strip().lower() == "now":
        return False                              # W202: `update now` too (pull + relaunch, job resumed)
    return name in _EXIT_COMMANDS and current_job is not None


def _cloud_job_id(local_id: int) -> int | None:
    """The CRM's `lead_gen_jobs.id` behind a local `jobs` row (jobs.cloud_id), or None."""
    try:
        s = Store()
        try:
            r = s.conn.execute("SELECT cloud_id FROM jobs WHERE id=?", (int(local_id),)).fetchone()
        finally:
            s.close()
        return int(r["cloud_id"]) if r and r["cloud_id"] is not None else None
    except Exception:                                             # noqa: BLE001
        log.debug("could not map local job %s to its cloud id", local_id, exc_info=True)
        return None


def _defer_command(cmd: dict, current_job: int, cloud_job: int | None = None) -> tuple[bool, str]:
    """W100: park an update/restart behind the running job. Returns the (ok, result) the
    command loop reports to the CRM — `done`, with a result line that says when it runs.
    `cloud_job` (W108) = the CRM id is already known (a re-verify has no local jobs row)."""
    name = str(cmd.get("command"))
    _DEFERRED_CMD[0] = name
    cid = cloud_job if cloud_job is not None else _cloud_job_id(int(current_job))
    label = f"#{cid}" if cid is not None else f"local #{current_job}"
    result = f"deferred — will {name} after job {label} finishes"
    log.info("%s requested by the CRM while job %s is running on this machine — %s",
             name, label, result)
    return True, result


def _do_update(cloud: "CrmCloud", cmd_id: int | None) -> tuple[bool, str | None]:
    """"Update agent" (T209): pull main, reinstall deps, then exit — the supervisor loop
    (run-agent-loop.sh/.bat) restarts us on the new code. A job in flight is left to
    _requeue_orphans on the way back up (W100 defers the command so there is none).

    Shared by the command loop (`cmd_id` = the CRM command to close before exiting) and the
    deferred run at the job boundary (`cmd_id` None — the command was already closed as
    "deferred", so only the log says what happened). Returns (ok, result) only when it did
    NOT restart: every success path ends in `os._exit(0)`."""
    import subprocess
    import sys
    from webscraper.config import ROOT
    # W49 (Dell Vostro, 2026-08-31): the folder may not be a git checkout at
    # all — an installer/zip deployment has no .git, so every `git pull` here
    # died with "fatal: not a git repository: (NULL)" and the agent could
    # never be updated from the CRM again. Repair it in place rather than
    # reporting a dead end: init, point at origin, hard-check out main.
    # Safe because data/ and .env are gitignored, so the SQLite DB, the
    # WhatsApp profiles and CRM_AGENT_TOKEN all survive.
    import os
    tag = "update" if cmd_id is not None else "deferred update"
    result: str | None = None
    repair_failed = None
    is_repo = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=ROOT,
                             capture_output=True, text=True).returncode == 0
    if not is_repo:
        log.warning("%s: %s is not a git checkout - repairing it in place", tag, ROOT)
        repo = os.getenv("WEBSCRAPER_REPO") or "https://github.com/hardikvij195/web-scraper.git"
        for step in (["git", "init", "-q"],
                     ["git", "remote", "add", "origin", repo],
                     ["git", "fetch", "-q", "origin", "main"],
                     ["git", "checkout", "-f", "-B", "main", "origin/main"]):
            r = subprocess.run(step, cwd=ROOT, capture_output=True, text=True, timeout=300)
            # `remote add` fails harmlessly when a remote already exists.
            if r.returncode != 0 and step[1] != "remote":
                repair_failed = (f"could not repair the checkout ({step[1]}): "
                                 f"{(r.stderr or r.stdout).strip()[:160]}")
                break
        if repair_failed:
            log.error("%s: %s", tag, repair_failed)
            result = repair_failed
        else:
            log.info("%s: checkout repaired - continuing with the normal update", tag)

    before = "" if repair_failed else subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
        capture_output=True, text=True).stdout.strip()
    # W47: a detached HEAD (submodule checkout, or a clone that ended up off
    # its branch — the Dell Vostro, 2026-08-27) makes `git pull` refuse with
    # "You are not currently on a branch". Same cure as the installer: put the
    # checkout on main tracking origin/main first.
    on_branch = repair_failed is not None or subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"], cwd=ROOT,
        capture_output=True, text=True).returncode == 0
    log.info("%s: on %s (%s) - pulling origin/main", tag, before,
             "branch" if on_branch else "detached HEAD, re-attaching to main first")
    if not on_branch:
        subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT,
                       capture_output=True, text=True, timeout=120)
        subprocess.run(["git", "checkout", "-q", "-B", "main", "origin/main"], cwd=ROOT,
                       capture_output=True, text=True, timeout=60)
    pull = (subprocess.run(["git", "pull", "--ff-only"], cwd=ROOT,
                           capture_output=True, text=True, timeout=120)
            if not repair_failed else None)
    if repair_failed:
        return False, result                      # `result` is already the reason
    if pull.returncode != 0:
        # W219 (CRM T1814, MI 2026-12-12 19:22): "fatal: Cannot fast-forward to multiple branches" (a
        # broken branch.main.merge in .git/config) left MI on 2.9.7 while the roll waited. Same cure as
        # the W49 repair: hard check-out origin/main and re-point the upstream. data/ and .env are
        # gitignored, so nothing local is lost.
        log.warning("%s: git pull failed (%s) - resetting the checkout to origin/main", tag,
                    (pull.stderr or pull.stdout).strip().splitlines()[-1][:160] if (pull.stderr or pull.stdout).strip() else "?")
        steps = (["git", "config", "--unset-all", "branch.main.merge"],
                 ["git", "fetch", "-q", "origin", "main"],
                 ["git", "checkout", "-f", "-B", "main", "origin/main"],
                 ["git", "branch", "--set-upstream-to=origin/main", "main"])
        last = None
        for step in steps:
            last = subprocess.run(step, cwd=ROOT, capture_output=True, text=True, timeout=300)
            if last.returncode != 0 and step[1] not in ("config", "branch"):
                break
        else:
            last = None
        if last is None:
            pull = subprocess.CompletedProcess(pull.args, 0, stdout="reset to origin/main", stderr="")
    if pull.returncode != 0:
        result = f"git pull failed: {(pull.stderr or pull.stdout).strip()[:200]}"
        # W48: say it in the CRM log too - the dialog used to spin with nothing to read.
        log.error("%s: %s", tag, result)
        return False, result
    log.info("%s: pulled - %s", tag, (pull.stdout or "").strip().splitlines()[-1][:120]
             if pull.stdout.strip() else "up to date")
    log.info("%s: pip install -r requirements.txt ...", tag)
    pip = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
                         cwd=ROOT, capture_output=True, text=True, timeout=600)
    if pip.returncode != 0:
        log.warning("%s: pip install reported %s", tag, (pip.stderr or pip.stdout).strip()[-200:])
    after = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                           capture_output=True, text=True).stdout.strip()
    result = f"already on {after}" if after == before else f"updated {before} → {after}, restarting"
    log.info("%s: %s", tag, result)
    # W178 (DELL 2026-10-07 11:51Z): the pull had already put 2.4.9 on disk when the
    # command_done POST died on a DNS blip (getaddrinfo failed) — the exception skipped
    # os._exit, the agent kept running the OLD code for 20 min and the CRM showed
    # `cmd update/running`. The restart is unconditional now: ack (retried once), then exit.
    try:
        if cmd_id is not None:
            _ack_command_done(cloud, int(cmd_id), True, result)
    finally:
        _exit_for_restart(cloud)
    return True, result                           # unreachable; keeps the signature honest


#: W178: one retry of the command_done POST after this many seconds before giving up.
ACK_RETRY_SEC = 5.0


def _ack_command_done(cloud: "CrmCloud", cmd_id: int, ok: bool, result: str | None) -> bool:
    """W178: close a restart-class command on the CRM, retrying once after ACK_RETRY_SEC.
    Never raises — the caller restarts either way; on a double failure it logs that the
    next heartbeat (which carries `agent_version`) is what will tell the CRM."""
    for attempt in (1, 2):
        try:
            cloud.command_done(cmd_id, ok, result)
            return True
        except Exception as e:                    # network / DNS / 5xx — all the same here
            if attempt == 1:
                log.warning("ack to CRM failed (%s) — retrying once in %ds", e, int(ACK_RETRY_SEC))
                time.sleep(ACK_RETRY_SEC)
            else:
                log.warning("ack to CRM failed (%s) — restarting anyway, the next heartbeat "
                            "carries the new version", e)
    return False


def _exit_for_restart(cloud: "CrmCloud") -> None:
    """W178: the one self-restart path for `update` / `restart`: ship the agent log (best
    effort), close the browsers, exit 0 — the supervisor loop (run-agent-loop.sh/.bat)
    brings us back on the code now on disk. Monkeypatched by the tests."""
    import os as _os
    try:
        if _CRM_LOG:
            _ship_agent_logs(cloud, _CRM_LOG[0])
    except Exception as e:
        log.debug("agent log ship before restart failed: %s", e)
    _close_browsers(); _os._exit(0)


def _do_restart(cloud: "CrmCloud", cmd_id: int | None) -> None:
    """W46: plain restart from the CRM — no pull. Same exit path as update; the supervisor
    loop brings us back and _requeue_orphans resumes anything left mid-run. `cmd_id` None =
    the deferred run (W100), whose command was already closed as "deferred"."""
    log.info("restart requested by the CRM" if cmd_id is not None
             else "deferred restart: this machine's job has finished — restarting now")
    try:
        if cmd_id is not None:
            _ack_command_done(cloud, int(cmd_id), True, "restarting")   # W178: never blocks the exit
    finally:
        _exit_for_restart(cloud)


#: W115 (CRM T646): opt-in (default ON) self-update. The fleet stayed on 1.9.3 while 1.9.4
#: was already out — nothing ever asked a machine to check for itself, only a human pressing
#: "Update agent" in the CRM did. Checked at every job boundary and, while idle, at most once
#: every SELF_UPDATE_CHECK_SEC — never more often, `git fetch` + a subprocess is not free.
SELF_UPDATE_CHECK_SEC = 1800.0
_last_self_update_check = [0.0]


def _self_update_enabled() -> bool:
    import os
    return (os.getenv("WEBSCRAPER_AUTO_UPDATE") or "1").strip().lower() not in ("0", "false", "no", "off")


def _version_tuple(v: str) -> tuple:
    out = []
    for p in (v or "").strip().split("."):
        try:
            out.append(int(p))
        except ValueError:
            out.append(0)
    return tuple(out)


def _remote_version() -> str | None:
    """origin/main's VERSION file via a cheap `git fetch` + `git show` — never checks
    anything out itself, so it cannot disturb a job that starts while this runs."""
    import subprocess
    from webscraper.config import ROOT
    try:
        fetch = subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT,
                               capture_output=True, text=True, timeout=30)
        if fetch.returncode != 0:
            log.debug("self-update: git fetch failed: %s", (fetch.stderr or "").strip()[:200])
            return None
        show = subprocess.run(["git", "show", "origin/main:VERSION"], cwd=ROOT,
                              capture_output=True, text=True, timeout=15)
        if show.returncode != 0:
            return None
        return show.stdout.strip()
    except Exception:                                             # noqa: BLE001
        log.debug("self-update: version check failed", exc_info=True)
        return None


#: W128: env names that were actually set FROM the cloud `config()` map when the agent
#: started (i.e. the var was not already present in the local `.env`/process env — see
#: the one-time apply loop in `run_agent`). Local always wins, so `_refresh_cloud_config`
#: below only ever overwrites names in this set, never a var the machine set for itself.
_CLOUD_ENV: set[str] = set()

#: W128: per-machine tuning knobs the periodic refresh is allowed to update live (a
#: restart-free way to pick up a lowered `MAX_INFLIGHT__<DEVICE>` etc. from the CRM
#: Systems tab). Anything else pulled from cloud config still only applies once, at start.
_CONFIG_REFRESH_PREFIXES = (# W212: AI research keys / order / models — a key added on the CRM (Lead Finder ->
                            # AI APIs) reached an agent only at its next restart, so research kept
                            # failing on a capped provider while a working key sat unused.
                            "AI_RESEARCH_", "GROQ_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY",
                            "CEREBRAS_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY",
                            "AGENT_LOOP_WATCHDOG_SEC", "MAX_INFLIGHT__", "WA_PARALLEL__", "WA_DELAY__", "WA_WINDOW__",
                            # T793: per-machine memory knobs, same live-refresh path
                            "WA_RELAUNCH__", "MAPS_RELAUNCH__", "ENRICH_IDLE__",
                            # W135 (CRM T1011): stage-gate slots per machine
                            "ENRICH_SLOTS__", "WA_SLOTS__", "MAPS_SLOTS__",   # W217: parallel Maps jobs
                            # W181: per-machine Chrome diet switches (read at the next launch)
                            "MAPS_BLOCK_ASSETS__", "CHROME_LEAN_ARGS__",
                            # W183: Chrome Job Object RAM cap (read at the next launch)
                            "CHROME_JOB_MEM_MB",
                            # W184: per-machine WhatsApp OFF switch (`wa_off__<device>`)
                            "WA_OFF",
                            # W202 (T1464): owner-approved third-party exe names to stop (`proc_kill__<device>`)
                            "PROC_KILL__",
                            # W186: per-machine manual lane pause (`lane_pause__<device>`)
                            "LANE_PAUSE",
                            # W194 (CRM T1344-b): per-machine memory start limit (`memory_start_max_pct__<device>`)
                            "MEMORY_START_MAX_PCT__",
                            # W200 (CRM T1440): parallel websites per job + pooled WhatsApp idle close
                            "ENRICH_CONCURRENCY__", "WA_KEEP_OPEN_IDLE_MIN",
                            # W205 (CRM T1472): in-app WhatsApp checks + audit cadence + pipelining
                            "WA_INAPP",
                            # W213 (CRM T1493): unknown re-tries on/off (`wa_reverify_unknown`) — was read only at start,
                            # so turning it on left a re-verify of unknown numbers finishing with 0 checks
                            "WA_REVERIFY_UNKNOWN",
                            # W215 (CRM T1557): per-number cap / cooldown / numbers list
                            "WA_NUMBER_",
                            # W216 (CRM T1580): long pauses + passive chat browsing
                            "WA_LONG_PAUSE", "WA_IDLE_ACTIVITY")

#: W186: the lane-pause knob alone is re-read this often (the CRM switch should bite within ~1 min;
#: the other knobs keep the 5-min cadence).
LANE_PAUSE_REFRESH_SEC = 45.0
_last_pause_refresh = [0.0]

#: How often the main loop re-fetches cloud config for the knobs above.
CONFIG_REFRESH_SEC = 300.0
_last_config_refresh = [0.0]


def _refresh_cloud_config(cloud: "CrmCloud", *, force: bool = False) -> None:
    """W128: re-fetch `cloud.config()` at most every `CONFIG_REFRESH_SEC` and apply live
    changes to the per-machine knobs in `_CONFIG_REFRESH_PREFIXES` (device-upper-cased,
    e.g. `MAX_INFLIGHT__ASUS-LAPTOP`), so a value the owner changes on the CRM Systems tab
    (e.g. lowering the in-flight job cap on a low-RAM machine) takes effect within one
    refresh instead of needing a restart. Only ever overwrites a name in `_CLOUD_ENV`
    (came from the cloud at agent start) — a local `.env`/process value keeps winning,
    same rule as the one-time apply. A fetch failure never breaks the caller's loop."""
    from webscraper import pause
    now = time.monotonic()
    pause_only = False
    if pause.local_changed():
        _last_pause_refresh[0] = 0.0                              # W220: the button was just pressed here
    if not force and (now - _last_config_refresh[0]) < CONFIG_REFRESH_SEC:
        if now - _last_pause_refresh[0] < LANE_PAUSE_REFRESH_SEC:
            return
        pause_only = True                                         # W186: only LANE_PAUSE* this time
    else:
        _last_config_refresh[0] = now
    _last_pause_refresh[0] = now
    pause.push_to_crm(cloud)                                      # W220
    fetched_at = time.time()
    try:
        cfg = cloud.config()
    except httpx.HTTPError as e:
        log.warning("config refresh failed (keeping current values): %s", e)
        return
    except Exception as e:                                        # noqa: BLE001
        log.warning("config refresh failed (keeping current values): %s", e)
        return
    _apply_lane_pause_removed(cfg)
    for k, v in cfg.items():
        env = k.upper()
        if not v or not env.startswith(_CONFIG_REFRESH_PREFIXES):
            continue
        if pause_only and not env.startswith("LANE_PAUSE"):
            continue
        if env not in _CLOUD_ENV:
            # A knob the CRM did not have at agent start (a key added today, e.g.
            # `max_inflight__<device>`): adopt it now IF nothing local owns that name,
            # and remember it as cloud-owned. A local `.env` value still keeps winning.
            if os.environ.get(env):
                continue
            _CLOUD_ENV.add(env)
        if os.environ.get(env) != v:
            log.info("config: %s changed by cloud refresh (%r -> %r)", env, os.environ.get(env), v)
            os.environ[env] = v
    _apply_machine_pause(fetched_at)
    _apply_stage_slots()


def _apply_machine_pause(fetched_at: float) -> None:
    """W220 (CRM T1843): keep data/agent.paused in step with `lane_pause__<device>`. Never raises."""
    try:
        from webscraper import pause
        from webscraper.lanes import _device_env, parse_lane_pause
        lanes = parse_lane_pause(_device_env("LANE_PAUSE"), os.getenv("LANE_PAUSE"))
        pause.apply_crm({"discovery", "enrichment"} <= lanes, fetched_at)
    except Exception:                                             # noqa: BLE001
        log.warning("could not apply the machine pause", exc_info=True)


def _apply_lane_pause_removed(cfg: dict) -> None:
    """W186: a cloud-owned LANE_PAUSE* var whose row was deleted on the CRM (an empty value deletes
    the row) is cleared here — the refresh otherwise only ever sets names, so an unpause by deletion
    would never reach a running agent. A local `.env` value (not in `_CLOUD_ENV`) stays."""
    present = {str(k).upper() for k, v in cfg.items() if v}
    for env in [e for e in _CLOUD_ENV if e.startswith("LANE_PAUSE") and e not in present]:
        if os.environ.get(env):
            log.info("config: %s removed on the CRM — lane pause cleared", env)
            os.environ[env] = ""


def _apply_stage_slots() -> None:
    """W135: resize the live stage gates from `enrich_slots__<device>` / `wa_slots__<device>`
    (+ `wa_parallel__<device>`) now in the environment. Never raises."""
    try:
        from webscraper.lanes import apply_stage_slots
        apply_stage_slots()
    except Exception:                                             # noqa: BLE001
        log.debug("stage slot refresh failed", exc_info=True)


def _maybe_self_update(cloud: "CrmCloud", *, force: bool = False) -> None:
    """Queue the exact same deferred `update` W100 already runs at the next job boundary
    (`_run_deferred` / `_do_update`), if origin/main's VERSION is ahead of this machine's
    own. Never runs an update itself — it only ever sets `_DEFERRED_CMD`, the same slot a
    CRM-sent `update` command fills, so "never while a job runs" and "at the job boundary"
    are exactly `_run_deferred`'s own guards, not a second copy of them here."""
    if not _self_update_enabled() or _DEFERRED_CMD[0] is not None:
        return                                    # disabled, or an update/restart is already queued
    now = time.monotonic()
    if not force and (now - _last_self_update_check[0]) < SELF_UPDATE_CHECK_SEC:
        return
    _last_self_update_check[0] = now
    from webscraper.config import ROOT
    try:
        local = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return
    remote = _remote_version()
    if not remote or _version_tuple(remote) <= _version_tuple(local):
        return
    log.info("self-update: origin/main is on %s, this machine is on %s — queuing an update "
             "for the next job boundary", remote, local)
    _DEFERRED_CMD[0] = "update"


def _run_deferred(cloud: "CrmCloud") -> bool:
    """W100: at the job boundary, run the update/restart that was parked behind the job.

    Called from the agent's main loop after `_tick` (so the finished job's final status and
    leads have been pushed to the CRM first). Waits while a job is still running or while
    the command slot is busy (a wa_login QR window must not be killed either). The slot is
    cleared BEFORE running, so a failed pull is reported once and never retried on its
    own — pressing Update agent again on the now-idle machine runs it immediately.
    Returns True when it took the deferred command."""
    name = _DEFERRED_CMD[0]
    if name is None:
        return False
    if getattr(srv.worker, "current_job", None) is not None:
        return False
    if _cmd_thread is not None and _cmd_thread.is_alive():
        return False
    if _reverify_busy() is not None:              # W108: a re-verify is a running job too
        return False
    _DEFERRED_CMD[0] = None                       # taken — never run twice
    log.info("deferred %s: this machine's job has finished — running it now", name)
    if name == "restart":
        _do_restart(cloud, None)
        return True
    ok, result = _do_update(cloud, None)
    if not ok:
        log.error("deferred update failed: %s — press Update agent again on the CRM", result)
        if _CRM_LOG:
            try:
                _ship_agent_logs(cloud, _CRM_LOG[0])
            except Exception:                                     # noqa: BLE001
                pass
    return True


def _idle_sleep(cloud, kind: str, seconds: float) -> None:
    """W92 (CRM T530): sleep `seconds` but look for a CRM command every IDLE_COMMAND_POLL_SEC (T1348; was 1 s). The idle
    loop slept the whole `poll_sec` (5–15 s) between polls, so a Re-link / Reset / Start
    pressed on the Systems card waited that long before the machine even noticed."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(IDLE_COMMAND_POLL_SEC, left))
        if kind == "crm":
            try:
                _poll_command(cloud, force=True)
            except Exception:                                     # noqa: BLE001
                log.debug("command poll failed", exc_info=True)


def _poll_command(cloud: "CrmCloud", force: bool = False) -> None:
    """T202 - run a CRM-requested out-of-band command on this machine.

    `wa_login <label>` opens WhatsApp Web HEADED here (the browser window appears on this
    machine's screen - the agent runs on the user's PC/Mac, so that is where the QR must
    be scanned). Runs in its own thread so job polling continues; when it ends the
    self-check is re-sent on the next `jobs` call so the CRM health panel flips green
    without waiting the usual 5 minutes."""
    import threading
    global _cmd_thread, _cmd_started, _cmd_id
    if _cmd_thread is not None and _cmd_thread.is_alive():
        if not _cmd_stuck(_cmd_started, time.monotonic(), True):
            return
        log.error("command thread stuck for %ds — abandoning it so later commands can run",
                  int(time.monotonic() - _cmd_started))
        if _cmd_id is not None:
            try:
                cloud.command_done(int(_cmd_id), False, f"abandoned after {int(CMD_MAX_SEC)}s — restart the agent on this machine")
            except Exception:                                     # noqa: BLE001
                pass
    _cmd_thread = None
    _cmd_id = None
    if not force and _command_hint_says_idle():
        return                                  # T1348-b: the last CRM reply said nothing is waiting
    try:
        cmd = cloud.command()
    except (httpx.HTTPError, ValueError):
        return
    if not cmd:
        return

    def _run() -> None:
        global DEVICE_NAME
        ok, result = False, None
        try:
            _cur_job = getattr(srv.worker, "current_job", None)
            _rv_job = _reverify_busy()
            if _should_defer(cmd, _cur_job):
                # W100 (CRM T538): update/restart wait for the running job — see
                # _DEFERRED_CMD. Reported as done by the `finally` below; the main loop's
                # _run_deferred executes it once the worker frees.
                ok, result = _defer_command(cmd, int(_cur_job))
            elif _should_defer(cmd, _rv_job):
                # W108: a re-verify is a running job too — an exit here would kill it mid-run.
                ok, result = _defer_command(cmd, int(_rv_job), cloud_job=int(_rv_job))
            elif cmd["command"] == "wa_login":
                from webscraper import wa_verify
                label = (cmd.get("arg") or "").strip()
                _named: list[str] = []
                if not label:
                    # W198 (CRM T1391): an unnamed wa_login used to (re)create `main` — the deleted account
                    # that came back on 1 - PC. `main` is only the default on a machine with no account.
                    try:
                        _named = [str(a["name"]) for a in Store().list_wa_accounts()]
                    except Exception:                             # noqa: BLE001
                        _named = []
                    label = "" if _named else "main"
                if not label:
                    ok, result = False, ("wa_login needs an account name on this machine (it has: "
                                         f"{', '.join(_named)}) — no unnamed 'main' account is created")
                    log.warning("CRM wa_login with no account name refused (W198): %s", result)
                else:
                    log.info("CRM asked for wa-login %r - opening WhatsApp Web, scan the QR", label)
                    # W142: a running job no longer blocks the login — the lane pauses this account.
                    from webscraper.lanes import wa_off as _wa_off_fn
                    if _wa_off_fn():
                        log.warning("wa_login %r while WhatsApp is switched off on this machine (wa_off, W184) — "
                                    "linking by hand; jobs still send WhatsApp checks elsewhere", label)
                    ok = wa_verify.login(label, busy=_wa_busy(_cur_job, _rv_job))
                    result = (f"linked {label}" if ok
                              else wa_verify.LAST_LOGIN_RESULT.get(label) or "timed out waiting for the QR scan (2 min)")
            elif cmd["command"] == "wa_reset":
                # W91: wipe one account's profile + row so the next login is a clean QR.
                from webscraper import wa_verify
                ok, result = wa_verify.reset_account(
                    (cmd.get("arg") or "").strip(),
                    busy=_wa_busy(_cur_job, _rv_job))
            elif cmd["command"] in ("wa_unlink", "wa_delete"):
                # W110 (CRM T592): unlink = log the account out of WhatsApp Web (the phone's
                # Linked devices loses it; the profile stays, not linked). delete = unlink,
                # then wipe profile + row with no new QR (deletes even if the logout fails).
                from webscraper import wa_verify
                fn = wa_verify.unlink_account if cmd["command"] == "wa_unlink" else wa_verify.delete_account
                ok, result = fn((cmd.get("arg") or "").strip(),
                                busy=_wa_busy(_cur_job, _rv_job))
            elif cmd["command"] == "wa_rename":
                # W80: "<old>><new>" — rename a WhatsApp account (profile dir + store row).
                # The wa_login branch imports wa_verify locally, which makes the name
                # function-local for EVERY branch — so this one must import it too, or it
                # dies with "cannot access local variable 'wa_verify'" (2 - MAC, 2026-09-09).
                from webscraper import wa_verify
                arg = (cmd.get("arg") or "").strip()
                old_name, _, new_name = arg.partition(">")
                ok, result = wa_verify.rename_account(
                    old_name, new_name,
                    busy=_wa_busy(_cur_job, _rv_job))
            elif cmd["command"] == "rename":
                # The CRM already renamed its row + repointed jobs; from the next call on
                # this machine must heartbeat under the new label, and keep it after reboot.
                new = (cmd.get("arg") or "").strip()[:120]
                if new:
                    _remember_device_name(new)
                    DEVICE_NAME = new
                    __import__("os").environ["HVT_AGENT_DEVICE"] = new   # W181b
                    ok, result = True, f"now reporting as {new}"
                else:
                    result = "empty name"
            elif cmd["command"] == "verify_folder":
                v = _inspect_folder(cmd.get("arg") or "")
                log.info("verify folder %s: %s", v["path"] or "?", v["text"])
                ok, result = v["ok"], f"{v['path']}: {v['text']}" if v["path"] else v["text"]
            elif cmd["command"] == "relocate":
                v = _inspect_folder(cmd.get("arg") or "")
                if not v["ok"]:
                    result = f"{v['path']}: {v['text']}" if v["path"] else v["text"]
                elif "current folder" in v["text"]:
                    ok, result = True, "already running from that folder"
                else:
                    log.info("CRM asked to relocate to %s (%s)", v["path"], v["text"])
                    result = _relocate(v["path"], DEVICE_NAME)
                    log.info("relocate: %s", result)
                    ok = True
                    cloud.command_done(int(cmd["id"]), True, result)
                    if _CRM_LOG:
                        _ship_agent_logs(cloud, _CRM_LOG[0])
                    # The installer kills this process in its step 5 anyway; leave cleanly
                    # now so the loop in the OLD folder does not restart us meanwhile.
                    time.sleep(2)
                    import os as _os
                    _close_browsers(); _os._exit(0)
            elif cmd["command"] == "checks":
                # "Re-check" (T220): run the self-check NOW and narrate every line to the
                # device log, shipped before command_done so the CRM's re-check dialog
                # can show them live. The report itself rides on the next poll (≤5 s).
                from .healthcheck import run_checks
                log.info("self-check requested by the CRM - running checks")
                rep = run_checks()
                rep["running_git"] = RUNNING_GIT
                fine = 0
                for name, c in rep.get("checks", {}).items():
                    tag = "OK" if c["ok"] else ("opt" if c.get("optional") else "FAIL")
                    fine += 1 if c["ok"] else 0
                    line = f"check {name:<12} {tag:<4} {c['detail']}"
                    if not c["ok"] and c.get("fix"):
                        line += f"  -> {c['fix']}"
                    (log.info if c["ok"] else log.warning)(line)
                total = len(rep.get("checks", {}))
                log.info("self-check done: %d/%d fine, agent %s (%s), %s, python %s, root %s",
                         fine, total, rep.get("version"), rep.get("git"), rep.get("os"),
                         rep.get("python"), rep.get("root"))
                if _CRM_LOG:
                    _ship_agent_logs(cloud, _CRM_LOG[0])
                ok = True
                result = f"self-check: {fine}/{total} fine" + ("" if rep.get("ok") else " (required check failing)")
            elif cmd["command"] == "update":
                # "Update agent" (T209) — body in _do_update (W100 shares it with the
                # deferred run). Exits the process on success; returns only on failure.
                ok, result = _do_update(cloud, int(cmd["id"]))
            elif cmd["command"] == "start":
                # W58 — leave standby. A no-op when the agent is already working, so
                # pressing Start on a healthy machine is harmless.
                was = _STANDBY[0]
                _STANDBY[0] = False; _STANDBY_BY_TOKEN[0] = False
                cloud._checks_sent_at = 0.0
                ok = True
                result = "agent started" if was else "agent was already running"
                log.info("start requested by the CRM: %s", result)
            elif cmd["command"] == "stop":
                # W58: the default Stop PARKS the agent — see _STANDBY. It keeps
                # heartbeating and asking for commands, so the CRM can start it again;
                # the CRM turns the machine's `enabled` switch off at the same time, so
                # it is offered no work while parked.
                #
                # `arg == "release"` is the old W50 behaviour, and the only reason it
                # still exists: to free the folder so it can be moved or deleted
                # ("folder is still in use"). That one drops a sentinel the supervisor
                # honours, unloads the autostart job and exits — nothing is left
                # polling, so it can only be started on the machine itself.
                import os as _os
                import subprocess as _sp
                import sys as _sys
                from webscraper.config import ROOT
                if _stop_parks(cmd.get("arg"), _sys.platform):
                    # W75: park the LOOP and stop the WORK. Parking alone left the worker
                    # thread running its local job: _close_browsers() killed the Chromes,
                    # the lanes' Relauncher brought them straight back, and the Mac kept
                    # checking UK clinic numbers on a job the CRM already called cancelled
                    # — "I stopped the agent, still it is opening and checking WA"
                    # (2026-09-08, 17:27:58: "parked" and "relaunching" in the same second).
                    # The lanes poll stop_requested every batch; set it first, then close.
                    try:
                        # W101: this thread has no `store` of its own (the loop's one
                        # lives in run_agent, and sqlite connections are thread-bound
                        # anyway) — the old `store.update_job` here was a NameError
                        # swallowed by the except below, so a park never flagged the
                        # job and the lanes only stopped once the CRM's cancel came
                        # back through cloud.progress(). Open one like _cloud_job_id.
                        # W122: every job in flight, not just the single "current" one.
                        for cur in getattr(srv.worker, "inflight_jobs", lambda: [])():
                            _st = Store()
                            try:
                                _st.update_job(int(cur), stop_requested=1,
                                               message="stopped — the agent was parked from the CRM")
                                _st.log(int(cur), "job", "stopped: the agent was parked from the CRM", level="warn")
                            finally:
                                _st.close()
                    except Exception:                             # noqa: BLE001
                        log.debug("could not flag the running job on stop", exc_info=True)
                    _stop_reverify("parked")                     # T596: a re-verify has no local job
                    _close_browsers()
                    _STANDBY[0] = True; _STANDBY_BY_TOKEN[0] = False   # W193: a manual Stop stays parked
                    cloud._checks_sent_at = 0.0
                    ok = True
                    result = "agent stopped — parked, press Start in the CRM to run it again"
                    if str(cmd.get("arg") or "").strip().lower() == "release":
                        result += " (macOS never locks the folder, so autostart was left loaded)"
                    log.info("stop requested by the CRM: %s", result)
                    # `finally` below reports it; the release path cannot use that, which
                    # is why it calls command_done itself before exiting the process.
                    return
                notes = []
                try:
                    (ROOT / "data").mkdir(exist_ok=True)
                    (ROOT / "data" / "agent.stop").write_text(
                        "stopped by the CRM at " + time.strftime("%Y-%m-%d %H:%M:%S") + "\n",
                        encoding="utf-8")
                    notes.append("supervisor loop will not restart it")
                except Exception as e:                      # noqa: BLE001
                    notes.append(f"could not write the stop sentinel ({e})")
                if _sys.platform == "win32":
                    r = _sp.run(["schtasks", "/Change", "/TN", "HVT Lead Finder Agent", "/DISABLE"],
                                capture_output=True, text=True)
                    notes.append("autostart disabled" if r.returncode == 0
                                 else "autostart task left enabled (needs admin)")
                    boot_out = None
                else:
                    # T596: macOS never gets here (_stop_parks) — its old `launchctl bootout`
                    # left nothing polling, so no CRM command could ever reach the Mac again.
                    boot_out = None
                    notes.append("autostart not managed on this OS")

                # Report BEFORE touching launchd: `bootout` tears down the whole job,
                # this process included, so anything after it may never run. The CRM
                # would then sit on "running" for a command that did happen.
                result = "agent stopped — " + "; ".join(notes)
                ok = True
                log.info("stop requested by the CRM: %s", result)
                cloud.command_done(int(cmd["id"]), True, result)
                if _CRM_LOG:
                    _ship_agent_logs(cloud, _CRM_LOG[0])
                _close_browsers()
                if boot_out:
                    try:
                        _sp.run(["launchctl", "bootout", boot_out], capture_output=True,
                                text=True, timeout=20)
                    except Exception as e:                  # noqa: BLE001
                        log.warning("launchctl bootout failed: %s — run "
                                    "'launchctl bootout %s' on the machine", e, boot_out)
                time.sleep(1)
                _os._exit(0)
            elif cmd["command"] == "restart":
                # W46: plain restart, no pull — body in _do_restart (W100 shares it).
                _do_restart(cloud, int(cmd["id"]))
            elif cmd["command"] in _remote_access.COMMANDS:
                # W214 (CRM T1555): RustDesk + always-on Claude. The arg (remote_setup's RustDesk
                # password) goes to the script's env only; the result comes back redacted.
                ok, result = _remote_access.run(cmd["command"], cmd.get("arg"), device=DEVICE_NAME)
            else:
                result = f"unknown command {cmd['command']}"
                log.error("command %s: unknown on agent %s - Update agent first", cmd["command"], AGENT_VERSION if 'AGENT_VERSION' in globals() else '?')
        except Exception as e:                                    # noqa: BLE001
            log.error("command %s failed: %s", cmd.get("command"), e)
            result = str(e)[:300]
        finally:
            cloud._checks_sent_at = 0.0          # re-send the self-check on the next tick
            if not ok and _CRM_LOG:
                try:
                    _ship_agent_logs(cloud, _CRM_LOG[0])   # the failure line lands before 'failed'
                except Exception:                               # noqa: BLE001
                    pass
            try:
                cloud.command_done(int(cmd["id"]), ok, result)
            except httpx.HTTPError as e:
                log.warning("command_done failed: %s", e)

    _cmd_thread = threading.Thread(target=_run, name="agent-command", daemon=True)
    _cmd_started = time.monotonic()
    _cmd_id = cmd.get("id")
    _cmd_thread.start()


#: W109: the Store of the slice thread running right now (unset on the re-verify's own
#: thread). The shared progress callback logs through it — never another thread's sqlite.
_SLICE_STORE = threading.local()


#: W195 (CRM T1387): how often a running re-verify looks for a WhatsApp account that could join it
#: (linked mid-job, or `wa_parallel__<device>` / `wa_slots__<device>` raised by the cloud refresh).
WA_JOIN_POLL_SEC = 30.0


def _wa_busy(cur_job: Any, rv_job: Any) -> bool:
    """W198: a CRM WhatsApp command pauses the account's lane (`with_lane_paused`) while a job OR a
    re-verify runs — a re-verify is not `srv.worker.current_job`, so its Chrome used to be yanked."""
    return cur_job is not None or bool(rv_job)


def _wa_logged_out(store: Store) -> set[str]:
    """W198: accounts last SEEN on the QR screen (`status='logged_out'`)."""
    try:
        return {str(r["name"]) for r in store.list_wa_accounts() if r.get("status") == "logged_out"}
    except Exception:                                             # noqa: BLE001
        return set()


#: W198 (CRM T1391): a running re-verify re-probes falsely disabled accounts this often.
WA_DISABLED_REPROBE_SEC = 300.0
#: W198: a slice that died on "database is locked" restarts on the same account up to this many times.
WA_SLICE_LOCK_RETRIES = 3


def _join_memory_ok() -> bool:
    """W195: a mid-job join launches one more WhatsApp Chrome — never past the W129/W194 start limit."""
    try:
        return not srv.memory_blocked()
    except Exception:                                             # noqa: BLE001
        return True


def _verify_slices(store: Store, targets: list[dict], accounts: list[str], onp, should_stop=None) -> dict:
    """W109: verify `targets` on `accounts` at once, one thread per account.

    W195 (CRM T1387): the threads share ONE queue (`wa_verify.WaFeed`) instead of fixed round-robin
    slices, so every session keeps checking until the job's numbers run out; every WA_JOIN_POLL_SEC a
    linked account not yet in use joins while `min(_wa_parallel(), linked)` allows more sessions and
    RAM is under the start limit. Each thread pins its account (`account=`, so two threads never share
    a Chrome profile) and opens its OWN Store on the same file — sqlite connections are not thread-safe.
    `onp` is shared and must already be locked by the caller. A session that fails takes only itself
    down; what it took but did not check goes back on the queue. All failing = the first error.
    """
    from webscraper import wa_verify
    from webscraper.lanes import _wa_parallel
    feed = wa_verify.WaFeed(targets)
    results: list[dict] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    # W187: a session whose account dies (logged out / needs relink / stuck syncing) hands over to a
    # spare enabled account right away; with none left the queue is finished on a surviving one after.
    spare = [a for a in store.enabled_wa_accounts() if a not in accounts]
    used: set[str] = set(accounts)           # W195: an account runs at most once per re-verify (+ the final pass)
    threads: list[threading.Thread] = []
    active: set[str] = set()                 # W198: accounts a session thread holds right now

    def stopped() -> bool:
        return bool(should_stop and should_stop())

    def run_slice(name: str) -> None:
        locks = 0
        while True:
            st = Store(store.path)
            _SLICE_STORE.st = st
            relock = False
            with lock:
                active.add(name)
            try:
                # W200 (CRM T1440): run on the account's POOLED worker — its browser stays open (and
                # synced) after this job for the next WhatsApp job on this machine.
                def _fn(wst, sess, _name=name):
                    _SLICE_STORE.st = wst
                    return wa_verify.verify_places(wst, feed, on_progress=onp, should_stop=should_stop,
                                                   job_id=None, account=_name, session=sess)
                box = wa_verify.POOL.run(name, _fn, lambda: Store(store.path), store.path)
                if "error" in box:
                    raise box["error"]
                results.append(box["result"])
            except sqlite3.OperationalError as e:
                # W198 (CRM T1391): "database is locked" (ASUS / DELL, 25 Oct) is contention, never the
                # account — the session restarts on the same account instead of ending the slice.
                if "locked" in str(e).lower() and locks < WA_SLICE_LOCK_RETRIES and not stopped():
                    locks += 1
                    relock = True
                    log.warning("re-verify session %s: database is locked — restarting it (%d/%d, W198)",
                                name, locks, WA_SLICE_LOCK_RETRIES)
                else:
                    errors.append(e)
                    log.warning("re-verify session %s failed: %s", name, e)
            except BaseException as e:                            # noqa: BLE001
                errors.append(e)
                log.warning("re-verify session %s failed: %s", name, e)
            finally:
                try:
                    alive = name in st.enabled_wa_accounts()
                except Exception:                                 # noqa: BLE001
                    alive = True
                try:
                    st.close()
                except Exception:                                 # noqa: BLE001
                    pass
                with lock:
                    active.discard(name)
            if relock and len(feed):
                time.sleep(2.0 * locks)
                continue
            if stopped() or alive or not len(feed):
                return            # queue done, stopped, or ended for a reason a new account would not fix
            with lock:
                nxt = spare.pop(0) if spare else None
                if nxt is not None:
                    used.add(nxt)
            if nxt is None:
                return
            log.warning("re-verify: %s dropped with %d number(s) still queued — %s takes over (W187)",
                        name, len(feed), nxt)
            name = nxt

    def start(name: str) -> None:
        t = threading.Thread(target=run_slice, args=(name,), name=f"reverify-wa-{len(threads)}", daemon=True)
        threads.append(t)
        t.start()

    for a in accounts:
        start(a)
    next_reprobe = time.monotonic() + WA_DISABLED_REPROBE_SEC
    mem_noted = 0.0
    while True:
        alive_ts = [t for t in threads if t.is_alive()]
        if not alive_ts:
            break
        alive_ts[0].join(WA_JOIN_POLL_SEC)
        if stopped() or not len(feed) or not any(t.is_alive() for t in threads):
            continue
        if time.monotonic() >= next_reprobe and _join_memory_ok():
            # W198 (CRM T1391): a re-verify runs for hours with no job boundary (no per-job probe), so a
            # falsely disabled account used to stay out all night. Probe the unproven ones here; one that
            # comes back joins on the next poll (W195). Profiles a running session holds are skipped.
            next_reprobe = time.monotonic() + WA_DISABLED_REPROBE_SEC
            try:
                from webscraper.lanes import reprobe_disabled
                with lock:
                    held = set(active)
                for a in reprobe_disabled(store, skip=held):
                    with lock:
                        used.discard(a)      # dropped earlier in THIS run (false disable) -> may rejoin
                    log.info("re-verify: %s re-enabled after a re-probe — it can join (W198)", a)
            except Exception:                                     # noqa: BLE001
                log.debug("re-verify: disabled-account re-probe failed", exc_info=True)
        # W195: a mid-job join — one new session per poll, so Chrome launches are staggered.
        try:
            linked = store.enabled_wa_accounts()     # this (calling) thread's own Store
            want = max(1, min(_wa_parallel(), len(linked)))
        except Exception:                                         # noqa: BLE001
            continue
        busy = sum(1 for t in threads if t.is_alive())
        out = _wa_logged_out(store)                  # W198: never join an account last seen on the QR screen
        with lock:
            cand = next((a for a in linked if a not in used and a not in out), None)
        if cand is None or busy >= want:
            continue
        if not _join_memory_ok():
            if time.monotonic() - mem_noted >= 600:  # W198: say why a linked account is not joining
                mem_noted = time.monotonic()
                log.info("re-verify: %s could join but RAM is over the start limit — waiting (W195/W198)", cand)
            continue
        with lock:
            if cand in used:
                continue
            used.add(cand)
            if cand in spare:
                spare.remove(cand)
        log.info("re-verify: %s joins the running job (%d session(s) -> %d, %d number(s) queued) (W195)",
                 cand, busy, busy + 1, len(feed))
        start(cand)
    capped = any(bool(r.get("capped")) for r in results)
    if len(feed) and not stopped() and not capped:
        healthy = store.enabled_wa_accounts()
        if healthy:
            log.warning("re-verify: %d number(s) left by ended session(s) — finishing them on %s", len(feed), healthy[0])
            run_slice(healthy[0])
    if errors and not results:
        raise errors[0]
    out = {k: sum(int(r.get(k, 0) or 0) for r in results)
           for k in ("yes", "no", "unknown", "checked", "no_number")}
    out["capped"] = any(bool(r.get("capped")) for r in results)
    out["dropped"] = 0 if (stopped() or out["capped"]) else len(feed)   # W191: numbers no account could finish
    return out


class _CloudLogBuffer:
    """W188 (CRM T1247-e): re-verify log lines straight to `lead_gen_job_logs` for the CLOUD job id.

    `_reverify_wa`'s lines used to go only onto the local mirror job's `job_logs` (shipped by
    `_ship_logs`) - a re-verify claimed by a machine with no mirror row (#21525) wrote its
    "-> ON WhatsApp" verdict lines nowhere, so `lead_gen_machine_output` / the owner's WA report saw
    zero WhatsApp work. Thread-safe (W109 slices); a failed POST keeps the lines for the next flush."""
    FLUSH_LINES = 10
    FLUSH_SEC = 15.0

    def __init__(self, cloud: Any, jid: int) -> None:
        self.cloud, self.jid = cloud, int(jid)
        self.rows: list[dict] = []
        self.lock = threading.Lock()
        self.last = time.monotonic()

    def add(self, lane: str, msg: str, level: str = "info") -> None:
        with self.lock:
            self.rows.append({"ts": now_iso(), "lane": lane, "level": level, "message": msg})
            due = len(self.rows) >= self.FLUSH_LINES or time.monotonic() - self.last >= self.FLUSH_SEC
        if due:
            self.flush()

    def flush(self) -> None:
        with self.lock:
            batch, self.rows = self.rows, []
            self.last = time.monotonic()
        if not batch:
            return
        try:
            self.cloud.logs(self.jid, batch)
        except Exception as e:                                    # noqa: BLE001 - a diary, never fatal
            log.warning("re-verify #%s: log ship failed (%d line(s) kept): %s", self.jid, len(batch), e)
            with self.lock:
                self.rows = (batch + self.rows)[-500:]


def _reverify_wa(cloud: "CrmCloud", store: Store, jid: int, leads_verify: bool = False) -> None:
    """W188 wrapper: run the re-verify, then file any log lines still buffered for the CRM."""
    buf = _CloudLogBuffer(cloud, jid)
    try:
        _reverify_wa_run(cloud, store, jid, leads_verify, buf)
    finally:
        buf.flush()


def _reverify_unknown() -> bool:
    """W199: `WA_REVERIFY_UNKNOWN__<DEVICE>` > `WA_REVERIFY_UNKNOWN` > on; 0 = a re-verify checks
    only never-checked numbers and leaves 'unknown' ones for a later run."""
    import os
    try:
        from webscraper.lanes import _device_env
        raw = _device_env("WA_REVERIFY_UNKNOWN")
    except Exception:                                             # noqa: BLE001
        raw = None
    raw = raw if raw is not None and str(raw).strip() else os.environ.get("WA_REVERIFY_UNKNOWN")
    return str(raw).strip().lower() not in ("0", "false", "no", "off") if raw is not None else True


def _reverify_wa_run(cloud: "CrmCloud", store: Store, jid: int, leads_verify: bool = False,
                     cloud_log: "_CloudLogBuffer | None" = None) -> None:
    """Verify an existing CRM job's numbers on WhatsApp and sync wa_verified back.
    No scraping/enriching — operates purely on the job's already-synced results.

    W51 / CRM T263 — `leads_verify`: the job targets CRM *leads*, not its own results. The
    Edge Function's `results` already returns one candidate per lead (`number`, `source=
    'leads'`, place_key = the lead id) and has applied the skip / force-recheck rule, so
    there is no `wa_candidates` expansion and no local skip here; `set_wa` writes the
    verdict onto the lead. Everything else (progress, lanes, logs) is the same lane."""
    from webscraper import wa_verify
    try:
        rows = cloud.results(jid)
    except httpx.HTTPError as e:
        log.warning("re-verify #%s: could not fetch results: %s", jid, e)
        cloud.done(jid, "error", "could not fetch results")
        return
    from webscraper.store import aggregate_wa, plus, wa_candidates
    if leads_verify:
        # One number per lead, decided server-side. A lead without a number is not a target.
        targets = [dict(r, source=r.get("source") or "leads") for r in rows if r.get("number")]
        already = 0
        total = len(targets)
        log.info("leads-verify #%s: %d lead(s) to check on WhatsApp", jid, total)
    else:
        # Only rows with a number AND not already decided — a 'yes'/'no' is final, re-checking
        # it wastes the daily cap. 'unknown'/null are re-tried. W26: every candidate number of
        # a place is checked (Maps phone + WhatsApp link — the CRM `results` action does not
        # carry `site_phones`, so website numbers are only covered by the live job, not here),
        # and the unit of progress is NUMBERS.
        targets = [r for r in rows if wa_candidates(r) and r.get("wa_verified") not in ("yes", "no")]
        # W199 (CRM T1393, owner 2026-10-25 "first check the never checked whatsapp numbers always"):
        # never-checked (NULL) numbers go first; an 'unknown' (already tried, inconclusive) is only
        # re-tried after them — and not at all while `WA_REVERIFY_UNKNOWN[__<DEVICE>]` = 0.
        if not _reverify_unknown():
            targets = [r for r in targets if not r.get("wa_verified")]
        targets.sort(key=lambda r: bool(r.get("wa_verified")))
        already = sum(1 for r in rows if r.get("wa_verified") in ("yes", "no"))
        total = sum(len(wa_candidates(r)) for r in targets)
    src_by_pk = {r["place_key"]: r.get("whatsapp_source") for r in targets}
    if already:
        log.info("re-verify #%s: skipping %d already-verified", jid, already)

    # A re-verify has exactly one phase, so it gets its ETA straight from the rolling
    # WhatsApp-check rate instead of the full job model. `None` (no history yet) is
    # passed through untouched — the CRM renders "estimating…" for it.
    started = time.monotonic()
    started_iso = datetime.now(timezone.utc).isoformat()
    # Read once, here: `wa_progress` also runs on W109 slice threads, which must never touch
    # this thread's sqlite connection.
    hist_rate = store.phase_rate("verifying_wa")

    def wa_progress(done: int, reason: str | None = None) -> dict:
        """`reason` set = the final picture: the lane ended with that token (completed /
        wa_daily_cap / ...). Without it the CRM saw a lane that never reported an ending
        and printed "Interrupted · the job stopped before this lane reported finishing"
        for a plain daily-cap stop (job #14, 2026-08-25)."""
        per = ((time.monotonic() - started) / done) if done >= 3 else hist_rate
        eta_sec = round(max(0, total - done) * per) if per else None
        src = "live" if done >= 3 else "history"
        ended = reason is not None
        if ended:
            eta_sec = None
        # A re-verify runs exactly one lane, so `lanes` is hand-built here rather than read
        # off a jobs row — there is no local job row for it (the work is driven straight off
        # the CRM's existing results). Same shape as eta.lanes() so the CRM renders it with
        # the same code path; the two idle lanes are reported 'disabled', not 'pending'.
        now_iso = datetime.now(timezone.utc).isoformat()
        wa_lane = {"key": "whatsapp", "label": eta.LANE_LABELS["whatsapp"],
                   "unit": eta.LANE_UNITS["whatsapp"],
                   "status": ("done" if reason == "completed" else "stopped") if ended else "running",
                   "done": done, "total": total, "total_is_min": False,
                   "eta_sec": eta_sec, "estimating": (eta_sec is None) and not ended, "rate_source": src,
                   "started_at": started_iso, "ended_at": now_iso if ended else None,
                   "ok": (reason == "completed") if ended else None, "reason": reason,
                   # W191: numbers left unchecked when the lane ended early — the CRM's finish trigger
                   # (lead_gen_jobs_mark_incomplete) reads it to keep the job Incomplete + follow up.
                   "pending": max(0, total - done) if ended and reason != "completed" else 0,
                   "ran_sec": round(time.monotonic() - started)}
        idle = [{"key": k, "label": eta.LANE_LABELS[k], "unit": eta.LANE_UNITS[k],
                 "status": "disabled", "done": 0, "total": None, "total_is_min": False,
                 "eta_sec": None, "estimating": False, "rate_source": "done",
                 "started_at": None, "ended_at": None, "ok": None, "reason": "disabled",
                 "ran_sec": None} for k in ("discovery", "enrichment")]
        return {"wa_verify_total": total, "wa_verify_done": done,
                "eta_sec": eta_sec, "phase_eta_sec": eta_sec,
                "estimating": (eta_sec is None) and not ended,
                "lanes": idle + [wa_lane],
                # W201 (CRM T1445): the phase closes with the lane. Its status was hard-coded
                # "running", so EVERY re-verify left `lead_gen_jobs.phase = 'verifying_wa'` with a
                # phase that said "running" for ever — even the final report. 12 jobs on 2 - MAC sat
                # in `incomplete` with a running WhatsApp phase (#22646, #22650, 2026-10-27) and the
                # CRM monitor never touches those. `reason` + `pending` say what was left.
                "phases": [{"key": "verifying_wa", "label": eta.LABELS["verifying_wa"],
                            "unit": eta.UNITS["verifying_wa"],
                            "status": wa_lane["status"],
                            "done": done, "total": total, "total_is_min": False,
                            "eta_sec": eta_sec, "lane": "whatsapp",
                            "estimating": (eta_sec is None) and not ended, "rate_source": src,
                            "reason": reason, "pending": wa_lane["pending"]}]}

    cloud.progress(jid, "verifying_wa", wa_progress(0))
    collected: dict[str, str] = {}
    # The CRM's Logs dialog reads the mirrored LOCAL job's job_logs; a re-verify has no
    # run of its own, so its lines go onto that job (T179).
    _lrow = store.conn.execute("SELECT id FROM jobs WHERE cloud_id=? ORDER BY id DESC LIMIT 1", (jid,)).fetchone()
    local_log_id = int(_lrow["id"]) if _lrow else None
    name_by_pk = {r["place_key"]: r for r in targets}

    def _jlog(msg: str, level: str = "info") -> None:
        if local_log_id is not None:
            try:
                (getattr(_SLICE_STORE, "st", None) or store).log(local_log_id, "whatsapp", msg, level)
            except Exception:                                     # noqa: BLE001
                pass
        elif cloud_log is not None:
            # W188: no mirror row here -> no `_ship_logs` for these lines; file them on the cloud job.
            cloud_log.add("whatsapp", msg, level)

    _jlog((f"leads-verify: checking {total} CRM lead(s) on WhatsApp" if leads_verify
           else f"re-verify: checking {total} number(s) on WhatsApp") + " — accounts: "
          f"{', '.join(store.enabled_wa_accounts()) or 'none'}"
          + (" · no daily cap" if settings.wa_daily_cap <= 0 else f" · cap {settings.wa_daily_cap}/day"))

    # Per-number verdicts per place (W26); the place-level picture is re-derived after
    # every check with the same rule the live lane uses (any yes → yes, all no → no).
    checks: dict[str, list[dict[str, Any]]] = {}
    # W191 (CRM T1260): the latest FULL set_wa row per place (verdict + number + wa_numbers delta) and
    # the places whose live flush failed — re-sent before ANY exit (incl. a session that died mid-run),
    # so no checked verdict is lost. Only the failed ones are re-sent: the wa_numbers delta carries
    # `checks: 1`, and re-sending a delivered one would count that look twice.
    last_upd: dict[str, dict[str, Any]] = {}
    unsent: set[str] = set()

    def _n_checked() -> int:
        return sum(len(v) for v in checks.values())

    # W109 (CRM T576): parallel slices all report through this one callback, and it mutates
    # `checks` / `collected` and talks to the CRM — one verdict at a time.
    _onp_lock = threading.Lock()
    # T596: park ("Stop agent") and a cancel from the CRM stop the run after the number in hand.
    # Before this nothing could: park only flagged the LOCAL job a re-verify does not have, the
    # CRM's cancel came back from progress() and was dropped, and the Mac's #6984 kept checking
    # until the process was killed with `stop release` (2026-09-12).
    own = _REVERIFY.get("stop") if _REVERIFY.get("job") == jid else None
    stop_ev = own if own is not None else threading.Event()
    stop_why: list = [None]

    def _onp(pk: str, status: str, num: str | None = None, source: str | None = None) -> None:
        checks.setdefault(pk, []).append({"number": num, "source": source, "verdict": status})
        agg, wa_num = aggregate_wa(checks[pk])
        collected[pk] = agg
        from webscraper.lanes import _wa_line
        r0 = name_by_pk.get(pk, {})
        _jlog(_wa_line(r0, status, num, source))
        upd: dict[str, Any] = {"place_key": pk, "wa_verified": agg}
        from webscraper import wa_verify as _wv                   # W215: which account made this check
        _by = _wv.LAST_CHECK_ACCOUNT.get(threading.get_ident())
        if _by:
            upd["wa_checked_by"] = _by
        # W104 (CRM T547): this run's verdict for THIS number, as a delta the Edge Function
        # merges into the lead's wa_numbers by number — `checks: 1` = "one more look
        # happened now". Without it the CRM never saw a second check from a re-verify, so a
        # number still undecided after two looks stayed "outstanding" for ever (T536 rule).
        if num:
            upd["wa_numbers"] = [{"number": plus(num), "source": source or "maps", "verdict": status, "checks": 1}]
        # Confirmed hit -> promote the verified number + mark source 'verified' (drops an
        # 'unverified' guess). Every number a miss on a guessed number -> clear it.
        # 'assumed_mobile' is the retired spelling of 'unverified' (2026-08-23); still
        # accepted here so rows written before the migration still clear correctly.
        # A CRM lead (leads_verify) keeps its number on a miss — the Edge Function only
        # records the verdict; a lead's phone is never a scraper guess to be cleared.
        if agg == "yes" and wa_num:
            upd["whatsapp_number"] = wa_num
            upd["whatsapp_source"] = "verified"
        elif agg == "no" and not leads_verify and src_by_pk.get(pk) in ("unverified", "assumed_mobile"):
            upd["whatsapp_number"] = None
            upd["whatsapp_source"] = None
        # W206 (CRM T1476): the verdict is registered as unsent BEFORE any CRM call and written
        # FIRST — a failed `progress` used to skip both, so that verdict reached the CRM only via the
        # end-of-run bulk flush (lost on any restart / early end). Progress follows the write.
        last_upd[pk] = upd
        unsent.add(pk)
        try:
            cloud.set_wa(jid, [upd])
            unsent.discard(pk)
        except httpx.HTTPError as e:
            log.warning("re-verify #%s: set_wa failed (kept for a re-send): %s", jid, e)
        # Flush after EVERY check so the CRM's progress bar + ✓/✗ badges move live.
        try:
            if cloud.progress(jid, "verifying_wa", wa_progress(_n_checked())) and not stop_ev.is_set():
                stop_why[0] = "cancelled"
                stop_ev.set()
        except httpx.HTTPError as e:
            log.warning("re-verify #%s: progress failed: %s", jid, e)

    def _flush_unsent() -> None:
        """W191: re-send every verdict whose live set_wa failed (full row, not just the verdict)."""
        with _onp_lock:
            rows = [last_upd[k] for k in list(unsent) if k in last_upd]
        # W206: in chunks — one 5,000-row set_wa (the old end-of-run bulk flush) ran past the Edge
        # Function's time limit, so none of it landed.
        for i in range(0, len(rows), SET_WA_CHUNK):
            part = rows[i:i + SET_WA_CHUNK]
            try:
                _crm_retry(lambda: cloud.set_wa(jid, part), f"re-verify #{jid}: re-send {len(part)} verdict(s)")
            except Exception as e:  # noqa: BLE001 — never let the safety net mask the real exit
                log.warning("re-verify #%s: re-sending %d verdict(s) failed: %s", jid, len(part), e)
                continue
            with _onp_lock:
                for r in part:
                    unsent.discard(r["place_key"])

    def onp(pk: str, status: str, num: str | None = None, source: str | None = None) -> None:
        with _onp_lock:
            _onp(pk, status, num, source)

    # W109 (CRM T576): one WhatsApp session per linked account, at once — the same ceiling
    # the live WhatsApp lane uses (W76: min(wa_parallel__<device>, linked accounts)). A
    # re-verify used to rotate every account on ONE thread: 20,868 leads on the PC's two
    # accounts read ~77 h; the Mac's four accounts sat idle but for one at a time.
    from webscraper.lanes import _wa_parallel
    accounts = store.enabled_wa_accounts()
    # W198 (CRM T1391): an account last seen on the QR screen never takes a start slot while a linked
    # one exists (W190 only sorted it last; `main` still got one of 4 slots on 1 - PC at 22:40).
    _out = _wa_logged_out(store)
    accounts = [a for a in accounts if a not in _out] or accounts
    n_par = max(1, min(_wa_parallel(), len(accounts)))

    def _run(tg: list[dict]) -> Any:
        # W195: parallel mode whenever this machine allows >1 session — with one account linked at the
        # start, an account linked later can still join the queue (the rotating path never could).
        if _wa_parallel() > 1 and accounts and len(tg) > 1:
            _jlog(f"{n_par} WhatsApp sessions in parallel — {', '.join(accounts[:n_par])}")
            log.info("re-verify #%s: %d parallel sessions (%s)", jid, n_par, ", ".join(accounts[:n_par]))
            return _verify_slices(store, tg, accounts[:n_par], onp, should_stop=stop_ev.is_set)
        # job_id=None → verify_places won't touch the local store's places (they aren't
        # here); `store` is still used for WA account rotation + daily caps.
        wa_verify.POOL.close_idle("single-session re-verify needs the profiles")   # W200
        return wa_verify.verify_places(store, tg, on_progress=onp, should_stop=stop_ev.is_set, job_id=None)

    try:
        res = _run(targets)
        # W206 (CRM T1476): the CRM keeps a FIRST 'no' undecided (T1441 trigger
        # lead_gen_results_wa_no_2x: wa_verified stays NULL, the number is tagged 'no_once') until a
        # second look. Without that look in the run, about half a pool job's checks never settled a
        # row and the job still ended 'done'. Every such number gets its second look here, at the end
        # of the queue (hours after the first on a big job), so the run leaves its rows decided.
        r0d = res if isinstance(res, dict) else {}
        if (not leads_verify and not stop_ev.is_set() and not r0d.get("capped")
                and not int(r0d.get("dropped", 0) or 0)):
            with _onp_lock:
                again = second_look_targets(checks, name_by_pk)
            if again:
                total += len(again)
                _jlog(f"second look: {len(again)} number(s) said 'no' once — checking them again "
                      f"(2 looks before a 'no', T1441)")
                log.info("re-verify #%s: second look for %d first-'no' number(s) (W206)", jid, len(again))
                res2 = _run(again)
                if isinstance(res2, dict):
                    res = {**r0d, "capped": bool(res2.get("capped")), "dropped": int(res2.get("dropped", 0) or 0)}
    except wa_verify.WaNotLoggedIn as e:
        # W191: the session died (all accounts logged out / relink / stuck syncing). Keep every verdict
        # already checked, then end like the live lane does — `wa_not_logged_in` with the rest still
        # pending — so the CRM marks the job Incomplete and its WhatsApp follow-up re-checks only the
        # numbers that never got a verdict (nothing unchecked is ever written as 'no').
        _flush_unsent()
        n_checked = _n_checked()
        n_left = max(0, total - n_checked)
        _jlog(f"WhatsApp session lost after {n_checked} number(s) — {n_left} left for a re-run: {e}",
              "warn")
        _crm_retry(lambda: cloud.progress(jid, "verifying_wa", wa_progress(n_checked, "wa_not_logged_in")),
                   f"re-verify #{jid}: session-lost progress")
        _crm_retry(lambda: cloud.done(jid, "done", f"WhatsApp session lost after {n_checked} numbers — "
                                                    f"{n_left} left: {e}"[:200]),
                   f"re-verify #{jid}: done (session lost)")
        return
    except Exception as e:  # noqa: BLE001
        log.exception("re-verify #%s failed", jid)
        _flush_unsent()
        cloud.done(jid, "error", str(e)[:200])
        return
    # Feed the rolling average so the next verify run can be estimated (W4).
    n_checked = _n_checked()
    store.record_phase_rate(None, "verifying_wa", n_checked, time.monotonic() - started)
    # W191: a place whose live flush failed goes again as its full row (number + history).
    # W201: and it may NOT abandon the run (`_flush_unsent` never raises).
    # W206 (CRM T1476): ONLY the unsent ones, chunked. The old flush re-sent every place's bare
    # verdict in one call: 5,000 rows ran the Edge Function past its time limit (none landed), and
    # where it did land a bare 'no' without its wa_numbers delta settled a first 'no' past the
    # 2-looks rule.
    _flush_unsent()
    capped = bool(res.get("capped")) if isinstance(res, dict) else False
    stopped = stop_ev.is_set()
    why = stop_why[0] or (_REVERIFY.get("why") if own is not None else None) or "parked"
    # W191: every slice's session died with places still unchecked (no healthy account left to
    # finish them) = a lost session, not a completed lane.
    dropped = int(res.get("dropped", 0) or 0) if isinstance(res, dict) else 0
    reason = "stopped" if stopped else ("wa_daily_cap" if capped else ("wa_not_logged_in" if dropped else "completed"))
    left = max(0, total - n_checked)
    # The phase MUST close, so this call retries like the other closing ones (W189) instead of being
    # dropped on one blip — a lost final report is how a phase stays "running" for days.
    try:
        _crm_retry(lambda: cloud.progress(jid, "verifying_wa", wa_progress(n_checked, reason)),
                   f"re-verify #{jid}: final progress")
    except httpx.HTTPError as e:
        log.warning("re-verify #%s: final progress failed: %s", jid, e)
    if stopped:
        _jlog(f"{'leads-verify' if leads_verify else 're-verify'} stopped ({why}): {n_checked} numbers checked, "
              f"{left} left", "warn")
        log.info("re-verify #%s: stopped (%s) after %d numbers", jid, why, n_checked)
        # A CRM cancel already closed the job there — a `done` now would overwrite "cancelled".
        # The Edge Function takes done|error only; a parked run did not finish, so: error.
        if why != "cancelled":
            cloud.done(jid, "error", f"stopped — the agent was parked from the CRM after {n_checked} numbers, "
                                     f"{left} left; re-run to finish")
        return
    msg = (f"WhatsApp daily cap reached ({settings.wa_daily_cap}/account/day) — {n_checked} numbers checked, "
           f"{left} left; re-run tomorrow or add another WhatsApp account (wa-login)") if capped else None
    _jlog(f"{'leads-verify' if leads_verify else 're-verify'} finished: {n_checked} numbers checked across "
          f"{len(collected)} lead(s), {left} left" + (" — daily cap hit" if capped else ""),
          "warn" if capped else "info")
    _crm_retry(lambda: cloud.done(jid, "done", msg), f"re-verify #{jid}: done")
    log.info("re-verify #%s: %d numbers checked%s", jid, n_checked, " (daily cap hit)" if capped else "")


#: W206: rows per set_wa call when re-sending verdicts (each row is a read + an update in the Edge Function).
SET_WA_CHUNK = 50


def second_look_targets(checks: dict[str, list[dict[str, Any]]], rows_by_pk: dict[str, dict]) -> list[dict]:
    """W206 (CRM T1476): one target per number whose looks so far (CRM history `wa_numbers[].checks`
    + this run) are a single 'no' on a place with no 'yes' — the CRM holds such a row at NULL
    ('no_once', T1441) until a second look. Each target carries its `number` + `source`."""
    from webscraper.store import plus

    def dg(x: Any) -> str:
        return "".join(ch for ch in str(x or "") if ch.isdigit())

    out: list[dict] = []
    for pk, cs in checks.items():
        r0 = rows_by_pk.get(pk)
        if not r0 or any(c.get("verdict") == "yes" for c in cs):
            continue
        prior: dict[str, int] = {}
        for e in r0.get("wa_numbers") or []:
            if isinstance(e, dict) and dg(e.get("number")):
                try:
                    prior[dg(e["number"])] = max(1, int(e.get("checks") or 1))
                except (TypeError, ValueError):
                    prior[dg(e["number"])] = 1
        seen: set[str] = set()
        for c in cs:
            d = dg(c.get("number"))
            if c.get("verdict") != "no" or not d or d in seen:
                continue
            seen.add(d)
            here = [x for x in cs if dg(x.get("number")) == d]
            if prior.get(d, 0) + len(here) < 2 and all(x.get("verdict") == "no" for x in here):
                out.append({**r0, "number": plus(d), "source": c.get("source") or "maps"})
    return out


def _crm_retry(call: Callable[[], Any], what: str, tries: int = 4) -> Any:
    """W189 (CRM T1235): a re-verify's closing CRM calls retry a network blip. #21525 on ASUS
    (2026-10-15 23:39 IST) checked all 599 numbers, then one httpx read error on the final call
    killed the thread: the row stayed 'running' and the stuck alert fired 11 min later."""
    for i in range(tries):
        try:
            return call()
        except httpx.HTTPError as e:
            if i == tries - 1:
                raise
            log.warning("%s failed (%s) — retry %d/%d", what, e, i + 1, tries - 1)
            time.sleep(5 * (i + 1))


def _place_keys_json(cj: dict) -> str | None:
    """The CRM's `place_keys` array as JSON text, or None for "the whole job"."""
    keys = cj.get("place_keys")
    if isinstance(keys, list) and keys:
        import json as _j
        return _j.dumps([str(k) for k in keys])
    return None


def _route_reverify(cloud: "CrmCloud", store: Store, cj: dict) -> bool:
    """W188 (CRM T1247-e): the one entry for a `wa_verify_only` cloud job, mirrored here or not -
    claim it and run `_reverify_wa` on its thread. Before this a job with a LOCAL mirror row could
    reach `_requeue_rerun`, which re-armed the mirror as a normal run (Maps first); with Maps paused
    (W186) W155 released it and the CRM re-queued it every 5 min. True when a re-verify started."""
    # W108: never a second re-verify while one runs (its progress can go stale during
    # a long sync wait, and a stale job is claimable again by this same device).
    if _reverify_busy() is not None:
        return False
    from webscraper.lanes import wa_off as _wa_off_fn
    if _wa_off_fn():                             # W184: a re-verify is pure WhatsApp - never here
        return False
    claimed = cloud.claim(cj["id"])
    if claimed is None:
        return False
    row = store.conn.execute("SELECT id FROM jobs WHERE cloud_id=? ORDER BY id DESC LIMIT 1", (cj["id"],)).fetchone()
    if row is not None:
        try:
            store.log(int(row["id"]), "job", f"re-verify requested from the CRM (cloud job #{cj['id']}) - "
                                             "WhatsApp only, no Maps / websites (W188)")
        except Exception:                                         # noqa: BLE001
            pass
    # W51: `leads_verify` = the CRM's own leads, not this job's results.
    # W108: on its own thread - the main loop keeps heartbeating and polling commands.
    lv = claimed.get("leads_verify") if isinstance(claimed, dict) and "leads_verify" in claimed else cj.get("leads_verify")
    _start_reverify(cloud, cj["id"], bool(lv))
    return True


def _requeue_rerun(cloud: "Cloud | CrmCloud", store: Store, cj: dict, kind: str) -> None:
    """Re-arm an ALREADY-MIRRORED cloud job that the CRM has queued again.

    Re-enrich / re-verify reuse the same cloud job id, so there is nothing new to
    create — the local row just has to be pointed at the new scope and put back in
    the queue. Without this the `mirrored` guard skipped it silently and the CRM
    showed "queued" for ever.
    """
    if kind == "crm" and cj.get("wa_verify_only"):
        # W188 (CRM T1247-e): a WhatsApp-only re-verify ALWAYS runs `_reverify_wa`, local mirror or not.
        _route_reverify(cloud, store, cj)
        return
    row = store.conn.execute(
        "SELECT id FROM jobs WHERE cloud_id=? AND cloud_kind=?", (cj["id"], kind)).fetchone()
    if not row:
        return
    local_id = int(row["id"])
    try:
        inflight = local_id in getattr(getattr(srv, "worker", None), "_inflight", {})
    except Exception:                                             # noqa: BLE001
        inflight = False
    if inflight:
        # W168 (CRM T1047): the CRM re-queued a job this machine is STILL running (an operator re-queue
        # during a 15-min heartbeat gap, 13:12). Re-queuing it locally started a SECOND pipeline for the
        # same local job; its WhatsApp lane then waited on the slot its own first pipeline held. Keep the
        # running pipeline, tell the CRM it is alive here, and let its progress pings re-claim the row.
        log.warning("cloud job #%s re-run requested but local job #%s is still running here — keeping it (W168)",
                    cj["id"], local_id)
        store.log(local_id, "job", "re-run requested by the CRM while this job is still running on this machine — "
                                   "kept the running pipeline (W168)", "warn")
        try:
            r2 = store.get_job(local_id)
            if r2 is not None:
                cloud.claim(cj["id"])
                cloud.progress(cj["id"], _cloud_phase(r2), _local_progress(r2, store))
        except Exception:                                         # noqa: BLE001
            log.debug("W168 re-claim ping failed", exc_info=True)
        return
    claimed = cloud.claim(cj["id"])
    if claimed is None:
        return                                   # another agent got there first
    if kind == "crm" and claimed.get("wa_verify_only"):
        # W188: the list row did not say so but the claimed row does - still the re-verify path.
        if _reverify_busy() is None:
            store.log(local_id, "job", f"re-verify requested from the CRM (cloud job #{cj['id']}) - "
                                       "WhatsApp only, no Maps / websites (W188)")
            _start_reverify(cloud, cj["id"], bool(claimed.get("leads_verify")))
        return
    no_maps = _no_maps_rerun(claimed)                                     # W188
    # T920: use `claim()`'s full row from here on, never the (possibly slimmed) list row `cj`.
    store.update_job(
        local_id,
        phase="queued", status="running", note=None, finished_at=None,
        stop_requested=0,
        reenrich_only=int(no_maps),
        discovery_pending=int(_discovery_pending_for(claimed)),
        do_enrich=int(bool(claimed.get("do_enrich", True))),
        do_wa_verify=int(bool(claimed.get("do_wa_verify", False))),
        place_keys=_place_keys_json(claimed),
        enrich_scope=str(claimed.get("enrich_scope") or "all"),          # W76
        # W112 (CRM T608): "Re-run with extended time" sets a new Maps time limit.
        max_minutes=claimed.get("max_minutes"),
        # Carry the re-run's window choice too. Without this the CRM's "Show window"
        # toggle was dropped on every re-run — the local job kept its original headless
        # value, so a re-enrich asked to run headed still ran hidden.
        headless=int(bool(claimed.get("headless", True))),
        priority=int(claimed.get("priority") or 0),                        # W122
        message="re-run requested from the CRM",
        # W154 (CRM T1047): `_fail_unstarted` measures START_GRACE_SEC from `created_at`. A mirror
        # row is created once and re-used by every later re-run of the same cloud job, so the
        # SECOND re-run of DELL's #22547 (2026-10-07 10:54) was failed "did not start within 5 min"
        # 30 s after it was claimed — the clock was still the 10:48 one. A re-run is a fresh start.
        created_at=now_iso(),
    )
    # W59: the WhatsApp lane has its own window choice, and it is tri-state — NULL means
    # "use the agent's WA_VERIFY_HEADLESS". create_job takes a fixed column list, so it
    # is written here rather than widening that signature for a nullable extra.
    if claimed.get("wa_headless") is not None:
        store.update_job(local_id, wa_headless=int(bool(claimed["wa_headless"])))
    store.log(local_id, "job", f"re-run requested from the CRM (cloud job #{cj['id']})")
    # W71: "Run on" defaults to Auto now (T457), so a re-enrich can land on a machine that
    # never ran the job and holds none of its leads. Pull the scoped rows from the CRM and
    # seed them locally so the enrichment lane has something to crawl — the WhatsApp
    # re-verify path has always done this; enrichment needed the same.
    if no_maps:
        try:
            n = _hydrate_enrichment_from_cloud(cloud, store, local_id, cj["id"])
            if n:
                store.log(local_id, "job", f"pulled {n} lead(s) from the CRM to refresh this machine's copy")
            # W166 (CRM T1047): the CRM's lane picture for a re-enrich follow-up still says "N websites
            # pending" when every one of them already failed twice (T441 cutoff) — so the claim side
            # offered #22561 to DELL (no WhatsApp session) as a websites job, the agent found nothing to
            # crawl, released it (W155) and the CRM offered it again five minutes later. Report the
            # true picture right away so `lead-finder-agent` classifies it WhatsApp-next.
            try:
                if int(store.count_pending_enrichment(local_id)) == 0:
                    row = store.get_job(local_id)
                    if row is not None:
                        cloud.progress(cj["id"], "queued", _local_progress(row, store))
                        store.log(local_id, "job", "nothing left to crawl on this re-enrich (every website already "
                                                   "had its two tries) — told the CRM; WhatsApp is the only lane left (W166)")
            except Exception:                                     # noqa: BLE001 — a status hint, never fatal
                log.debug("W166 lane report skipped", exc_info=True)
        except Exception:                                         # noqa: BLE001
            log.warning("could not hydrate the re-enrich from the CRM", exc_info=True)
    srv.worker.wake.set()                        # do not wait out the poll interval
    log.info("cloud job #%s re-queued -> local job #%s", cj["id"], local_id)


def _hydrate_enrichment_from_cloud(cloud: "Cloud | CrmCloud", store: Store, local_id: int, cloud_job_id: int) -> int:
    """T359 — "resume job on some other system": rebuild a local `places` mirror for a
    re-enrich/both re-run claimed by an agent that never ran this job before, so
    `EnrichmentLane`'s `pending_enrichment()` (a LOCAL sqlite query) has something to
    find instead of silently seeing zero rows and reporting a false "nothing to do".

    Runs for every `reenrich_only` re-run, including one that also carries
    `discovery_pending` (W72). `job_links` is never synced, so the stub re-open part of
    such a run offers 0 on a foreign machine — but `places` is rebuilt, and that is what
    the enrichment and WhatsApp lanes crawl. A `discovery_missed`/`discovery_more` re-run
    does a fresh Maps search and needs no local rows.

    Safety, worked through deliberately rather than assumed:
    - Source is `cloud.results()` — the SAME narrow endpoint (`place_key, name, phone,
      whatsapp_number, whatsapp_source, wa_verified, country, website, email, emails,
      enrich_status, enrich_error, maps_url`) `_reverify_wa` already uses safely. It is
      missing lat/lng/category/socials/etc that a full local scrape would have.
    - That is fine because `agent.py::_flat()` (used by every `cloud.sync()` call) DROPS
      any None/"" field before sending a sync patch, and the CRM's `sync` action is
      already a partial patch (only columns present in the payload are written) — the
      exact mechanism built for subset re-enrich runs. So the fields this hydration
      cannot fill are simply never mentioned in the next sync, and the CRM's existing
      values for them are left untouched, not nulled. Verified by reading both sides
      (`supabase/functions/lead-finder-agent/index.ts`'s `sync` handler comment block,
      and `_flat()`'s docstring here) — not assumed.
    - `Place.detail_status` defaults to `"done"`, which is correct for every row here:
      `lead_gen_results` only ever holds places that were already opened/saved, so
      `pending_enrichment()`'s `COALESCE(detail_status,'done')='done'` passes them.
    - `upsert_place()`'s own COALESCE-don't-overwrite behaviour is irrelevant on a
      genuinely fresh local job (nothing to preserve yet) but is left completely
      unmodified — this function is a plain caller of it, not a variant.
    - W104 closed the old gap: the CRM's `wa_numbers` (per-number verdict + `checks`)
      now seeds local `wa_checks` (`Store.seed_wa_checks`), so a hydrated re-run skips
      settled numbers and never writes a lower `checks` back over the CRM's count.
    """
    rows = cloud.results(cloud_job_id)
    if not rows:
        return 0
    from webscraper.models import Place
    n = 0
    keys: set[str] = set()
    for r in rows:
        pk = r.get("place_key")
        if not pk:
            continue
        keys.add(str(pk))
        if n % 200 == 0:
            _loop_wd_progress()                                   # W210: 1,919 rows is real work
        p = Place(
            job_id=local_id, place_key=str(pk), name=r.get("name"), country=r.get("country"),
            phone=r.get("phone"), website=r.get("website"), email=r.get("email"),
            emails=r.get("emails") or [], whatsapp_number=r.get("whatsapp_number"),
            whatsapp_source=r.get("whatsapp_source"), maps_url=r.get("maps_url"),
            enrich_status=r.get("enrich_status") or "pending",
        )
        store.upsert_place(p)
        # W104: the CRM's per-number WhatsApp history (verdict + how many looks) seeds the
        # local `wa_checks`, so the lane skips what is settled and a later `sync` cannot
        # write a lower count back. Needs the Edge Function's `results` to ship wa_numbers.
        wn = r.get("wa_numbers")
        if isinstance(wn, list) and wn:
            store.seed_wa_checks(local_id, str(pk), wn)
        err = r.get("enrich_error")
        if err:
            # Not a Place/PLACE_COLS field (see store.py's _migrate) — same column
            # `_enrich_line`'s failed-lane log message already reads.
            store.conn.execute(
                "UPDATE places SET enrich_error=? WHERE job_id=? AND place_key=?",
                (err, local_id, str(pk)))
        n += 1
    store.conn.commit()
    _loop_wd_progress()
    # W210/T1491: these rows came FROM the CRM — do not stream them straight back. Before this
    # `places_after(job, 0)` re-sent every hydrated row (1,919 for #6629) in 200-row `sync`
    # calls on the next tick, and the upsert's changed_at bump re-sent them again as updates,
    # on the tiny CRM instance that was already answering 503 — the stall that tripped the watchdog.
    try:
        _HYDRATED[local_id] = store.hydration_watermark(local_id, keys)
    except Exception:                                             # noqa: BLE001
        log.debug("hydration watermark skipped", exc_info=True)
    log.info("hydrated %d place(s) for cloud job #%s -> local job #%s from CRM results",
              n, cloud_job_id, local_id)
    store.log(local_id, "job",
              f"resumed on this machine: rebuilt {n} lead(s) from the CRM's already-synced "
              f"results (this job previously ran on another machine)")
    return n


#: W210/T1491: local job id -> (rowid, changed_at) the CRM already holds after a hydrate.
#: Consumed by `_tick`'s lead streams, which lift their watermarks to it.
_HYDRATED: dict[int, tuple[int, str]] = {}

#: local job id -> `changed_at` watermark of updates already streamed. In memory like
#: `synced_upto`; a restart re-sends one tick's worth of updates, absorbed by the upsert.
_changed_upto: dict[int, str] = {}

#: W115 (CRM T646): backoff schedule for `_cloud_retry` — transient network blips
#: ("Server disconnected without sending a response", a read timeout, `getaddrinfo failed`
#: DNS hiccups) resolve within seconds; without an in-tick retry every one of them fell
#: through to "will retry next tick" and waited a full poll interval.
_CLOUD_RETRY_BACKOFF = (2.0, 5.0, 10.0)
#: W210/T1491: total wall budget of one `_cloud_retry` — no new attempt starts after it, so a
#: CRM answering slow 503s cannot hold the loop for 4 x (60 s read + backoff) per batch.
CLOUD_RETRY_BUDGET_SEC = 90.0


def _cloud_retry(fn: Callable[[], Any], what: str) -> Any:
    """Run one cloud call, retrying a transient `httpx.HTTPError` with backoff before it
    reaches the caller's own "give up, retry next tick" handling. The watermark a caller
    advances only on success either way — this just means most transient failures never
    get that far, so a batch already fetched does not sit unsent for a whole poll interval
    (and never has to be re-fetched/re-flattened for the next tick's attempt)."""
    last: httpx.HTTPError | None = None
    t0 = time.monotonic()
    for attempt, wait in enumerate((*_CLOUD_RETRY_BACKOFF, None)):
        try:
            return fn()
        except httpx.HTTPError as e:
            last = e
            _loop_wd_answer_failed()                              # W210: loop alive, CRM not
            if wait is None or time.monotonic() - t0 + wait > CLOUD_RETRY_BUDGET_SEC:
                raise
            log.warning("%s: transient error (%s) — retry %d/%d in %.0fs",
                        what, e, attempt + 1, len(_CLOUD_RETRY_BACKOFF), wait)
            time.sleep(wait)
    raise last   # pragma: no cover — the loop above always returns or raises first


def _claims_held() -> bool:
    """W121 (CRM T767): an update/restart is parked behind the running job. `_tick` mirrors
    the finished job AND claims the next queued one in the same pass, so with a full queue
    the machine was never idle for `_run_deferred` (5 - MI took #6994 on 1.9.9 right after
    #6992 was cancelled, and the 2.0.0 update kept waiting). Claim nothing until it ran."""
    return _DEFERRED_CMD[0] is not None


#: W218 (CRM T1816): one shard-helper thread at a time on this machine.
_SHARD_HELPER: list = [None]


def _maybe_shard_help(cloud) -> None:
    """W218 (C): with `MAP_SHARD_HELP` on (CRM `map_shard_help`, default OFF until watched on one machine)
    and this machine's Maps tab free, search squares of another machine's big job on a side thread with
    its own Store file + Chrome profile. Never raises."""
    try:
        if (os.getenv("MAP_SHARD_HELP") or "0").strip().lower() in ("", "0", "false", "off"):
            return
        t = _SHARD_HELPER[0]
        if t is not None and t.is_alive():
            return
        cap = getattr(cloud, "capacity_fn", None)
        c = cap() if callable(cap) else None
        if not (isinstance(c, dict) and c.get("maps_free")):
            return
        from webscraper import ledger
        from webscraper.config import settings as _st
        data = _st.profile_dir.parent

        def run() -> None:
            try:
                out = ledger.run_shard_helper(call=cloud.map_cells, device=DEVICE_NAME,
                                              store_path=data / "shard-helper.db",
                                              profile_dir=data / "browser-profile-shard",
                                              known_keys_fetcher=getattr(cloud, "known_keys", None))
                if out:
                    log.info("shard helper finished: %s", out)
            except Exception:                                     # noqa: BLE001
                log.warning("shard helper failed", exc_info=True)
        th = threading.Thread(target=run, name="maps-shard-helper", daemon=True)
        _SHARD_HELPER[0] = th
        th.start()
    except Exception:                                             # noqa: BLE001
        log.debug("shard help check failed", exc_info=True)


def _tick(cloud: "Cloud | CrmCloud", store: Store, kind: str = "saas",
          synced_upto: dict[int, int] | None = None) -> None:
    mirrored = {r["cloud_id"] for r in store.conn.execute(
        "SELECT cloud_id FROM jobs WHERE cloud_id IS NOT NULL AND cloud_kind=?", (kind,)).fetchall()}
    held = _claims_held()
    claimed_fresh = False   # W122: at most one FRESH cloud job claimed per tick — the CRM
                             # already returns jobs highest-priority-first, so the first
                             # one seen here is the right one; claiming more than one per
                             # tick let a low-priority job jump ahead of one added between
                             # ticks with a higher number.
    offered = cloud.jobs() if (kind != "crm" or _jobs_due()) else []   # T1348-b: x-lf-next-poll
    if offered:
        _IDLE_WD["offer"] = time.monotonic()                          # W201
    elif kind == "crm" and not held:
        _maybe_shard_help(cloud)                                      # W218: idle Maps tab helps a big job
    for cj in offered:
        # On-demand WhatsApp re-verify: no scrape/enrich — fetch the job's existing
        # results, check each number, write wa_verified back. CRM-only. Checked BEFORE
        # the `mirrored` guard because a re-verify targets a job that was ALREADY
        # scraped+mirrored earlier — the guard would otherwise skip it forever.
        if kind == "crm" and cj.get("wa_verify_only"):
            # W188: one router for every re-verify, mirrored on this machine or not.
            if not held:
                _route_reverify(cloud, store, cj)
            continue
        if cj["id"] in mirrored:
            # ALREADY MIRRORED — but the CRM may have queued it AGAIN. "Re-enrich" and
            # "Re-verify" re-queue the same cloud job rather than creating a new one, and
            # this guard used to drop them on the floor: the job sat at "queued" in the UI
            # for ever with an empty log, because nothing local ever started. (Observed on
            # live jobs #6 and #7, 2026-08-23.) `wa_verify_only` had its own bypass above;
            # every other re-run shape needs this one.
            if str(cj.get("status") or "") == "queued":
                _requeue_rerun(cloud, store, cj, kind)
            continue
        # W108: a re-verify holds this machine's WhatsApp profiles — start nothing new beside it.
        # W121: nor while an update/restart waits for the job boundary.
        if _reverify_busy() is not None or held:
            continue
        if claimed_fresh:
            continue
        claimed = cloud.claim(cj["id"])
        if claimed is None:
            continue
        claimed_fresh = True
        # T920: use `claim()`'s full row from here on, never the (possibly slimmed) list
        # row `cj` — `claim` always returns every column, on old and new Edge Functions alike.
        limit = claimed.get("limit_places")
        local_id = store.create_job(
            query=claimed["query"], location=claimed.get("location"),
            max_places=100 if limit is None else int(limit),   # 0 = unlimited
            delay_sec=float(claimed.get("delay_sec") or 0),
            phase="queued",
            do_enrich=bool(claimed.get("do_enrich", True)),
            headless=bool(claimed.get("headless", True)),
            country=claimed.get("country"),
            radius_km=claimed.get("radius_km"),
            center_lat=claimed.get("lat"), center_lng=claimed.get("lng"),
            max_minutes=claimed.get("max_minutes"),
            unique_new=bool(claimed.get("unique_new", False)),
            priority=int(claimed.get("priority") or 0))
        if claimed.get("wa_headless") is not None:                # W59 — see above
            store.update_job(local_id, wa_headless=int(bool(claimed["wa_headless"])))
        import json as _json
        locs = claimed.get("locations")
        store.update_job(local_id, cloud_id=cj["id"], cloud_kind=kind,
                         do_research=int(bool(claimed.get("do_research", False))),
                         do_wa_verify=int(bool(claimed.get("do_wa_verify", False))),
                         # Carried from the very first mirror, not just on a re-run: a job
                         # created as a scoped re-enrich would otherwise start a full Maps
                         # scrape of everything.
                         reenrich_only=int(_no_maps_rerun(claimed)),          # W188
                         discovery_pending=int(_discovery_pending_for(claimed)),
                         place_keys=_place_keys_json(claimed),
                         enrich_scope=str(claimed.get("enrich_scope") or "all"),   # W76
                         locations=_json.dumps(locs) if isinstance(locs, list) and len(locs) > 1 else None)
        log.info("cloud job #%s -> local job #%s", cj["id"], local_id)
        # T359 — "resume job on some other system": THIS agent has never mirrored this
        # cloud job before (`cj["id"] not in mirrored`, or it would have taken the
        # `_requeue_rerun` branch above) but it is a re-enrich/both re-run, not a fresh
        # first pass — its local `places` table is genuinely empty, so a re-enrich right
        # now would just be handed nothing. `discovery_pending` is excluded even though
        # it also carries `reenrich_only` — it needs `job_links`, never synced.
        # W72: `discovery_pending` no longer disqualifies it. "Finish everything pending"
        # (T442) sets it beside reenrich_only, and the exclusion left a job that landed
        # on a fresh machine with an EMPTY places table — "re-enrich queued for 0
        # lead(s) (whole job)" on jobs #2 and #5 the moment Auto routing spread them.
        # Hydration rebuilds `places`, which is what enrichment and WhatsApp need; the
        # stub re-open still needs `job_links`, which only the original machine has, so
        # on a foreign machine that part offers 0 and the rest of the run is real.
        if kind == "crm" and _no_maps_rerun(claimed):
            try:
                _hydrate_enrichment_from_cloud(cloud, store, local_id, cj["id"])
            except Exception:                                     # noqa: BLE001
                log.exception("hydration failed for cloud job #%s -> local job #%s", cj["id"], local_id)
                store.log(local_id, "job",
                          "could not rebuild this job's leads from the CRM after moving to this "
                          "machine — it will report no pending work; re-run again or move it back", "error")
    # mirror running/finished local state up
    for row in store.conn.execute(
            "SELECT * FROM jobs WHERE cloud_id IS NOT NULL AND cloud_kind=? "
            "AND (note IS NULL OR note <> 'synced')", (kind,)).fetchall():
        cid = row["cloud_id"]
        # Diary first, in BOTH branches: a job that finished between two ticks still has
        # its closing lines (lane reasons, the failure text) waiting to be shipped, and
        # once the terminal branch marks it 'synced' this loop never looks at it again.
        _ship_logs(cloud, store, row)
        _ship_ai_usage(cloud, store, row)
        if row["phase"] in ("scraping", "enriching", "queued", "waiting", "researching", "verifying_wa"):
            # Stream leads up AS THEY LAND. Results used to be uploaded only once the job
            # reached a terminal phase, so a job stopped by the user or by its time limit
            # showed 0 leads in the CRM even though places had been scraped. Rows are
            # upserted on (job_id, place_key), so the full sync at the end still overwrites
            # these with their enriched/researched versions.
            if synced_upto is not None:
                hyd = _HYDRATED.pop(row["id"], None)              # W210: CRM-sourced rows
                if hyd is not None:
                    synced_upto[row["id"]] = max(synced_upto.get(row["id"], 0), int(hyd[0]))
                    if hyd[1] and hyd[1] > _changed_upto.get(row["id"], ""):
                        _changed_upto[row["id"]] = hyd[1]
                # Rows the CRM already has, updated since the last tick (enrichment /
                # WhatsApp verdicts). Before the new-row stream so the watermark of "what
                # the CRM holds" is the one this query was scoped to.
                since = _changed_upto.get(row["id"], "")
                changed, ctop = store.places_changed_since(
                    row["id"], since, synced_upto.get(row["id"], 0))
                if changed:
                    try:
                        for i in range(0, len(changed), 200):
                            batch = [_flat(c) for c in changed[i:i + 200]]
                            _cloud_retry(lambda b=batch: cloud.sync(cid, b), f"update stream to #{cid}")
                        _changed_upto[row["id"]] = ctop
                        log.info("streamed %d updated lead(s) to job #%s", len(changed), cid)
                    except httpx.HTTPError as e:
                        # W115: watermark untouched — the whole batch is re-fetched and
                        # re-sent next tick, nothing in it is lost.
                        log.warning("update stream to #%s failed (will retry next tick): %s", cid, e)
                fresh, top = store.places_after(row["id"], synced_upto.get(row["id"], 0))
                if fresh:
                    try:
                        for i in range(0, len(fresh), 200):
                            batch = [_flat(f) for f in fresh[i:i + 200]]
                            _cloud_retry(lambda b=batch: cloud.sync(cid, b), f"stream to #{cid}")
                        synced_upto[row["id"]] = top
                        log.info("streamed %d new lead(s) to job #%s", len(fresh), cid)
                    except httpx.HTTPError as e:
                        # W115: watermark untouched — the whole batch is re-fetched and
                        # re-sent next tick, nothing in it is lost.
                        log.warning("stream to #%s failed (will retry next tick): %s", cid, e)
            reply = _cloud_retry(lambda: cloud.progress(cid, _cloud_phase(row), _local_progress(row, store)),
                                 f"progress for #{cid}")                     # W135: honest phase
            if reply.cancelled:
                store.update_job(row["id"], stop_requested=1, note="synced")
            elif reply.reassigned:
                # W114 (CRM T624): another device now owns this job (stale-reclaim while we
                # were asleep) — stop our duplicate run instead of continuing to stream into
                # its row alongside the real owner.
                store.update_job(row["id"], stop_requested=1, note="synced")
                store.log(row["id"], "job", f"stopping: job now runs on {reply.agent_device} (W114, CRM T624)", "warn")
        elif row["phase"] in ("done", "stopped", "failed"):
            # W149 (CRM T1032): a job the CRM already stopped / moved is NOT re-sent. PC's local copy
            # of #433 ended 00:36 under the park; its final sync ran 11 h later (11:54) and pushed
            # 1,391 rows into a row MAC had since taken over, bumping the CRM's work clock on a job
            # with no owner -> a stuck alert + auto-stop. The leads were streamed live during the
            # run; the final re-send is a safety net, not a right.
            if _cancelled_by_crm(store, int(row["id"])):
                log.info("job #%s was stopped by the CRM — not re-sending its saved leads (W149)", cid)
                store.update_job(row["id"], note="synced")
                continue
            try:
                reply = _cloud_retry(lambda: cloud.progress(cid, row["phase"], _local_progress(row, store)),
                                     f"final progress for #{cid}")
            except httpx.HTTPError as e:
                log.warning("final progress for #%s failed (sync still sent): %s", cid, e)
                reply = None
            if reply is not None and (reply.cancelled or reply.reassigned):
                log.info("job #%s is %s in the CRM — not re-sending its saved leads (W149)", cid,
                         "cancelled" if reply.cancelled else f"running on {reply.agent_device}")
                store.update_job(row["id"], note="synced")
                continue
            rows = store.places(row["id"])
            quota_hit = False
            for i in range(0, len(rows), 200):
                batch = [_flat(r) for r in rows[i:i + 200]]
                res = _cloud_retry(lambda b=batch: cloud.sync(cid, b), f"final sync for #{cid}")
                log.info("sync job #%s: accepted %s, rejected_quota %s",
                         cid, res.get("accepted"), res.get("rejected_quota"))
                if res.get("rejected_quota"):
                    quota_hit = True
                    break            # out of credits — retried on a later tick after top-up
            if not quota_hit:
                # Send the real failure text, not the phase name. This used to pass
                # row["phase"], so every failure reached the CRM as the literal string
                # "failed" and the only way to find out what actually broke was to open
                # data/agent.log on this PC. The Worker already stores the exception in
                # jobs.message; fall back to the phase only when there is none.
                failure = (row["message"] or "").strip() or f"failed during {row['phase']}"
                # Push the FINAL lane picture first. The last progress tick predates the
                # lanes ending, so without this the CRM row kept every lane as
                # status=running / reason=None and had to guess: job #13 (2026-08-25)
                # showed enrichment + WhatsApp "Completed" on 0 / 0 after discovery died.
                # (W149: the final lane picture was pushed above, before the re-send.)
                # W83: 'stopped' after every lane completed (a watchdog that fired during
                # the after-job housekeeping, or Stop pressed as the last lane ended) is a
                # finished job — the CRM row read "Error: discovery: completed · …" before.
                # W130 (CRM T788/T790, 2026-09-19): do not report a STOP the CRM itself asked for.
                # A roll-update (or the stuck-job cron) pauses a job, the agent stops its lanes and
                # one tick later the CRM re-queues it — and this `done("error")`, describing a run
                # the CRM already ended, landed on the fresh row and turned it into Error (#7038,
                # #19888, #20004 on the 2.0.8 roll). The leads keep syncing above; only the verdict
                # is suppressed, and the CRM already knows the job's state.
                if _cancelled_by_crm(store, int(row["id"])):
                    log.info("job #%s was stopped by the CRM — skipping the done() report", cid)
                    store.update_job(row["id"], note="synced")
                    continue
                finished = row["phase"] == "done" or (row["phase"] == "stopped" and _lanes_all_ok(store, int(row["id"])))
                cloud.done(cid, "done" if finished else "error",
                           None if finished else failure[:300])
                store.update_job(row["id"], note="synced")
