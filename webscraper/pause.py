"""W220 (CRM T1843): the machine-wide pause, kept ON DISK.

T1826's floating button paused through the CRM only (`lane_pause__<device>`), and the agent kept that in
its process environment. DELL, 2026-12-16 00:10: new leads stopped 48 s after the click, but the four Maps
Chrome windows stayed open on the screen, nothing on the button said the agent had obeyed, and a restart
forgot the pause until the next config fetch. Now:

  data/agent.paused       exists = this machine is paused. Written by the button the moment it is clicked
                          (works with no internet) and by the agent when the CRM pauses Maps + Websites.
                          Survives a watchdog restart and a reboot. JSON {"by", "synced", "at"};
                          synced=false = the CRM does not know yet (button or agent tells it).
  data/agent.state.json   what the agent is REALLY doing, rewritten every 2 s: the button shows
                          "stopping" until `working` is 0, i.e. no lane working and no browser open.

Read by every lane through `lanes.paused_lanes()`. Never touches jobs: they wait and go on."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from webscraper.config import ROOT

log = logging.getLogger("webscraper.pause")

PAUSE_FILE: Path = ROOT / "data" / "agent.paused"
STATE_FILE: Path = ROOT / "data" / "agent.state.json"
STATE_EVERY_SEC = 2.0
CACHE_SEC = 0.5

_cache: list = [0.0, False]                    # [checked at (monotonic), exists]
_last_seen: list = [None]                      # local_changed(): the state the main loop last acted on


def locally_paused() -> bool:
    """True while data/agent.paused exists. Cached for half a second: every lane asks in tight loops."""
    now = time.monotonic()
    if now - _cache[0] > CACHE_SEC:
        _cache[1] = PAUSE_FILE.exists()
        _cache[0] = now
    return bool(_cache[1])


def _forget_cache() -> None:
    _cache[0] = 0.0


def info() -> dict:
    """The pause file's content; {} when not paused. An unreadable file still means paused."""
    try:
        d = json.loads(PAUSE_FILE.read_text(encoding="utf-8-sig"))
        return d if isinstance(d, dict) else {"synced": True}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"synced": True}


def set_paused(by: str, synced: bool) -> None:
    PAUSE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PAUSE_FILE.write_text(json.dumps({"by": by, "synced": synced,
                                      "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
                          encoding="utf-8")
    _forget_cache()


def clear() -> None:
    try:
        PAUSE_FILE.unlink()
    except FileNotFoundError:
        pass
    _forget_cache()


def local_changed() -> bool:
    """True once after the file appeared or went away: the main loop then re-reads the CRM config at once
    instead of waiting out LANE_PAUSE_REFRESH_SEC (Start would otherwise take up to 45 s)."""
    cur = locally_paused()
    was, _last_seen[0] = _last_seen[0], cur
    return was is not None and was != cur


def apply_crm(full: bool, fetched_at: float) -> None:
    """Reconcile the file with what the CRM says. `full` = Maps AND Websites are paused for this machine;
    `fetched_at` = wall clock just BEFORE that answer was requested, so an answer older than a click on
    this machine never undoes the click."""
    try:
        mtime = PAUSE_FILE.stat().st_mtime
    except FileNotFoundError:
        mtime = None
    except OSError:
        return
    if full:
        if mtime is None:
            log.info("paused from the CRM: all lanes stop, browsers close, jobs wait here (W220)")
            set_paused("crm", True)
        return
    if mtime is None or mtime >= fetched_at or not info().get("synced"):
        return
    log.info("started again from the CRM: lanes go on (W220)")
    clear()


def push_to_crm(cloud) -> None:
    """A pause the CRM has not heard about (button clicked while offline): tell it. Never raises."""
    if not locally_paused() or info().get("synced"):
        return
    fn = getattr(cloud, "self_pause", None)
    if fn is None:
        return
    try:
        fn()
    except Exception as e:                                        # noqa: BLE001 - retried on the next refresh
        log.warning("paused on this machine, the CRM could not be told yet: %s", e)
        return
    if locally_paused():                                          # not started again meanwhile
        set_paused(str(info().get("by") or "button"), True)
    log.info("paused on this machine, the CRM knows now (W220)")


def snapshot(worker=None) -> dict:
    """What this agent is doing right now. `working` = lanes working + browsers open."""
    from webscraper.browser_recovery import OPEN_PROFILES
    from webscraper.lanes import _PIPELINES, lane_states, paused_lanes
    lanes = 0
    for jid in list(_PIPELINES):
        # WhatsApp is not counted: its "switched off here" wait reads as running and opens nothing.
        lanes += sum(1 for k, v in lane_states(jid).items() if v == "running" and k != "whatsapp")
    browsers = len(OPEN_PROFILES)
    paused = {"discovery", "enrichment"} <= set(paused_lanes())
    jobs = len(worker.inflight_jobs()) if worker is not None and hasattr(worker, "inflight_jobs") else 0
    return {"ts": int(time.time()), "pid": os.getpid(), "paused": paused, "jobs": jobs,
            "lanes_working": lanes, "browsers": browsers, "working": lanes + browsers}


def write_state(worker=None) -> None:
    data = json.dumps(snapshot(worker))
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, STATE_FILE)                                   # Windows: refused while the button reads it


def start_state_writer(worker=None) -> threading.Thread:
    def _loop() -> None:
        while True:
            try:
                write_state(worker)
            except Exception:                                     # noqa: BLE001 - the next pass writes it
                log.debug("could not write agent.state.json", exc_info=True)
            time.sleep(STATE_EVERY_SEC)
    t = threading.Thread(target=_loop, name="agent-state", daemon=True)
    t.start()
    return t
