"""Local web UI: FastAPI app + a single background worker that runs queued jobs one at a time.

    python -m webscraper serve          # http://127.0.0.1:8765

Jobs are persisted in SQLite (`jobs.phase` drives the UI); the worker thread picks the next
`queued` job, scrapes, optionally enriches, and writes progress counters the page polls.
One Playwright profile = one scrape at a time; the enricher inside a job is concurrent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

import time
from datetime import datetime, timedelta, timezone

from webscraper import __version__
from webscraper import eta as eta_mod
from webscraper import lanes as lanes_mod
from webscraper.config import settings
from webscraper.lanes import Lane, Pipeline
from webscraper.store import Store, now_iso

log = logging.getLogger("webscraper.server")
STATIC = Path(__file__).parent / "static"


def reenrich_reset(r) -> dict:
    """W209/T1490 #7: the row update a re-enrich makes for a row in its retry set.

    Only a row that was actually CRAWLED (failed / thin) spends a try. A row still `pending` was
    never crawled — a run that never reached it, or an earlier re-queue that reset it — so its
    `enrich_attempts` stays where it is. Before this, every re-queue bumped pending rows too:
    three re-queues on 2026-10-31 pushed never-crawled sites to 2 tries, and one real failure
    then counted as "gave up after 2 tries"."""
    keys = r.keys() if hasattr(r, "keys") else ()
    att = int((r["enrich_attempts"] if "enrich_attempts" in keys else 0) or 0)
    if r["enrich_status"] == "pending":
        return {"enrich_status": "pending"}
    return {"enrich_status": "pending", "enrich_attempts": att + 1}

def _record_rate(store: Store, job_id: int, phase: str, units: Any, started_at: Any) -> None:
    """Bank "phase X did N units in T seconds" so future jobs can be estimated (W4).

    Called as each phase ends. Silent no-op when the phase never started or did nothing —
    `Store.record_phase_rate` drops those rather than let them skew the average.
    """
    try:
        start = datetime.fromisoformat(started_at) if started_at else None
    except (TypeError, ValueError):
        start = None
    if not start:
        return
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    store.record_phase_rate(job_id, phase, int(units or 0),
                            (datetime.now(timezone.utc) - start).total_seconds())


def _col(row, key, default=None):
    """Read a column that may not exist yet (sqlite3.Row raises IndexError, dict KeyError)."""
    try:
        v = row[key]
    except (IndexError, KeyError):
        return default
    return default if v is None else v


def _wall(seconds_from_now: float | None) -> str | None:
    """`n` seconds from now as an ISO instant, for a deadline other processes must see."""
    if not seconds_from_now:
        return None
    from datetime import timedelta
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)).isoformat(timespec="seconds")

app = FastAPI(title="web-scraper", version=__version__)


# ── run-time window ───────────────────────────────────────────────────────────
def _hhmm(s: str | None) -> int | None:
    """'HH:MM' → minutes since midnight, or None."""
    if not s:
        return None
    try:
        h, m = s.strip().split(":")
        v = int(h) * 60 + int(m)
        return v if 0 <= v < 24 * 60 else None
    except ValueError:
        return None


def in_window(start: str | None, end: str | None, now: datetime | None = None) -> bool:
    """True when local time is inside [start, end). No/invalid window = always. Wraps midnight."""
    a, b = _hhmm(start), _hhmm(end)
    if a is None or b is None or a == b:
        return True
    now = now or datetime.now()
    cur = now.hour * 60 + now.minute
    return a <= cur < b if a < b else (cur >= a or cur < b)


def _clean_locations(body: "JobIn") -> list[dict[str, Any]]:
    """Normalise JobIn.locations into a clean list; drops empty rows. Falls back to the
    single location/radius/center fields when `locations` is absent."""
    out: list[dict[str, Any]] = []
    for e in (body.locations or []):
        if not isinstance(e, dict):
            continue
        loc = (str(e.get("location") or "")).strip() or None
        lat, lng = e.get("lat"), e.get("lng")
        rad = e.get("radius_km")
        if not (loc or (lat is not None and lng is not None)):
            continue
        out.append({"location": loc, "radius_km": rad,
                    "lat": lat if lat is not None else None,
                    "lng": lng if lng is not None else None})
    if out:
        return out
    loc = (body.location or "").strip() or None
    has_center = body.center_lat is not None and body.center_lng is not None
    if loc or has_center:
        return [{"location": loc, "radius_km": body.radius_km,
                 "lat": body.center_lat if has_center else None,
                 "lng": body.center_lng if has_center else None}]
    return []


def _job_areas(job: Any) -> list[dict[str, Any]]:
    """Normalise a job into a list of scrape areas: {location, radius_km, center}.

    Uses the `locations` JSON list when present (multi-area), else the single
    location/radius/center columns. `center` is (lat, lng) or None.
    """
    import json as _json
    raw = None
    try:
        raw = job["locations"]
    except (KeyError, IndexError, TypeError):
        raw = None
    entries: list[dict[str, Any]] = []
    if raw:
        try:
            parsed = _json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            parsed = None
        for e in (parsed or []):
            if not isinstance(e, dict):
                continue
            lat, lng = e.get("lat"), e.get("lng")
            entries.append({
                "location": (e.get("location") or "").strip() or None,
                "radius_km": e.get("radius_km"),
                "center": (lat, lng) if lat is not None and lng is not None else None,
            })
    if entries:
        return entries
    pinned = (job["center_lat"], job["center_lng"]) if job["center_lat"] is not None else None
    return [{"location": job["location"], "radius_km": job["radius_km"], "center": pinned}]


# ── worker ────────────────────────────────────────────────────────────────────
def _paused_lanes_safe() -> frozenset:
    """W186: `lanes.paused_lanes()` that never raises."""
    try:
        from webscraper.lanes import paused_lanes
        return paused_lanes()
    except Exception:                                             # noqa: BLE001
        return frozenset()


def _wa_off_safe() -> bool:
    """W184: `lanes.wa_off()` that never raises."""
    try:
        from webscraper.lanes import wa_off
        return wa_off()
    except Exception:                                             # noqa: BLE001
        return False


def _drop_orphan_wa_profile(path: Path) -> None:
    """W190 (CRM T1240): remove a WhatsApp profile folder that has no `wa_accounts` row — the
    leftover of a delete / reset whose rmtree lost to a Chrome holding the files. Skipped while
    a login for that label is open (the row is added before the window, so this is belt and
    braces). Never raises; a folder Chrome still holds is retried on the next refresh."""
    try:
        from webscraper import wa_verify
        if wa_verify.login_in_progress(path.name):
            return
    except Exception:                                             # noqa: BLE001
        pass
    try:
        from webscraper.browser_recovery import kill_profile_holder
        kill_profile_holder(path, "orphan wa profile")
    except Exception:                                             # noqa: BLE001
        pass
    import shutil
    shutil.rmtree(path, ignore_errors=True)
    log.info("WhatsApp profile %r has no account row (deleted earlier) — folder %s (W190)",
             path.name, "removed" if not path.exists() else "still held by a Chrome, retry on the next refresh")


def _refresh_wa_status(store, when: str) -> None:
    """Ask each WhatsApp profile whether it is still linked, and record the answer.

    W64. Cheap by design: a headless page load per account, only for profiles that have
    actually been logged in at some point, and never more than once a minute — the lanes
    write the same field whenever they open a session, so between these two probes the
    answer stays current on its own.

    Never raises. A machine with no Playwright, no profile or no network still runs its
    job; it just leaves the tab saying "unchecked", which is the honest answer.
    """
    if _wa_off_safe():                                            # W184: no WhatsApp Chrome on this machine
        log.info("WhatsApp probe skipped (%s) — WhatsApp is switched off on this machine (wa_off, W184)", when)
        return
    try:
        from webscraper import wa_verify
        from webscraper.config import settings
        d = settings.wa_profiles_dir
        if not d.exists():
            return
        # W82 (CRM T499): the probe is a headless page load with a 40 s ceiling per
        # account, and WhatsApp Web rarely renders headless on these profiles (W65) — so
        # it burned 80–160 s between jobs answering "unknown". The lanes record the real
        # answer whenever they open a session; anything seen in the last 20 minutes is
        # taken as read and only stale profiles are probed.
        fresh_before = datetime.now(timezone.utc) - timedelta(minutes=20)
        seen_at: dict[str, datetime] = {}
        rows: set[str] | None = None          # W190: None = the listing failed, treat nothing as orphan
        try:
            rows = set()
            for row in store.list_wa_accounts():
                rows.add(str(row["name"]))
                if row.get("status") and row.get("status_at"):
                    seen_at[str(row["name"])] = datetime.fromisoformat(str(row["status_at"]))
        except Exception:                                         # noqa: BLE001
            rows = None
        for acc in sorted(p.name for p in d.iterdir() if p.is_dir()):
            if rows is not None and acc not in rows:
                # W190 (CRM T1240): a folder with no `wa_accounts` row is a deleted account's leftover
                # (`reset_account`'s rmtree lost to a Chrome still holding it). Probing it used to
                # re-create the row — enabled — and the next re-verify burned a session slot on it
                # (1 - PC `main`, 2026-10-16). Remove the folder instead; never probe it.
                _drop_orphan_wa_profile(d / acc)
                continue
            if not (d / acc / "Default").exists():
                continue                      # never completed a login; nothing to probe
            last = seen_at.get(acc)
            if last is not None and last >= fresh_before:
                log.info("WhatsApp profile %r: last seen %s (%s) — probe skipped",
                         acc, last.strftime("%H:%M:%S"), when)
                continue
            try:
                state = wa_verify.account_status(acc)   # writes it through set_wa_status
                log.info("WhatsApp profile %r is %s (%s)", acc, state, when)
            except Exception as e:                                # noqa: BLE001
                log.debug("WhatsApp probe for %r failed (%s): %s", acc, when, e)
    except Exception:                                             # noqa: BLE001
        log.debug("WhatsApp status refresh skipped", exc_info=True)


def fetch_known_cloud_keys(unique_new: bool, fetcher: Callable[[str | None], set[str]] | None,
                            country: str | None, job_id: int = 0) -> set[str]:
    """W118 (CRM T765): one network call per job start, never per tile/area. A job without
    `unique_new` never calls the cloud at all (nothing to merge into); no fetcher configured
    (local-only run, or the old SaaS `Cloud` with no such method) or any failure while calling
    it both degrade to an empty set — the cross-machine check is best-effort and must never
    fail a job."""
    if not unique_new or fetcher is None:
        return set()
    try:
        return set(fetcher(country) or set())
    except Exception:                                             # noqa: BLE001
        log.warning("job #%s: cloud known_keys fetch failed — local keys only", job_id, exc_info=True)
        return set()


LANE_DISCOVERY, LANE_ENRICHMENT, LANE_WHATSAPP = "discovery", "enrichment", "whatsapp"


def may_start_job(lane: str | None, *, disc_free: bool, enrich_free: int, wa_free: int,
                  wa_account: bool, n_inflight: int, max_inflight: int,
                  mem_blocked: bool = False) -> bool:
    """W144 (CRM T1022/T1024, owner: "remove the jobs cap — add lanes cap logic, so that each
    lane is busy always"): a queued local job may start when the lane it would occupy FIRST
    (`job_next_lane`) has a free slot RIGHT NOW — Maps: the `_disc_job` tab is free;
    enrichment / WhatsApp: that StageGate has capacity left after the lanes already holding
    or queued on it (`enrich_free` / `wa_free` are those free counts, promised starts already
    subtracted). WhatsApp additionally needs a usable account (linked, enabled, not paused, not
    `needs_relink`). A job whose next lane is full does NOT start even if other lanes idle —
    it would only queue on the gate and look stuck. `max_inflight` is a crash guard only
    (`max_inflight_jobs()`), never a scheduling knob; `mem_blocked` is W129. A job with no
    lane work left (`lane is None`) just needs the guards: it ends in seconds."""
    if mem_blocked:
        return False
    if lane == LANE_DISCOVERY:
        # W149 (CRM T1032): ONE overflow slot above the crash guard for a discovery job. ASUS sat
        # at 8/8 for 8 h with every job WhatsApp-only, waiting on the single WA slot, while 3
        # discovery jobs stayed queued — the Maps tab idled because the guard counted the
        # waiting jobs. A discovery job holds one Chrome tab; the guard still bounds the rest.
        return disc_free and n_inflight < max_inflight + 1
    if n_inflight >= max_inflight:
        return False
    if lane == LANE_ENRICHMENT:
        return enrich_free > 0
    if lane == LANE_WHATSAPP:
        return wa_free > 0 and wa_account
    return True


#: W150 (CRM T1040): a CLAIMED job whose next lane is WhatsApp waits this long for a usable
#: account before the agent gives it back to the CRM. ASUS / DELL (2026-10-06 15:30-17:10) claimed
#: re-enrich follow-ups whose websites were already done, so the only lane left was WhatsApp — and
#: their WhatsApp Web sat in "messages are downloading" (no usable account). `may_start_job` said
#: no forever, the CRM errored the job after 5 min ("did not start"), auto-heal re-pinned it to the
#: same machine, six times, then gave up: 14 jobs dead while both machines idled.
WA_UNSTARTABLE_RELEASE_SEC = 120.0


def unstartable_release_due(lane: str | None, wa_account: bool, is_cloud_job: bool,
                            waited_sec: float, limit: float = WA_UNSTARTABLE_RELEASE_SEC) -> bool:
    """True when a queued cloud job should be handed back: WhatsApp is its next lane, no account
    can take it here, and it has waited `limit` seconds (W150)."""
    return is_cloud_job and lane == LANE_WHATSAPP and not wa_account and waited_sec >= limit


#: W155 (CRM T1047, 2026-10-07): under the one-job-per-lane rule (W153) a CLAIMED lane-only cloud job
#: whose next lane is held by another job on this machine is handed back to the CRM after this many
#: seconds instead of sitting here "running" and unstarted (MAC #22509 11:07: a re-enrich whose
#: websites were done — the CRM offered it as a websites job, its only lane left was WhatsApp, held by
#: #22562 — so the card read "3 running" while one of them did nothing). Same text as the W153 park:
#: `lead_gen_requeue_orphans()` re-queues it and the claim side gives it to a machine with that lane free.
LANE_BUSY_RELEASE_SEC = 30.0


def release_message(lane: str, holder: str, wa_account: bool) -> str:
    """W155 / W166: the text a released-before-start job carries back to the CRM. Always starts with
    `parked by the lane rule` (what `lead_gen_requeue_orphans()` matches). DELL 12:52 (#22561) read
    "busy with job #?" when the truth was "no WhatsApp session on this machine" — say which."""
    if holder == "?":
        why = ("no WhatsApp session on this machine" if lane == LANE_WHATSAPP and not wa_account
               else f"the {lane} lane has no free slot here")
        return (f"parked by the lane rule (W155, released before it started): {why} — re-queued, "
                f"resumes on a machine with a free {lane} lane")
    return (lanes_mod.PARK_MSG.format(lane=lane, holder=holder)
            .replace("(W153)", "(W155, released before it started)"))


def lane_busy_release_due(lane: str | None, is_cloud_job: bool, needs_maps: bool, waited_sec: float,
                          limit: float = LANE_BUSY_RELEASE_SEC) -> bool:
    """True when a queued cloud job waiting for a held gate should go back to the CRM: the rule is on,
    it has waited `limit` seconds, and either (W155) its next lane is enrichment / WhatsApp and it
    needs no Maps, or (W165) its next lane IS Maps and this machine's Maps tab is held by another
    job — ASUS claimed #22568 in a restart gap (12:19) and would have queued hours behind #22564."""
    if not (is_cloud_job and lanes_mod.one_job_per_lane() and waited_sec >= limit):
        return False
    if lane == LANE_DISCOVERY:
        return True
    return (not needs_maps) and lane in (LANE_ENRICHMENT, LANE_WHATSAPP)


def max_inflight_jobs() -> int:
    """W144: a CRASH GUARD only — the most jobs this process will hold in flight at once, so a
    runaway queue can never open fifty Chromes. Scheduling is by LANE (`may_start_job`: Maps =
    1 tab, enrichment = `lanes.enrich_slots()`, WhatsApp = `lanes.wa_slots()`); this never
    throttles a lane that has a free slot unless the machine is already running this many
    jobs. Same knobs as W122/W128 so the CRM Systems setting keeps working: env
    `MAX_INFLIGHT__<DEVICE>` (device upper-cased, same lookup as `lanes._wa_parallel()`)
    > env `MAX_INFLIGHT_JOBS` > default 8; clamped 1..12. Evaluated fresh on every decision.
    """
    try:
        from webscraper.agent import DEVICE_NAME
    except Exception:                                             # noqa: BLE001
        DEVICE_NAME = ""
    raw = (os.getenv(f"MAX_INFLIGHT__{DEVICE_NAME.upper()}") if DEVICE_NAME else None) \
        or os.getenv("MAX_INFLIGHT_JOBS") or "8"
    try:
        configured = max(1, min(12, int(str(raw).strip())))
    except ValueError:
        configured = 8
    # W151 (CRM T1045): the guard can never exceed what the machine's RAM carries. ASUS (8 GB)
    # ran 9 jobs at 86-91 % RAM for 20 min on 2026-10-06, recycling browsers to breathe, then
    # went silent at 18:22 with no error — a thrashing machine cannot run its own watchdog.
    total = (last_memory() or {}).get("total_mb")
    return min(configured, ram_inflight_cap(total))


#: W217 (CRM T1814): headroom a 2nd+ concurrent Maps job needs, read fresh at every decision —
#: RAM: at least MAPS_HEADROOM_FREE_MB available OR used below MAPS_HEADROOM_USED_PCT; AND CPU below
#: MAPS_HEADROOM_CPU_PCT. Unknown readings = no headroom (one Maps job, exactly as before W217).
MAPS_HEADROOM_FREE_MB = float(os.getenv("MAPS_HEADROOM_FREE_MB", "3072") or 3072)
MAPS_HEADROOM_USED_PCT = float(os.getenv("MAPS_HEADROOM_USED_PCT", "75") or 75)
MAPS_HEADROOM_CPU_PCT = float(os.getenv("MAPS_HEADROOM_CPU_PCT", "75") or 75)


def maps_headroom(mem: dict | None, cpu_pct: float | None) -> bool:
    """W217, pure: may this machine take ANOTHER Maps job on top of the ones running?"""
    if not mem or cpu_pct is None:
        return False
    avail, used = mem.get("available_mb"), mem.get("used_pct")
    ram_ok = ((avail is not None and float(avail) >= MAPS_HEADROOM_FREE_MB)
              or (used is not None and float(used) < MAPS_HEADROOM_USED_PCT))
    return bool(ram_ok) and float(cpu_pct) < MAPS_HEADROOM_CPU_PCT


def _cpu_now() -> float | None:
    """Latest machine CPU % without blocking (sysload's cached snapshot, refreshed off-thread)."""
    try:
        from webscraper import sysload
        snap = sysload.snapshot(wait=False)
        v = (snap or {}).get("cpu_pct")
        return None if v is None else float(v)
    except Exception:                                             # noqa: BLE001
        return None


def maps_cap_now(busy: int) -> int:
    """W217: the discovery lane's cap right now — `lanes.maps_slots()` when the machine has headroom,
    else 1 (busy jobs above it keep running; no new Maps job starts until headroom returns)."""
    n = lanes_mod.maps_slots()
    if n <= 1:
        return 1
    if maps_headroom(last_memory(), _cpu_now()):
        return n
    return 1


#: W151: ~1.6 GB of RAM per in-flight job (a Chrome tab or two + the enrichment fetchers).
RAM_MB_PER_JOB = 1600.0


def ram_inflight_cap(total_mb: float | None) -> int:
    """Most jobs this machine's RAM supports: 8 GB -> 5, 16 GB -> 10, 32 GB+ -> 12 (W151).
    Unknown RAM keeps the configured guard."""
    if not total_mb or total_mb <= 0:
        return 12
    return max(2, min(12, int(float(total_mb) // RAM_MB_PER_JOB)))


#: W151: above this RAM use (held for MEMORY_SHED_HOLD_SEC) the worker PARKS its most recently
#: started lane-only job so the machine never crosses into swap-thrash. The W129 start guard
#: (85 %) only stops NEW starts; nothing shed load before.
#: W183 (CRM T1101, 2026-10-11): 92 % / 30 s -> 90 % held 2 min, and the FIRST action of an episode is
#: a browser recycle (`browser_recovery.request_recycle`, the W120 Maps path); only if RAM is still
#: >= 90 % at the next action (2 min later) is the NEWEST running job parked. One action per 2 min,
#: never the last running job.
MEMORY_SHED_PCT = float(os.getenv("MEMORY_SHED_PCT", "90") or 90)
MEMORY_SHED_HOLD_SEC = 120.0
MEMORY_SHED_COOLDOWN_SEC = 120.0


def shed_step(recycled: bool, started: list[tuple[int, str | None]]) -> tuple[str, int | None]:
    """Pure W183 decision for one pressure action: ("recycle", None) first in an episode, then
    ("park", newest job id); ("none", None) when nothing runs or only one job would be left to park."""
    if not started:
        return "none", None
    if not recycled:
        return "recycle", None
    if len(started) < 2:
        return "none", None
    return "park", started[-1][0]


def pick_shed_victim(started: list[tuple[int, str | None]]) -> int | None:
    """Which in-flight job to park under memory pressure: the most recently started job that did
    NOT start on Maps (a lane-only pass resumes anywhere, cheaply); failing that the newest job;
    never the only job (W151). `started` = [(job_id, start_lane)] in start order."""
    if len(started) < 2:
        return None
    for jid, lane in reversed(started):
        if lane != LANE_DISCOVERY:
            return jid
    return started[-1][0]


#: W129: cache for `healthcheck._memory()` (it shells out to sysctl/vm_stat/WMI) — good
#: for 20s, refreshed lazily. [timestamp, reading].
_MEM_CACHE: list[Any] = [0.0, None]
_MEM_CACHE_SEC = 20.0


def last_memory() -> dict | None:
    """The most recent memory reading WITHOUT refreshing it (W151): the scheduling path must never
    block on the WMI / sysctl probe — `memory_blocked()` in the worker loop keeps it fresh."""
    return _MEM_CACHE[1]


def _cached_memory() -> dict:
    now = time.monotonic()
    if _MEM_CACHE[1] is None or now - _MEM_CACHE[0] >= _MEM_CACHE_SEC:
        from webscraper import healthcheck
        try:
            _MEM_CACHE[1] = healthcheck._memory()
        except Exception:                                         # noqa: BLE001
            _MEM_CACHE[1] = {"used_pct": None}
        _MEM_CACHE[0] = now
    return _MEM_CACHE[1]


def memory_blocked() -> bool:
    """W129: True when used RAM% >= `MEMORY_START_MAX_PCT` (env, default 85) — the Worker
    then holds off starting NEW jobs (jobs already in flight keep running) until it drops.
    False whenever `_memory()` can't tell (`used_pct` is `None`) or raises — never blocks
    on a machine we can't read."""
    try:
        used = _cached_memory().get("used_pct")
    except Exception:                                             # noqa: BLE001
        return False
    if used is None:
        return False
    return used >= memory_start_max_pct()


#: W183 (CRM T1101, 2026-10-11): on a machine with <= this much RAM (the 8 GB ASUS / MI / MAC) the
#: default start limit drops to MEMORY_START_LOWMEM_PCT — ASUS froze every ~40 min sitting at 70-84 %.
#: Same threshold as `maps.LOWMEM_TOTAL_MB` (not imported: maps pulls in Playwright).
LOWMEM_TOTAL_MB = 8500.0
MEMORY_START_DEFAULT_PCT = 85.0
MEMORY_START_LOWMEM_PCT = 75.0


def start_limit_pct(raw: str | None, total_mb: float | None) -> float:
    """Pure: an explicit `MEMORY_START_MAX_PCT` (env / cloud) wins; else 75 on <= 8.5 GB, 85 otherwise."""
    if raw is not None and str(raw).strip():
        try:
            return float(str(raw).strip())
        except ValueError:
            pass
    if total_mb and 0 < float(total_mb) <= LOWMEM_TOTAL_MB:
        return MEMORY_START_LOWMEM_PCT
    return MEMORY_START_DEFAULT_PCT


def start_limit_raw(per_device: str | None, generic: str | None) -> str | None:
    """W194 (CRM T1344-b): pure — `MEMORY_START_MAX_PCT__<DEVICE>` (CRM key `memory_start_max_pct__<device>`)
    wins over the global `MEMORY_START_MAX_PCT` when set, so one machine (e.g. 5 - MI) can get its own
    start limit without moving every other low-RAM machine's guard."""
    return per_device if per_device is not None and str(per_device).strip() else generic


def memory_start_max_pct() -> float:
    return start_limit_pct(start_limit_raw(lanes_mod._device_env("MEMORY_START_MAX_PCT"),
                                           os.getenv("MEMORY_START_MAX_PCT")),
                           (last_memory() or {}).get("total_mb"))


def job_needs_discovery(row: Any) -> bool:
    """W138: mirrors `lanes.DiscoveryLane.enabled` for a local jobs row — a re-enrich pass
    (`reenrich_only`) needs no Maps tab unless it is a `discovery_pending` resume. W188: a
    `wa_verify_only` row never does (mirrors `DiscoveryLane.enabled`), so a paused Maps lane (W186)
    can never make W155 release a WhatsApp-only job as "discovery lane has no free slot"."""
    if bool(_rowget(row, "wa_verify_only", 0)):
        return False
    try:
        reenrich = bool(row["reenrich_only"])
    except (KeyError, IndexError, TypeError):
        reenrich = False
    try:
        pending = bool(row["discovery_pending"])
    except (KeyError, IndexError, TypeError):
        pending = False
    return (not reenrich) or pending


def _rowget(row: Any, key: str, default: Any = None) -> Any:
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def job_next_lane(row: Any, enrich_pending: int | None = None, wa_pending: int | None = None) -> str | None:
    """W144: the lane a queued job would occupy FIRST — what the Worker must find a free slot
    for before starting it. `discovery` when the job needs Maps (`job_needs_discovery`); else
    `enrichment` when the job asks for it (`do_enrich`, not `wa_verify_only`, mirrors
    `EnrichmentLane.enabled`) and has websites left to crawl (`enrich_pending`, None = unknown
    = assume yes); else `whatsapp` when it asks for WhatsApp (`do_wa_verify` / `wa_verify_only`,
    mirrors `WhatsAppLane.enabled`) and numbers are left (`wa_pending`); else None — nothing
    to do, the job only needs to run its lanes to record `no_targets`. Pure: no DB."""
    if job_needs_discovery(row):
        return LANE_DISCOVERY
    wa_only = bool(_rowget(row, "wa_verify_only", 0))
    if (not wa_only and bool(_rowget(row, "do_enrich", 1))
            and (enrich_pending is None or enrich_pending > 0)):
        return LANE_ENRICHMENT
    if (wa_only or bool(_rowget(row, "do_wa_verify", 0))) and (wa_pending is None or wa_pending > 0):
        return LANE_WHATSAPP
    return None


def wa_account_usable(store: Store) -> bool:
    """W144: can a WhatsApp lane start on this machine right now? An account that is linked,
    enabled, not `needs_relink` (W143) / `sync_stuck` (W171) — both via `enabled_wa_accounts` — and not
    paused by a CRM command
    (W142 `_PAUSED`). W184: never while WhatsApp is switched off on this machine (`wa_off`)."""
    if _wa_off_safe():
        return False
    try:
        from webscraper import wa_verify
        paused = wa_verify._PAUSED
    except Exception:                                             # noqa: BLE001
        paused = set()
    try:
        # W154 (CRM T1047): `enabled_wa_accounts` ignores `wa_accounts.status`, so DELL — "main: NOT
        # linked" for 20 min, wa_login timed out twice — still answered "usable" and claimed WhatsApp
        # work it could only wait 15 min on (`wa_no_session`). A profile last SEEN on the QR screen is
        # out until something sees its chat list again (a W152 probe, a login, a lane open — all of
        # which stamp `logged_in`); 'unknown' / never probed still counts, as before.
        logged_out = {str(r["name"]) for r in store.list_wa_accounts()
                      if str(r.get("status") or "") == "logged_out"}
    except Exception:                                             # noqa: BLE001
        logged_out = set()
    try:
        return any(a not in paused and a not in logged_out for a in store.enabled_wa_accounts())
    except Exception:                                             # noqa: BLE001
        return False


class Worker(threading.Thread):
    """Runs jobs concurrently, each on its own thread (`_run_job`); W144: one job starts whenever
    the lane it needs first has a free slot (`may_start_job`), `max_inflight_jobs()` is only
    the crash guard.

    Owner directive 2026-09-19: "if maps lane is completed for a job and its enrichment is
    going on then start the maps lane for the next job so that it never stops" — so Google
    Maps discovery for the NEXT job starts the moment the current one's discovery lane
    ends, instead of waiting out that job's enrichment + WhatsApp. Discovery itself stays
    serialised to one job at a time (`_disc_job`); enrichment/WhatsApp concurrency across
    jobs is capped separately by `lanes.StageGate` (`LANE_SLOTS_ENRICHMENT`/`_WHATSAPP`).
    Polls the DB for `phase='queued'` so jobs survive a restart.
    """

    def __init__(self) -> None:
        super().__init__(name="scrape-worker", daemon=True)
        self.wake = threading.Event()
        self._lock = threading.Lock()
        #: job_id -> its Pipeline once `_run_job` has built one (None until then). Guarded
        #: by `_lock`: read by this thread (capacity/scheduling) and written by every
        #: job thread.
        self._inflight: dict[int, Pipeline | None] = {}
        #: job_id -> its Thread. Only this thread (the scheduler loop) ever touches this,
        #: so it needs no lock.
        self._threads: dict[int, threading.Thread] = {}
        #: W217: job_id -> Maps profile slot (1..maps_slots()) for every job holding a discovery
        #: slot. Guarded by `_lock`. `_disc_job` (pre-W217, one job) is a compat property over it.
        self._disc_jobs: dict[int, int] = {}
        #: W144: job_id -> the lane it was started FOR (`job_next_lane` at start time). Counted
        #: as a promised slot on that lane's gate until `_run_job` has built the Pipeline (its
        #: lanes then sit on the gates themselves). Guarded by `_lock`.
        self._start_lane: dict[int, str | None] = {}
        #: W129: monotonic time of the last "not starting a new job — memory" log line,
        #: so it prints at most once per 5 minutes instead of every 2s poll.
        self._last_mem_note = 0.0
        #: W150: local job id -> when it was first refused for lack of a usable WhatsApp account.
        self._wa_unstartable: dict[int, float] = {}
        self._lane_wait_since: dict[int, float] = {}                 # W155
        #: W151: memory shedding clock — since when RAM has been above the shed line, last shed.
        self._mem_high_since: float | None = None
        self._last_shed_at = 0.0
        self._shed_ids: set[int] = set()         # parked but not yet gone — never picked twice
        self._shed_recycled = False              # W183: this pressure episode already recycled once
        #: W118 (CRM T765): set by the CRM agent (`run_agent`) to `CrmCloud.known_keys` —
        #: a local-only run (no `srv.worker.known_keys_fetcher`) or the old SaaS `Cloud`
        #: (no such method) both leave this `None`, so `unique_new` falls back to local-only.
        self.known_keys_fetcher: Callable[[str | None], set[str]] | None = None

    @property
    def _disc_job(self) -> int | None:
        """Pre-W217 view (tests poke it): the oldest job holding a Maps slot, or None."""
        return min(self._disc_jobs) if self._disc_jobs else None

    @_disc_job.setter
    def _disc_job(self, value: int | None) -> None:
        if value is None:
            self._disc_jobs.clear()
        else:
            self._disc_jobs = {int(value): 1}

    def _free_maps_slot(self) -> int:
        """Lowest Maps profile slot no discovery job holds. Caller holds `_lock`."""
        used = set(self._disc_jobs.values())
        n = 1
        while n in used:
            n += 1
        return n

    def maps_slot_of(self, job_id: int) -> int:
        with self._lock:
            return self._disc_jobs.get(int(job_id), 1)

    # -- status, read by agent.py and the API (unchanged shape: agent.py reads
    # `srv.worker.current_job` in many places and must keep working as before) -----------
    @property
    def current_job(self) -> int | None:
        with self._lock:
            if self._disc_jobs:
                return min(self._disc_jobs)
            return min(self._inflight) if self._inflight else None

    @current_job.setter
    def current_job(self, value: int | None) -> None:
        """Existing tests (pre-W122) poke `worker.current_job` directly to fake "idle" /
        "busy with job N" — kept working by translating that into the new state instead
        of dropping the assertions. Real code should read this, never write it."""
        with self._lock:
            if value is None:
                self._disc_job = None
                self._inflight.clear()
                self._start_lane.clear()
            else:
                self._disc_job = int(value)
                self._inflight.setdefault(int(value), None)

    def inflight_jobs(self) -> list[int]:
        with self._lock:
            return sorted(self._inflight)

    # -- W144: per-lane bookkeeping ----------------------------------------------------
    def _promised(self, lane: str) -> int:
        """Jobs started FOR `lane` whose Pipeline is not built yet (their lanes are not on the
        gates yet) — counted as busy so two polls never hand out the same slot. Caller holds
        `_lock`."""
        return sum(1 for jid, ln in self._start_lane.items()
                   if ln == lane and self._inflight.get(jid) is None)

    def _lane_busy(self, lane: str) -> int:
        """In-flight jobs whose `lane` is active or queued on its StageGate (holders + queue),
        plus promised starts. `discovery` = jobs holding a Maps slot (W217: 0..maps_slots())."""
        with self._lock:
            if lane == LANE_DISCOVERY:
                return len(self._disc_jobs)
            gate = lanes_mod.STAGE_GATES.get(lane)
            return (gate.busy() if gate is not None else 0) + self._promised(lane)

    def _lane_cap(self, lane: str) -> int:
        if lane == LANE_DISCOVERY:
            return maps_cap_now(self._lane_busy(LANE_DISCOVERY))           # W217
        return lanes_mod.enrich_slots() if lane == LANE_ENRICHMENT else lanes_mod.wa_slots()

    def _lane_claimed(self, store: Store, lane: str) -> bool:
        """W167 (CRM T1047): generalisation of `_wa_lane_claimed` to both stage lanes — MI 13:21 ran
        #22565's WhatsApp lane (1,700 numbers left) AND the pinned WhatsApp-only #22536 at the same gate,
        alternating whenever the first released its slot between batches. A lane is spoken for while any
        in-flight job's lane of that kind is alive with work left, slot or no slot."""
        if not lanes_mod.one_job_per_lane() or lane not in (LANE_ENRICHMENT, LANE_WHATSAPP):
            return False
        # W200 (CRM T1440): the enrichment lane is spoken for once `enrich_slots()` jobs claim it (the
        # owner raises `enrich_slots__<device>` on ASUS / MI); WhatsApp keeps one job per lane.
        cap = max(1, lanes_mod.enrich_slots()) if lane == LANE_ENRICHMENT else 1
        with self._lock:
            pipes = [p for p in self._inflight.values() if p is not None]
        claimed = 0
        for p in pipes:
            ln = getattr(p, "whatsapp" if lane == LANE_WHATSAPP else "enrichment", None)
            if ln is None or not ln.enabled() or ln.done.is_set():
                continue
            try:
                left = store.count_wa_pending(p.job_id) if lane == LANE_WHATSAPP else store.count_pending_enrichment(p.job_id)
                if int(left) > 0:
                    claimed += 1
                    if claimed >= cap:
                        return True
            except Exception:                                     # noqa: BLE001
                continue
        return False

    def _wa_lane_claimed(self, store: Store) -> bool:
        """W164 (CRM T1047): under the one-job-per-lane rule the WhatsApp lane is spoken for while ANY
        in-flight job still has numbers to check, even when that lane holds no slot right now (idle
        between batches, parked 5 min on a re-sync — W136/W137). `wa_free` flickered true in those gaps,
        the CRM offered WhatsApp-next jobs (#81 / #213 on MAC 11:49) and they only ever got parked."""
        if not lanes_mod.one_job_per_lane():
            return False
        with self._lock:
            pipes = [p for p in self._inflight.values() if p is not None]
        for p in pipes:
            wl = getattr(p, "whatsapp", None)
            if wl is None or not wl.enabled() or wl.done.is_set():
                continue
            try:
                if int(store.count_wa_pending(p.job_id)) > 0:
                    return True
            except Exception:                                     # noqa: BLE001
                continue
        return False

    def _lane_free(self, lane: str) -> int:
        return max(0, self._lane_cap(lane) - self._lane_busy(lane))

    def _lane_holder_label(self, store: Store, lane: str) -> str:
        """W155: the CRM job id (cloud_id) of the job holding `lane`'s gate, else its local id.
        W165: for Maps the holder is the Worker's `_disc_job`."""
        if lane == LANE_DISCOVERY:
            with self._lock:
                ids = sorted(self._disc_jobs)
        else:
            gate = lanes_mod.STAGE_GATES.get(lane)
            ids = gate.holder_ids() if gate is not None else []
        if not ids:
            return "?"
        # W161: a WhatsApp re-verify (agent.py, no local row) holds the gate as `-cloud_id`.
        if ids[0] < 0:
            return str(-ids[0])
        try:
            row = store.get_job(ids[0])
            return str(row["cloud_id"] or ids[0]) if row is not None else str(ids[0])
        except Exception:                                         # noqa: BLE001
            return str(ids[0])

    @staticmethod
    def _next_lane(store: Store, row: Any) -> str | None:
        """`job_next_lane` for a local jobs row, with the pending counts it needs."""
        if job_needs_discovery(row):
            return LANE_DISCOVERY
        jid = int(row["id"])
        try:
            enr = store.count_pending_enrichment(jid)
            wa = store.count_wa_pending(jid)
        except Exception:                                         # noqa: BLE001
            enr = wa = None
        return job_next_lane(row, enr, wa)

    def _shed_if_memory_high(self) -> None:
        """W151 / W183: RAM >= MEMORY_SHED_PCT held MEMORY_SHED_HOLD_SEC while jobs run -> recycle the
        browsers first, then park the newest running job (one action per MEMORY_SHED_COOLDOWN_SEC,
        never the last running job). The park text starts `parked by the memory guard` — what the
        CRM's `lead_gen_requeue_orphans()` re-queues on."""
        used = (last_memory() or {}).get("used_pct")
        now = time.monotonic()
        if used is None or float(used) < MEMORY_SHED_PCT:
            self._mem_high_since = None
            self._shed_recycled = False
            return
        if self._mem_high_since is None:
            self._mem_high_since = now
            return
        if now - self._mem_high_since < MEMORY_SHED_HOLD_SEC or now - self._last_shed_at < MEMORY_SHED_COOLDOWN_SEC:
            return
        with self._lock:
            self._shed_ids &= set(self._inflight)                        # forget the ones that left
            started = [(jid, self._start_lane.get(jid)) for jid in self._inflight if jid not in self._shed_ids]
        action, victim = shed_step(getattr(self, "_shed_recycled", False), started)
        if action == "none":
            return
        self._last_shed_at = now
        try:
            from webscraper.agent import DEVICE_NAME as dev
        except Exception:                                         # noqa: BLE001
            dev = ""
        dev = dev or "this machine"
        if action == "recycle":
            self._shed_recycled = True
            note = (f"RAM {float(used):.0f} % (>= {MEMORY_SHED_PCT:.0f} %) on {dev} for 2 min — "
                    f"recycling the browsers to free memory (W183)")
            try:
                from webscraper.browser_recovery import request_recycle
                request_recycle(note)
            except Exception:                                     # noqa: BLE001
                log.warning("memory shed: recycle request failed", exc_info=True)
            self._job_log([jid for jid, _ in started], note)
            return
        self._shed_recycled = False                               # the next episode step recycles again
        self._shed_ids.add(victim)
        msg = (f"parked by the memory guard: RAM ≥{MEMORY_SHED_PCT:.0f} % on {dev} (W183) — "
               f"{float(used):.0f} % used after a browser recycle; re-queued, resumes on another machine "
               f"or here once memory frees")
        try:
            store = Store()
            try:
                store.update_job(victim, stop_requested=1, message=msg)
                store.log(victim, "job", msg, "warn")
            finally:
                store.close()
            log.warning("memory %s%% >= %s%% for %ds after a recycle — parking the newest job #%s (W183)",
                        used, MEMORY_SHED_PCT, int(MEMORY_SHED_HOLD_SEC), victim)
        except Exception:                                         # noqa: BLE001
            log.warning("memory shed: could not park job #%s", victim, exc_info=True)

    @staticmethod
    def _job_log(job_ids: list[int], msg: str) -> None:
        try:
            store = Store()
            try:
                for jid in job_ids:
                    store.log(jid, "job", msg, "warn")
            finally:
                store.close()
        except Exception:                                         # noqa: BLE001
            log.debug("W183 job log failed", exc_info=True)

    def capacity(self) -> dict[str, Any]:
        """Sent to the CRM (`agent.py` CrmCloud `jobs`/`claim` payloads) so the Edge
        Function can decide whether to offer this machine another job — W144: one flag PER
        LANE (`maps_free` / `enrich_free` / `wa_free`), the CRM offers a job of that kind
        (needs-Maps / enrichment-only / WhatsApp-only) for every idle lane and treats the
        machine as not busy while any of the three is true. `lanes_free` = any of them
        (back-compat), `discovery_free` unchanged, `max_inflight` / `hard_max` = the crash
        guard, `lane_slots` = busy/cap per lane for the CRM agents table.

        W139 (CRM T1016): jobs already CLAIMED from the CRM but not started yet (mirrored into
        the local queue) count against the lane they will take — otherwise one poll per 5 s
        claimed one more job each time (ASUS/DELL, 2026-10-04 21:20 IST)."""
        mem = _cached_memory()
        blocked = memory_blocked()
        pending = 0
        pending_by = {LANE_DISCOVERY: 0, LANE_ENRICHMENT: 0, LANE_WHATSAPP: 0}
        account = False
        wa_claimed = False                                            # W164
        enr_claimed = False                                           # W167
        try:
            s = Store()
            try:
                with self._lock:
                    started = set(self._inflight)
                mirrored = [r for r in s.queued_jobs()
                            if r["cloud_id"] is not None and int(r["id"]) not in started]
                pending = len(mirrored)
                for r in mirrored:
                    ln = self._next_lane(s, r)
                    if ln in pending_by:
                        pending_by[ln] += 1
                account = wa_account_usable(s)
                wa_claimed = self._wa_lane_claimed(s)             # W164
                enr_claimed = self._lane_claimed(s, LANE_ENRICHMENT)  # W167
            finally:
                s.close()
        except Exception:                                         # noqa: BLE001
            pending = 0
        busy = {ln: self._lane_busy(ln) for ln in pending_by}
        cap = {ln: self._lane_cap(ln) for ln in pending_by}
        with self._lock:
            inflight = len(self._inflight) + pending
            guard = max_inflight_jobs()
            ok = (not blocked) and inflight < guard
            # W149: the Maps flag allows the one overflow slot `may_start_job` grants a discovery
            # job (inflight <= guard), so the CRM still offers discovery work at the guard.
            # W217: up to cap[discovery] Maps jobs (headroom-gated); a 2nd+ one never uses the W149
            # overflow slot — it must fit under the guard.
            d_taken = busy[LANE_DISCOVERY] + pending_by[LANE_DISCOVERY]
            maps_free = ((not blocked) and d_taken < cap[LANE_DISCOVERY]
                         and (inflight <= guard if d_taken == 0 else inflight < guard))
            enrich_free = ok and not enr_claimed and cap[LANE_ENRICHMENT] - busy[LANE_ENRICHMENT] - pending_by[LANE_ENRICHMENT] > 0   # W167
            wa_free = (ok and account and not wa_claimed                                 # W164
                       and cap[LANE_WHATSAPP] - busy[LANE_WHATSAPP] - pending_by[LANE_WHATSAPP] > 0)
            # W186: a lane paused by hand on the CRM takes no new work.
            lanes_paused = sorted(_paused_lanes_safe())
            maps_free = maps_free and LANE_DISCOVERY not in lanes_paused
            enrich_free = enrich_free and LANE_ENRICHMENT not in lanes_paused
            wa_free = wa_free and LANE_WHATSAPP not in lanes_paused
            return {"pipelining": True,
                    "discovery_free": (busy[LANE_DISCOVERY] < cap[LANE_DISCOVERY]) and not blocked,
                    "maps_free": maps_free, "enrich_free": enrich_free, "wa_free": wa_free,
                    "wa_off": _wa_off_safe(),                         # W184
                    "lanes_paused": lanes_paused,                     # W186
                    "lanes_free": maps_free or enrich_free or wa_free,
                    "lane_slots": {
                        LANE_DISCOVERY: {"busy": busy[LANE_DISCOVERY], "cap": cap[LANE_DISCOVERY],
                                         "max": lanes_mod.maps_slots()},             # W217
                        LANE_ENRICHMENT: {"busy": busy[LANE_ENRICHMENT], "cap": cap[LANE_ENRICHMENT]},
                        LANE_WHATSAPP: {"busy": busy[LANE_WHATSAPP], "cap": cap[LANE_WHATSAPP],
                                        "account": account}},
                    "inflight": inflight, "started": len(self._inflight),
                    "max_inflight": guard, "hard_max": guard,
                    "memory_pct": mem.get("used_pct")}

    def run(self) -> None:
        # W168 (CRM T1047): DELL 13:2x — "did not start within 5 min — the agent's worker thread is dead".
        # One unhandled exception in a tick used to end the Worker thread for good (every queued job then
        # died by the 5-min failer until the agent restarted itself). A tick that raises is logged with
        # its traceback (the agent log syncs to the CRM) and the loop carries on.
        while True:
            try:
                self._tick()
            except Exception:                                 # noqa: BLE001
                log.exception("worker tick failed — continuing after 2 s (W168)")
                time.sleep(2.0)

    def _tick(self) -> None:  # noqa: C901 — linear orchestration, fine
        """One pass of the scheduler: reap finished jobs, free the Maps tab, start what fits, wait."""
        # 1. reap finished job threads.
        for jid in [j for j, th in self._threads.items() if not th.is_alive()]:
            del self._threads[jid]
            with self._lock:
                self._inflight.pop(jid, None)
                self._start_lane.pop(jid, None)
                self._disc_jobs.pop(jid, None)

        # 2. free each discovery slot once its job no longer needs the Maps tabs (W217: any number).
        with self._lock:
            disc = [(j, self._inflight.get(j)) for j in self._disc_jobs]
        for disc_job, disc_pipe in disc:
            if disc_pipe is not None and disc_pipe.discovery_slot_free():
                with self._lock:
                    self._disc_jobs.pop(disc_job, None)

        # 3. W144: start the next queued job whose FIRST lane has a free slot right now —
        # Maps tab free for a discovery job, an enrichment / WhatsApp gate slot (minus lanes
        # already on the gate and starts already promised) for a lane-only job, plus a usable
        # account for WhatsApp. Lanes of a started job queue on the gates as before (W122/
        # W136), so a start never blocks a running job's lane. `max_inflight_jobs()` is only
        # the crash guard; W129 memory still holds every new start.
        mem_blocked = memory_blocked()
        self._shed_if_memory_high()                          # W151
        with self._lock:
            n_inflight = len(self._inflight)
            max_inf = max_inflight_jobs()
            n_disc = len(self._disc_jobs)
        # W217: the first Maps job as before; a 2nd+ only with headroom and under the crash guard.
        disc_free = n_disc == 0 or (n_disc < maps_cap_now(n_disc) and n_inflight < max_inf)
        room = n_inflight < max_inf + 1          # W149: +1 = the discovery overflow slot
        if room and mem_blocked:
            now = time.monotonic()
            if now - self._last_mem_note >= 300:
                self._last_mem_note = now
                mem = _cached_memory()
                limit = f"{memory_start_max_pct():g}"
                log.warning("not starting a new job — memory %s%% used (limit %s%%)",
                            mem.get("used_pct"), limit)
        if room and not mem_blocked:
            store = Store()
            job = None
            lane: str | None = None
            try:
                wa_account = wa_account_usable(store)
                enr_free = self._lane_free(LANE_ENRICHMENT)
                wa_free = self._lane_free(LANE_WHATSAPP)
                # W167: a lane an in-flight job still has work for is not free, even between batches
                if enr_free and self._lane_claimed(store, LANE_ENRICHMENT):
                    enr_free = 0
                if wa_free and self._lane_claimed(store, LANE_WHATSAPP):
                    wa_free = 0
                # W186: a paused lane starts no new job here (the job stays queued locally)
                _lp = _paused_lanes_safe()
                if LANE_ENRICHMENT in _lp:
                    enr_free = 0
                if LANE_WHATSAPP in _lp:
                    wa_free = 0
                if LANE_DISCOVERY in _lp:
                    disc_free = False
                # First queued job whose window is open and whose next lane has room; jobs
                # outside their window show 'waiting'. The CRM queues highest-priority-first.
                with self._lock:
                    running_ids = set(self._inflight)
                for cand in store.queued_jobs():
                    if int(cand["id"]) in running_ids:
                        continue                  # W217: started, phase not flipped yet — never start twice
                    if not in_window(cand["window_start"], cand["window_end"]):
                        if cand["phase"] != "waiting":
                            store.update_job(int(cand["id"]), phase="waiting",
                                             message=f"waiting for run window {cand['window_start']}–{cand['window_end']}")
                        continue
                    nl = self._next_lane(store, cand)
                    if nl in _lp:
                        # W220: waiting for Start, not for a busy lane — never handed back meanwhile
                        self._wa_unstartable.pop(int(cand["id"]), None)
                        self._lane_wait_since.pop(int(cand["id"]), None)
                        continue
                    if not may_start_job(nl, disc_free=disc_free, enrich_free=enr_free, wa_free=wa_free,
                                         wa_account=wa_account, n_inflight=n_inflight, max_inflight=max_inf):
                        # W150: a cloud job that only needs WhatsApp, on a machine with no usable
                        # account, goes back to the CRM after WA_UNSTARTABLE_RELEASE_SEC instead of
                        # sitting here until the CRM's 5-min "did not start" error re-pins it to us.
                        # The 'no WhatsApp accounts' wording is what auto-heal step 8 re-queues UNPINNED.
                        cid_local = int(cand["id"])
                        is_cloud = cand["cloud_id"] is not None
                        first = self._wa_unstartable.setdefault(cid_local, time.monotonic())
                        since = self._lane_wait_since.setdefault(cid_local, time.monotonic())
                        if unstartable_release_due(nl, wa_account, is_cloud, time.monotonic() - first):
                            self._wa_unstartable.pop(cid_local, None)
                            self._lane_wait_since.pop(cid_local, None)
                            msg = ("WhatsApp verify skipped — no WhatsApp accounts usable on this machine right now "
                                   "(W150: released after %ds so a machine with a live session takes it)" % int(WA_UNSTARTABLE_RELEASE_SEC))
                            store.update_job(cid_local, phase="failed", status="failed", message=msg, stop_requested=1)
                            store.log(cid_local, "job", msg, "warn")
                            log.warning("job #%s (cloud #%s) released: %s", cid_local, cand["cloud_id"], msg)
                        elif lane_busy_release_due(nl, is_cloud, job_needs_discovery(cand), time.monotonic() - since):
                            # W155: one job per lane — hand it back rather than hold it unstarted.
                            self._wa_unstartable.pop(cid_local, None)
                            self._lane_wait_since.pop(cid_local, None)
                            msg = release_message(nl, self._lane_holder_label(store, nl), wa_account)
                            store.update_job(cid_local, phase="failed", status="failed", message=msg, stop_requested=1)
                            store.log(cid_local, "job", msg, "warn")
                            log.warning("job #%s (cloud #%s) released: %s", cid_local, cand["cloud_id"], msg)
                        elif nl != LANE_WHATSAPP or wa_account:
                            self._wa_unstartable.pop(cid_local, None)
                        continue                  # its lane is full (or no WA account) — leave it queued
                    self._wa_unstartable.pop(int(cand["id"]), None)
                    self._lane_wait_since.pop(int(cand["id"]), None)
                    job, lane = cand, nl
                    break
            finally:
                store.close()
            if job is not None:
                job_id = int(job["id"])
                with self._lock:
                    if lane == LANE_DISCOVERY:
                        self._disc_jobs[job_id] = self._free_maps_slot()          # W217
                        if len(self._disc_jobs) > 1:
                            log.info("job #%s starts Maps in slot %s alongside %d other Maps job(s) — "
                                     "machine has headroom (W217)", job_id, self._disc_jobs[job_id],
                                     len(self._disc_jobs) - 1)
                    self._inflight[job_id] = None
                    self._start_lane[job_id] = lane
                if lane != LANE_DISCOVERY:
                    log.info("job #%s needs no Maps — starting it for its %s lane alongside the running "
                             "jobs (W138/W144)", job_id, lane or "closing")
                th = threading.Thread(target=self._run_job, args=(job,), name=f"job-{job_id}", daemon=True)
                self._threads[job_id] = th
                th.start()

        self.wake.wait(timeout=2.0)
        self.wake.clear()

    def _run_job(self, job: sqlite3.Row) -> None:
        from webscraper.enrich import enrich_places
        from webscraper.maps import Pacing, run_scrape

        store = Store()
        try:
            job_id = int(job["id"])
            # W46: a job that never logs its first tile is invisible from the CRM otherwise.
            log.info("job #%s starting: %r near %r (headless=%s)", job_id, job["query"][:60], job["location"], bool(job["headless"]))
            # ── time budget ─────────────────────────────────────────────────────────
            # `max_minutes` is the GOOGLE MAPS cap, not the whole job (settings.
            # maps_budget_frac defaults to 1.0): "search leads on google maps for 30 mins
            # and then stop that and start research on leads website and linkedin, insta,
            # fb, whatsapp numbers, summary". So the discovery half stops at the cap and
            # the research half then runs on a budget of its own (enrich_budget_frac).
            # Set MAPS_BUDGET_FRAC + ENRICH_BUDGET_FRAC to make the cap cover everything.
            max_minutes = job["max_minutes"]
            bud = eta_mod.budgets(max_minutes)
            t_now = time.monotonic()
            deadline = (t_now + bud["maps_sec"]) if bud["maps_sec"] else None
            # Link collection gets at most 40% of the MAPS budget. A wide radius tiles into
            # thousands of sub-searches, so without this split the collection phase burns
            # the whole limit and the job finishes with links found but zero leads scraped.
            collect_until = (t_now + bud["collect_sec"]) if bud["collect_sec"] else None
            # The deadline goes into the row as wall-clock too: the ETA is computed in the
            # API handler and in the agent loop, neither of which can see this thread's
            # monotonic clock.
            #
            # `enrich_deadline_at` is NO LONGER SET (2026-08-23). Under the lane model
            # `max_minutes` caps discovery only and the other two lanes drain the backlog,
            # so a second deadline would re-create exactly the bug the lanes fixed: on job
            # #6 that budget expired and WhatsApp was cut off after 2 of 30 numbers. The
            # column stays for old rows; nothing writes it any more.
            store.update_job(job_id, maps_deadline_at=_wall(bud["maps_sec"]))
            time_up = {"flag": False}
            # Which Store the discovery closures below talk to. It starts as the worker
            # thread's, and `_discovery` swaps in the discovery LANE's the moment it starts
            # running — because sqlite3 connections are bound to the thread that opened
            # them, and these closures now execute on the lane thread, not this one.
            # Binding `store` as a default argument (the previous shape) captured the
            # worker's connection and raised
            #   "SQLite objects created in a thread can only be used in that same thread"
            # on the first stop check of every job.
            disc = {"store": store}

            def should_stop(j=job_id) -> bool:
                """Discovery's stop predicate: the user's Stop button, or the Maps cap.
                The other two lanes watch only Stop — see lanes.py."""
                s = disc["store"]
                if s.stop_requested(j):
                    return True
                if deadline is not None and time.monotonic() >= deadline:
                    if not time_up["flag"]:
                        time_up["flag"] = True
                        s.update_job(j, message=(
                            f"Maps time limit ({max_minutes} min) reached — discovery stopped; "
                            f"enrichment and WhatsApp keep going on what was found"))
                    return True
                return False

            w_start, w_end = job["window_start"], job["window_end"]

            def wait_if_paused(j=job_id) -> None:
                """Block between places while the run window is closed (checked every 30 s)."""
                nonlocal deadline, collect_until
                s = disc["store"]
                # W186: the Maps lane paused by hand on the CRM Systems page

                def _note(m: str) -> None:
                    s.log(j, LANE_DISCOVERY, m)                   # W220: in the job log too
                    s.update_job(j, message=m)
                t_pause = time.monotonic()
                was_paused = lanes_mod.lane_paused(LANE_DISCOVERY)
                lanes_mod.wait_while_paused(j, LANE_DISCOVERY, lambda: s.stop_requested(j), _note)
                if was_paused:                                    # W220: paused time is not Maps time
                    gone = time.monotonic() - t_pause
                    if collect_until is not None:
                        collect_until += gone
                    if deadline is not None:
                        deadline += gone
                        s.update_job(j, maps_deadline_at=_wall(max(1.0, deadline - time.monotonic())))
                paused = False
                while not in_window(w_start, w_end) and not s.stop_requested(j):
                    if not paused:
                        s.update_job(j, message=f"paused — outside run window {w_start}–{w_end}")
                        paused = True
                    time.sleep(30)
                if paused:
                    s.update_job(j, message="resumed")

            try:
                t0 = now_iso()
                # A re-enrich used to short-circuit here into its own sequential crawl and
                # `continue` — which meant it never reached the lane Pipeline, so WhatsApp
                # verification could NOT run alongside it however the job was configured.
                # Now it just prepares the rows and falls through: DiscoveryLane disables
                # itself when `reenrich_only` is set (no Maps visit), while the enrichment
                # and WhatsApp lanes run concurrently over the scoped leads.
                if job["reenrich_only"]:
                    # Hand the lane its work by resetting the rows worth retrying. Scoped to
                    # `place_keys` when the CRM asked for a subset, so "Re-enrich (24)" is 24
                    # leads and not the whole job.
                    keys = store.job_place_keys(job_id)
                    rows = [r for r in store.places(job_id) if not keys or r["place_key"] in keys]
                    # W71: `pending` is in the retry set too — a row left pending by a run
                    # that never reached it is work, not history. Two crawls is the cutoff
                    # (T441): "re-enrich queued for 0 lead(s) (scoped to 14)" three times
                    # in twenty minutes on the PC was 14 leads that had already failed
                    # twice, once with the window open. Nothing here can improve on that.
                    retry, settled = [], []
                    for r in rows:
                        if r["enrich_status"] not in ("failed", "thin", "pending"):
                            continue
                        if int(r["enrich_attempts"] if "enrich_attempts" in r.keys() else 0) >= 2 \
                                and r["enrich_status"] != "pending":
                            settled.append(r)
                        else:
                            retry.append(r)
                    for r in retry:
                        store.update_enrichment(job_id, r["place_key"], reenrich_reset(r))
                    missing = len(keys) - len(rows) if keys else 0
                    store.log(job_id, "job",
                              f"re-enrich queued for {len(retry)} lead(s)"
                              + (f" (scoped to {len(keys)})" if keys else " (whole job)")
                              + (f" · {len(settled)} gave up after 2 tries" if settled else "")
                              + (f" · {missing} not on this machine" if missing > 0 else ""),
                              "warn" if (settled or missing > 0) and not retry else "info")

                store.update_job(job_id, phase="scraping", status="running", message="opening Google Maps…",
                                 started_at=t0, scrape_started_at=t0)
                pacing = Pacing(delay_sec=float(job["delay_sec"] or settings.delay_sec))
                # How many places the remaining budget could realistically visit. Collecting
                # links beyond that is pure loss - it is time taken away from scraping the
                # ones already found. +30% headroom for links that turn out to be dupes or
                # fall outside the radius on their exact coordinates.
                collect_target = None
                if bud["maps_sec"]:
                    scrape_seconds = bud["maps_sec"] - (bud["collect_sec"] or 0)
                    collect_target = max(50, int(scrape_seconds / max(pacing.delay_sec, 1.0) * 1.3))

                # Multi-location: a job can carry several {location, radius_km, lat, lng} areas.
                # Each area is scraped in turn; counters accumulate; the (job_id, place_key) PK
                # de-dupes a business that shows up in two overlapping areas.
                areas = _job_areas(job)
                agg = {"scraped_base": 0, "links_total": 0}
                area_label = {"txt": ""}

                def on_event(kind: str, data: dict[str, Any]) -> None:
                    # Local rebind: every `store.…` below therefore uses the DISCOVERY
                    # LANE's connection, since this callback fires on that thread.
                    store = disc["store"]
                    pfx = area_label["txt"]
                    if kind == "center":
                        store.update_job(job_id, center_lat=data["lat"], center_lng=data["lng"],
                                         message=f"{pfx}centre {data['lat']:.4f},{data['lng']:.4f}")
                    elif kind == "center_failed":
                        store.update_job(job_id, message=f"{pfx}couldn't resolve the location on Maps — radius ignored")
                    elif kind == "tiles":
                        store.set_tiles(job_id, total=int(data["count"]))                # W158
                        store.update_job(job_id, message=f"{pfx}radius split into {data['count']} search tiles…")
                    elif kind == "tile_split":
                        # W50: a tile that hit Maps' result cap is being re-searched as 4 finer tiles.
                        store.log(job_id, "discovery",
                                  f"tile {data['tile']} was full ({data['hits']} results at {data['from_km']} km) → "
                                  f"split into {data['children']} tiles of {data['to_km']} km · {data['tiles']} tiles now")
                    elif kind == "links":
                        tile = f" · tile {data['tile']}/{data['tiles']}" if data.get("tiles", 1) > 1 else ""
                        store.update_job(job_id, links_found=agg["links_total"] + data["count"],
                                         message=f"{pfx}collecting places from the results list{tile}…")
                    elif kind == "cap_reached":
                        store.log(job_id, "discovery",
                                  f"Maps cap reached: {data['count']} places (job limit {data['limit']}) — "
                                  f"discovery done, remaining {data['skipped_keywords']} keyword(s) skipped")
                    elif kind == "links_done":
                        store.log(job_id, "discovery",
                                  f"Google Maps offered {data['count']} places — opening each one"
                                  + (f" ({data.get('skipped_known', 0)} already in the system skipped)" if data.get("skipped_known") else "")
                                  + (f" ({data.get('skipped_far', 0)} outside the radius skipped)" if data.get("skipped_far") else ""))
                        notes = []
                        if data.get("skipped_far"):
                            notes.append(f"{data['skipped_far']} outside radius")
                        if data.get("skipped_known"):
                            notes.append(f"{data['skipped_known']} already in the system")
                        extra = f" ({', '.join(notes)} dropped)" if notes else ""
                        store.update_job(job_id, links_found=agg["links_total"] + data["count"],
                                         skipped_known=data.get("skipped_known", 0),
                                         message=f"{pfx}{data['count']} places found{extra}, opening each one…")
                    elif kind == "place":
                        store.update_job(job_id, scraped_count=agg["scraped_base"] + data["i"])
                        try:
                            pl = data.get("place")
                            store.log(job_id, "discovery",
                                      f"{data['i']}/{data['n']} {(getattr(pl, 'name', None) or '?')[:50]} · "
                                      f"{getattr(pl, 'phone', None) or 'no phone'} · {getattr(pl, 'website', None) or 'no website'}")
                        except Exception:                          # noqa: BLE001
                            pass
                    elif kind == "far":
                        store.update_job(job_id, scraped_count=store.get_job(job_id)["scraped_count"] + 1,
                                         skipped_far=data["skipped"],
                                         message=f"{pfx}skipped {data['skipped']} outside radius (last: {data['name']}, {data['distance_km']} km)")
                        if data.get("reason") == "location_drift":
                            # W117: this one was rejected against the independently geocoded
                            # location, not the (possibly drifted) search centre.
                            agg["drift_far"] = agg.get("drift_far", 0) + 1
                    elif kind == "location_drift":
                        # W117: the median-of-results centre disagreed with the geocode by
                        # more than the drift threshold — the geocoded centre was used instead.
                        store.log(job_id, "discovery",
                                  f"{pfx}Maps results looked like they drifted {data['km']} km from "
                                  f"the geocoded location — using the geocoded centre instead")
                    elif kind == "captcha":
                        store.update_job(job_id, message=f"{pfx}Google captcha — backing off {data['backoff_sec']:.0f}s")
                    elif kind == "skip":
                        store.update_job(job_id, message=f"{pfx}skipped one ({data['reason']})")
                    elif kind == "tile":
                        # W26 collector: one line per tile so the log shows links landing
                        # while the opener is already working through the earlier ones.
                        store.set_tiles(job_id, total=int(data["tiles"]), done=int(data["tile"]))   # W158
                        store.log(job_id, "discovery",
                                  f"tile {data['tile']}/{data['tiles']}: +{data['added']} links, total {data['total']}")
                    elif kind == "collect_failed":
                        store.log(job_id, "discovery",
                                  f"link collection stopped: {data['error']} — opening what was found", "warn")
                    elif kind == "browser_restart":
                        store.log(job_id, "discovery",
                                  f"browser died during {data['where']} — relaunched ({data['attempt']})", "warn")
                    elif kind == "browser_recycled":            # W120 (CRM T767): planned, not a crash
                        unit = "tiles" if data.get("where") == "collector" else "places"
                        store.log(job_id, "discovery",
                                  f"browser recycled after {data['count']} {unit} to release memory")
                    elif kind == "links_budget":
                        why = ("collection time up" if data.get("reason") == "time"
                               else "enough places for the time left")
                        store.update_job(job_id, message=(
                            f"{pfx}{why} at tile {data['tile']}/{data['tiles']} — "
                            f"scraping the {data['count']} places found so far"))
                    elif kind == "plan":                       # W112: coverage for the CRM
                        store.update_job(job_id, collect_stats=data)
                    elif kind == "tile_retry":                 # W111
                        store.log(job_id, "discovery",
                                  f"tile {data['tile']}/{data['tiles']}: Google Maps timed out — retrying it once ({data['error']})", "warn")
                    elif kind == "tile_failed":                # W111
                        store.log(job_id, "discovery",
                                  f"tile {data['tile']}/{data['tiles']}: Google Maps timed out twice — skipped this tile, carrying on ({data['error']})", "warn")
                    elif kind == "abort":
                        store.update_job(job_id, message=f"{pfx}{data['reason']}")

                # ── the three lanes ─────────────────────────────────────────────────
                # Discovery's body stays here (it needs these closures); enrichment and
                # WhatsApp run beside it in their own threads, pulling leads out of the
                # `places` table as discovery writes them. See lanes.py for why the table
                # is the queue and why each lane owns its own Store.
                def _discovery(lane: Lane) -> str | None:
                    # This runs on the discovery lane's thread. Point every closure above
                    # at that lane's own Store before touching the DB.
                    disc["store"] = lane.store
                    store = lane.store
                    stub_pass = {"done": False}     # W98: the reopen-stubs pass runs at most once per run

                    def _open_pending(message: str) -> None:
                        """Open only the links never visited (or handed back by
                        `reopen_stub_links`) — one pass, no new Maps search (T172)."""
                        from webscraper.maps import FeedCard
                        pend = [FeedCard(href=r["href"], name=r["name"], rating=r["rating"],
                                         reviews_count=r["reviews"], lat=r["lat"], lng=r["lng"])
                                for r in store.pending_links(job_id)]
                        if not pend:
                            return
                        store.update_job(job_id, message=message.format(n=len(pend)))
                        a0 = areas[0]
                        run_scrape(store, job_id, job["query"], a0["location"], 0, pacing,
                                   # W65 (user directive 2026-09-08): Google Maps always runs
                                   # with its window shown. Headless Maps serves the lite
                                   # layout — no review count, and the panel often never
                                   # renders at all, which is where the "saved as a stub"
                                   # leads come from. There is nothing to ask about.
                                   headless=False, country=job["country"],
                                   on_event=on_event, should_stop=should_stop,
                                   radius_km=a0["radius_km"], wait_if_paused=wait_if_paused,
                                   is_paused=lambda: lanes_mod.lane_paused(LANE_DISCOVERY),   # W220
                                   center=a0["center"], known_keys=None,
                                   preset_links=pend, profile_slot=self.maps_slot_of(job_id))

                    def _reopen_stubs() -> int:
                        # W62: places whose panel never opened count as pending too. Their
                        # link says opened=1, so without this they were invisible to every
                        # re-run the CRM offers (see Store.reopen_stub_links).
                        stub_pass["done"] = True
                        again = store.reopen_stub_links(job_id)
                        if again:
                            store.log(job_id, "discovery",
                                      f"re-opening {again} place(s) saved without their details")
                        return again

                    # "Extend & scrape the pending N": open only the links the capped run
                    # never visited — one pass, no new Maps search (T172).
                    if int(_col(job, "discovery_pending", 0) or 0):
                        _reopen_stubs()
                        _open_pending("opening the {n} places the last run never reached…")
                        store.update_job(job_id, discovery_pending=0)
                        areas_to_run: list = []
                    else:
                        areas_to_run = list(areas)
                    # W118 (CRM T765): 'only new businesses' also skips places ANY OTHER
                    # machine already scraped, not just this one's local sqlite. Fetched ONCE
                    # per job start (a network call), never per area/tile — the collector
                    # thread only ever sees the already-merged set (CLAUDE.md: it never calls
                    # a lane callback). An old Edge Fn / a down CRM / the SaaS `Cloud` (no
                    # such method) all degrade to "no cloud keys", never to a failed job.
                    known_cloud = (fetch_known_cloud_keys(bool(job["unique_new"]), self.known_keys_fetcher,
                                                           job["country"], job_id)
                                   if areas_to_run else set())
                    for idx, area in enumerate(areas_to_run):
                        if should_stop():
                            break
                        area_label["txt"] = (f"area {idx + 1}/{len(areas)} ({area['location'] or 'anywhere'}): "
                                             if len(areas) > 1 else "")
                        known_local = store.all_place_keys() if job["unique_new"] else None
                        known = (known_local | known_cloud) if known_local is not None else None
                        if known_local is not None and idx == 0:
                            store.log(job_id, "discovery",
                                      f"known places skipped: local {len(known_local)} + cloud {len(known_cloud)}")
                        run_scrape(store, job_id, job["query"], area["location"], int(job["max_places"]), pacing,
                                   headless=False, country=job["country"],   # W65 — see above
                                   on_event=on_event, should_stop=should_stop,
                                   radius_km=area["radius_km"], wait_if_paused=wait_if_paused,
                                   is_paused=lambda: lanes_mod.lane_paused(LANE_DISCOVERY),   # W220
                                   center=area["center"], known_keys=known,
                                   collect_until=collect_until, collect_target=collect_target,
                                   profile_slot=self.maps_slot_of(job_id))           # W217
                        cur = store.get_job(job_id)
                        agg["scraped_base"] = int(cur["scraped_count"] or 0)
                        agg["links_total"] = int(cur["links_found"] or 0)

                    # W98: discovery finishes its own leftovers. A run that opened every link
                    # could still end "completed" with places saved from the feed card whose
                    # panel never rendered (#6611: 795/795 opened, 103 stubs) — and only a
                    # CRM re-run with discovery_pending ever reopened them, so the job flipped
                    # Incomplete instead. One extra pass over the stubs, before the lane
                    # reports; never when the clock ran out or a stop was asked for.
                    if (not stub_pass["done"] and not time_up["flag"] and not should_stop()
                            and _reopen_stubs()):
                        _open_pending("re-opening {n} place(s) saved without their details…")

                    # Record how fast Maps actually went, so the NEXT job's ETA is grounded
                    # in this machine's real pace instead of a constant (W4).
                    _after_maps = store.get_job(job_id)
                    _record_rate(store, job_id, "scraping", _after_maps["scraped_count"],
                                 _after_maps["scrape_started_at"])
                    if store.stop_requested(job_id):
                        return lanes_mod.R_STOPPED
                    # W117: every place this job found was rejected as drifted (geocoded
                    # location says otherwise) and nothing real was saved — say so, instead
                    # of the honest-sounding "completed" that used to mask a 0-result job.
                    _final = store.get_job(job_id)
                    if agg.get("drift_far") and not int(_final["scraped_count"] or 0):
                        loc = (areas[0]["location"] if areas else "") or job.get("query") or "?"
                        return f'location_drift: Maps returned results near the searcher, none near "{loc}"'[:200]
                    # `time_up` is set by should_stop() the moment the Maps deadline passes,
                    # which is the difference between "found everything" and "ran out of
                    # clock" — previously indistinguishable in the UI.
                    return lanes_mod.R_MAPS_CAP if time_up["flag"] else lanes_mod.R_COMPLETED

                # W64: check the WhatsApp profiles BEFORE the lanes start. It is a headless
                # page load, a few seconds, and it is the difference between the Systems
                # tab claiming a session exists because a folder does, and it knowing. The
                # lanes then keep it current for free — every session they open records
                # what it found — and the same probe runs again at the end.
                # W66: and say so ON THE JOB, not just on the machine's card. A run whose
                # WhatsApp lane is going to stop before it starts should say that in its own
                # first log line, where whoever opens the job will actually read it.
                _refresh_wa_status(store, "before job")
                try:
                    from webscraper.store import Store as _S
                    accts = _S().list_wa_accounts()
                    # W71: the lane rotates across every linked account and needs only one.
                    # A spare that is not linked is a note, not a threat — the PC's log
                    # said "spare1: NOT linked — the WhatsApp lane will stop" under a
                    # linked `main`, and the lane ran fine.
                    any_linked = any(str(a.get("status") or "") == "logged_in" for a in accts)
                    for a in accts:
                        st = str(a.get("status") or "unchecked")
                        if st == "logged_in":
                            msg, lvl = "linked", "info"
                        elif st == "logged_out":
                            msg = "NOT linked" + ("" if any_linked else " — the WhatsApp lane will stop")
                            lvl = "info" if any_linked else "warn"
                        else:
                            msg, lvl = "unchecked", "info" if any_linked else "warn"
                        store.log(job_id, "job", f"WhatsApp profile {a['name']}: {msg}", level=lvl)
                except Exception:                                 # noqa: BLE001
                    log.debug("could not log the WhatsApp state onto the job", exc_info=True)
                pipe = Pipeline(job_id, dict(job), _discovery)
                with self._lock:
                    self._inflight[job_id] = pipe
                reasons = pipe.run()
                log.info("job %s lanes finished: %s", job_id, reasons)

                # The job is 'stopped' only if the USER stopped it. A lane that hit the Maps
                # cap, the WhatsApp daily cap or its own error still leaves a finished job —
                # the per-lane reason says which, so "2 / 30 · done" can no longer happen.
                #
                # W83 (CRM T501): written FIRST. The after-job WhatsApp probe and the
                # Supabase push used to run before this line — up to two minutes with no
                # counter moving and nothing logged — so the stall watchdog stopped jobs
                # whose every lane had just completed, and the CRM showed them as Error
                # (#1619, #1634). Housekeeping now happens on a job that already reads done.
                user_stopped = store.stop_requested(job_id)
                final = "stopped" if user_stopped else "done"
                note = pipe.summary()
                # W156 (CRM T1047): a job PARKED by W151 (memory) or W153 (lane rule) carries its park
                # text in `message`; `agent.py` reports `message` to the CRM and `lead_gen_requeue_orphans()`
                # matches on it. Writing the lane summary over it here is why MAC's #22556 reached the CRM
                # as "discovery: completed · enrichment: completed · whatsapp: stopped" (never re-queued).
                try:
                    prev = str((store.get_job(job_id) or {})["message"] or "")
                except Exception:                                 # noqa: BLE001
                    prev = ""
                if user_stopped and prev.startswith("parked by"):
                    note = f"{prev} · {note}"
                store.update_job(job_id, phase=final, status=final, message=note)
                store.log(job_id, "job", f"job {final} — {note}")

                _refresh_wa_status(store, "after job")

                # push to Supabase (best-effort; no-op when not configured / table missing)
                try:
                    from webscraper import supa
                    if supa.enabled():
                        n = supa.push_job(store, job_id)
                        if n:
                            log.info("pushed %d leads to Supabase for job %s", n, job_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("supabase push error: %s", e)
                store.finish_job(job_id, final, note)
            except Exception as e:  # noqa: BLE001 — keep the worker alive for the next job
                log.exception("job %s failed", job_id)
                store.update_job(job_id, phase="failed", status="failed", message=str(e)[:300])
                store.finish_job(job_id, "failed", str(e)[:300])
            finally:
                store.close()
        finally:
            # W122: free this job's slot even if it crashed before its discovery ended —
            # otherwise a job that dies early would wedge the discovery slot forever.
            with self._lock:
                self._inflight.pop(job_id, None)
                self._start_lane.pop(job_id, None)
                self._disc_jobs.pop(job_id, None)
            # W183 (CRM T1101): sweep Playwright drivers / Chromes on our profiles that no live
            # webscraper process owns (off-thread: the Windows listing is a ~1 s CIM call).
            try:
                from webscraper.browser_recovery import reap_strays
                threading.Thread(target=reap_strays, args=(f"after job #{job_id}",),
                                 name="w183-reap", daemon=True).start()
            except Exception:                                     # noqa: BLE001
                pass
            store.close()


worker = Worker()


@app.on_event("startup")
def _start_worker() -> None:
    # A job that was mid-run when the server died is re-queued, not lost.
    s = Store()
    s.conn.execute("UPDATE jobs SET phase='queued', stop_requested=0 WHERE phase IN ('scraping','enriching')")
    s.conn.commit()
    s.close()
    if not worker.is_alive():
        worker.start()


# ── api ───────────────────────────────────────────────────────────────────────
class JobIn(BaseModel):
    query: Optional[str] = Field(None, max_length=400)   # single term; or use `keywords`
    location: Optional[str] = Field(None, max_length=120)
    max_places: int = Field(50, ge=0, le=100000)   # 0 = unlimited (everything Maps returns / all tiles)
    delay_sec: float = Field(settings.delay_sec, ge=1, le=120)
    headless: bool = settings.headless
    enrich: bool = True
    # "" / None = auto: per-lead country from the Maps address, job falls back to DEFAULT_COUNTRY
    country: Optional[str] = Field(None, max_length=2)
    radius_km: Optional[float] = Field(None, ge=0.3, le=500)
    window_start: Optional[str] = Field(None, pattern=r"^\d{2}:\d{2}$")   # local HH:MM
    window_end: Optional[str] = Field(None, pattern=r"^\d{2}:\d{2}$")
    center_lat: Optional[float] = Field(None, ge=-90, le=90)    # pinned on the map picker
    center_lng: Optional[float] = Field(None, ge=-180, le=180)
    max_minutes: Optional[int] = Field(None, ge=1, le=24 * 60)   # stop scraping N minutes after start
    draft: bool = False                                          # save without queueing
    unique_new: bool = False                                     # skip places already scraped by any job
    research: bool = False                                       # AI summary / owner / team pass
    wa_verify: bool = False                                      # check each number against WhatsApp Web
    keywords: Optional[list[str]] = None                         # multiple search terms (joined into query)
    # Multi-area: [{location, radius_km, lat, lng}]. When set (len>1) it wins over the single
    # location/radius above; the first entry is mirrored into those columns for back-compat.
    locations: Optional[list[dict[str, Any]]] = None


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _job_dict(r: Any, store: Store | None = None) -> dict[str, Any]:
    """Row → dict plus derived `running`, `elapsed_sec`, and the phase/ETA block.

    `store` is optional only so callers that already closed theirs still work; without
    it there is no rate history, so every ETA comes back as "estimating".
    """
    d = dict(r)
    phase = d.get("phase")
    d["running"] = phase in ("scraping", "enriching", "researching", "verifying_wa")
    d["window_open"] = in_window(d.get("window_start"), d.get("window_end"))
    now = datetime.now(timezone.utc)
    started = _ts(d.get("started_at")) or (_ts(d.get("created_at")) if phase != "queued" else None)
    finished = _ts(d.get("finished_at")) if phase in ("done", "stopped", "failed") else None
    d["elapsed_sec"] = round(((finished or now) - started).total_seconds()) if started else None

    # Phases + ETA come from the shared model (webscraper/eta.py) so the local UI, the
    # SaaS cloud and the CRM all render the same figures from the same rolling averages.
    summary = eta_mod.summarise(d, store, now)
    d["phases"] = summary["phases"]
    # The three concurrent lanes, with each one's runtime, end reason and success flag.
    # Forwarded so the page renders the SAME numbers the Python model computed — without
    # this the UI falls back to re-deriving lanes from raw columns in JS, i.e. a second
    # copy of this logic that can drift.
    d["lanes"] = summary["lanes"]
    d["eta_sec"] = summary["eta_sec"]
    d["phase_eta_sec"] = summary["phase_eta_sec"]
    d["estimating"] = summary["estimating"]
    # Seconds left on the budget capping the CURRENT phase — for scraping that is the
    # Maps cap the user set, after which discovery hands over to the research phases.
    d["time_left_sec"] = (round(summary["budget_left_sec"])
                          if summary["budget_left_sec"] is not None else None)
    return d


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "version": __version__, "worker_alive": worker.is_alive(),
            "current_job": worker.current_job, "inflight": worker.inflight_jobs()}


@app.post("/api/jobs")
def create_job(body: JobIn) -> dict[str, Any]:
    s = Store()
    try:
        locs = _clean_locations(body)
        primary = locs[0] if locs else {"location": (body.location or "").strip() or None,
                                        "radius_km": body.radius_km, "lat": None, "lng": None}
        loc = primary["location"]
        has_center = primary.get("lat") is not None and primary.get("lng") is not None
        if primary.get("radius_km") and not (loc or has_center):
            raise HTTPException(422, "radius needs a location (type one or pick it on the map)")
        win = (body.window_start, body.window_end) if (body.window_start and body.window_end) else (None, None)
        query = ", ".join(k.strip() for k in body.keywords if k.strip()) if body.keywords else (body.query or '').strip()
        if not query:
            raise HTTPException(422, "at least one keyword is required")
        job_id = s.create_job(query, loc, body.max_places,
                              body.delay_sec, phase="draft" if body.draft else "queued",
                              do_enrich=body.enrich, headless=body.headless,
                              country=(body.country or "").strip().upper() or None,
                              radius_km=primary.get("radius_km"), window_start=win[0], window_end=win[1],
                              center_lat=primary.get("lat") if has_center else None,
                              center_lng=primary.get("lng") if has_center else None,
                              max_minutes=body.max_minutes, unique_new=body.unique_new)
        s.update_job(job_id, do_research=int(body.research), do_wa_verify=int(body.wa_verify),
                     locations=json.dumps(locs) if len(locs) > 1 else None,
                     message="draft" if body.draft else "queued",
                     status="draft" if body.draft else "running")
        job = _job_dict(s.get_job(job_id), s)
    finally:
        s.close()
    if not body.draft:
        worker.wake.set()
    return job


@app.patch("/api/jobs/{job_id}")
def update_draft(job_id: int, body: JobIn) -> dict[str, Any]:
    """Edit a draft's fields (drafts only)."""
    s = Store()
    try:
        r = s.get_job(job_id)
        if not r:
            raise HTTPException(404, "no such job")
        if r["phase"] != "draft":
            raise HTTPException(409, "only drafts can be edited")
        locs = _clean_locations(body)
        primary = locs[0] if locs else {"location": (body.location or "").strip() or None,
                                        "radius_km": body.radius_km, "lat": None, "lng": None}
        has_center = primary.get("lat") is not None and primary.get("lng") is not None
        win = (body.window_start, body.window_end) if (body.window_start and body.window_end) else (None, None)
        query = ", ".join(k.strip() for k in body.keywords if k.strip()) if body.keywords else (body.query or '').strip()
        s.update_job(job_id, query=query or (body.query or '').strip(), location=primary["location"],
                     do_research=int(body.research), do_wa_verify=int(body.wa_verify),
                     locations=json.dumps(locs) if len(locs) > 1 else None,
                     max_places=body.max_places, delay_sec=body.delay_sec,
                     do_enrich=int(body.enrich), headless=int(body.headless),
                     country=(body.country or "").strip().upper() or None,
                     radius_km=primary.get("radius_km"), window_start=win[0], window_end=win[1],
                     center_lat=primary.get("lat") if has_center else None,
                     center_lng=primary.get("lng") if has_center else None,
                     max_minutes=body.max_minutes, unique_new=int(body.unique_new))
        return _job_dict(s.get_job(job_id), s)
    finally:
        s.close()


@app.post("/api/jobs/{job_id}/start")
def start_draft(job_id: int) -> dict[str, Any]:
    """Queue a draft."""
    s = Store()
    try:
        r = s.get_job(job_id)
        if not r:
            raise HTTPException(404, "no such job")
        if r["phase"] != "draft":
            raise HTTPException(409, "job is not a draft")
        if r["radius_km"] and not (r["location"] or r["center_lat"] is not None):
            raise HTTPException(422, "radius needs a location")
        s.update_job(job_id, phase="queued", status="running", stop_requested=0, message="queued")
        job = _job_dict(s.get_job(job_id), s)
    finally:
        s.close()
    worker.wake.set()
    return job


@app.get("/api/jobs")
def list_jobs() -> list[dict[str, Any]]:
    s = Store()
    try:
        return [_job_dict(r, s) for r in s.list_jobs()]
    finally:
        s.close()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int) -> dict[str, Any]:
    s = Store()
    try:
        r = s.get_job(job_id)
        if not r:
            raise HTTPException(404, "no such job")
        d = _job_dict(r, s)
        d["places_count"] = s.conn.execute("SELECT COUNT(*) FROM places WHERE job_id=?", (job_id,)).fetchone()[0]
        return d
    finally:
        s.close()


@app.get("/api/jobs/{job_id}/places")
def job_places(job_id: int) -> list[dict[str, Any]]:
    s = Store()
    try:
        rows = s.places(job_id)
        for r in rows:
            r.pop("raw", None)
        return rows
    finally:
        s.close()


@app.post("/api/jobs/{job_id}/stop")
def stop_job(job_id: int) -> dict[str, Any]:
    s = Store()
    try:
        r = s.get_job(job_id)
        if not r:
            raise HTTPException(404, "no such job")
        if r["phase"] in ("queued", "waiting"):
            s.update_job(job_id, phase="stopped", status="stopped", message="cancelled before start")
        else:
            s.update_job(job_id, stop_requested=1, message="stopping after current place…")
        return _job_dict(s.get_job(job_id), s)
    finally:
        s.close()


@app.post("/api/jobs/{job_id}/reenrich")
def reenrich_job(job_id: int) -> dict[str, Any]:
    """Re-queue a finished job to retry enrichment on failed / thin / pending rows."""
    s = Store()
    try:
        r = s.get_job(job_id)
        if not r:
            raise HTTPException(404, "no such job")
        if r["phase"] in ("scraping", "enriching", "queued", "waiting"):
            raise HTTPException(409, "job is still running")
        n = sum(1 for p in s.places(job_id) if p["enrich_status"] in ("failed", "thin", "pending"))
        if n == 0:
            raise HTTPException(400, "nothing to re-enrich")
        s.update_job(job_id, phase="queued", status="running", reenrich_only=1, stop_requested=0,
                     message=f"queued: retry {n} websites")
        job = _job_dict(s.get_job(job_id), s)
    finally:
        s.close()
    worker.wake.set()
    return job


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: int) -> dict[str, Any]:
    s = Store()
    try:
        r = s.get_job(job_id)
        if not r:
            raise HTTPException(404, "no such job")
        if r["phase"] in ("scraping", "enriching", "queued", "waiting"):
            raise HTTPException(409, "stop the job first")
        s.conn.execute("DELETE FROM places WHERE job_id=?", (job_id,))
        s.conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        s.conn.commit()
        return {"deleted": job_id}
    finally:
        s.close()


@app.get("/api/jobs/{job_id}/export")
def export_job(job_id: int, fmt: str = "xlsx", unique: bool = False) -> FileResponse:
    """`unique=1` collapses branches of the same website (chains) into one lead."""
    s = Store()
    try:
        if not s.get_job(job_id):
            raise HTTPException(404, "no such job")
        if fmt == "xlsx":
            path = s.export_xlsx(job_id, unique=unique)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif fmt in ("csv", "json"):
            path = s.export(job_id, fmt, unique=unique)
            media = "text/csv" if fmt == "csv" else "application/json"
        else:
            raise HTTPException(400, "fmt must be xlsx|csv|json")
    finally:
        s.close()
    return FileResponse(path, media_type=media, filename=path.name)


# ── AI keyword suggestions ────────────────────────────────────────────────────
import os

_SUGGEST_PROMPT = (
    "You help build Google Maps lead-generation searches. For the business type {q!r}, list 10 other "
    "Google Maps search keywords that find the same or closely related businesses (synonyms, specialisations, "
    "adjacent services people would also target). Reply as a JSON array of short strings only, no prose."
)


@app.get("/api/suggest")
def suggest_keywords(q: str) -> dict[str, Any]:
    """Related search keywords for a business type. Uses Groq/OpenAI when a key is in .env,
    otherwise falls back to Google's public autosuggest."""
    import json as _json

    import httpx

    q = (q or "").strip()
    if len(q) < 2:
        return {"source": "none", "keywords": []}
    gemini = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_AI_STUDIO_API_KEY")
    groq, openai = os.getenv("GROQ_API_KEY"), os.getenv("OPENAI_API_KEY")
    prompt = _SUGGEST_PROMPT.format(q=q)
    try:
        if gemini:
            r = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent?key={gemini}",
                timeout=20,
                json={"contents": [{"parts": [{"text": prompt}]}],
                      # thinkingBudget 0: Gemini 2.5's hidden thinking tokens otherwise eat the
                      # output cap and the text comes back empty
                      "generationConfig": {"temperature": 0.4, "maxOutputTokens": 1000,
                                           "responseMimeType": "application/json",
                                           "thinkingConfig": {"thinkingBudget": 0}}})
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            m = text[text.find("["): text.rfind("]") + 1]
            kws = [str(x).strip() for x in _json.loads(m) if str(x).strip()][:12]
            if kws:
                return {"source": "gemini", "keywords": kws}
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        log.warning("Gemini suggest failed, falling back: %s", e)
    try:
        if groq or openai:
            url = ("https://api.groq.com/openai/v1/chat/completions" if groq
                   else "https://api.openai.com/v1/chat/completions")
            model = "llama-3.1-8b-instant" if groq else "gpt-4o-mini"
            r = httpx.post(url, timeout=20,
                           headers={"Authorization": f"Bearer {groq or openai}"},
                           json={"model": model, "temperature": 0.4, "max_tokens": 300,
                                 "messages": [{"role": "user", "content": prompt}]})
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"]
            m = text[text.find("["): text.rfind("]") + 1]
            kws = [str(x).strip() for x in _json.loads(m) if str(x).strip()][:12]
            if kws:
                return {"source": "groq" if groq else "openai", "keywords": kws}
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        log.warning("LLM suggest failed, falling back: %s", e)
    # Fallback: Google autosuggest around the term (free, no key)
    kws: list[str] = []
    try:
        for seed in (q, f"{q} near", f"best {q}"):
            r = httpx.get("https://suggestqueries.google.com/complete/search",
                          params={"client": "firefox", "q": seed}, timeout=10,
                          headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                for s_ in r.json()[1]:
                    s_ = s_.strip()
                    if s_ and s_.lower() != q.lower() and s_ not in kws:
                        kws.append(s_)
    except (httpx.HTTPError, ValueError, IndexError):
        pass
    return {"source": "autosuggest", "keywords": kws[:12]}


# ── geocoding for the map picker (OpenStreetMap Nominatim; proxied so we send a proper UA) ──
_NOMINATIM = "https://nominatim.openstreetmap.org"
_GEO_HEADERS = {"User-Agent": f"web-scraper/{__version__} (local lead scraper; contact: local user)",
                "Accept-Language": "en"}


@app.get("/api/geocode")
def geocode(q: str) -> list[dict[str, Any]]:
    import httpx

    q = (q or "").strip()
    if len(q) < 2:
        return []
    try:
        r = httpx.get(f"{_NOMINATIM}/search", params={"q": q, "format": "jsonv2", "limit": 6, "addressdetails": 1},
                      headers=_GEO_HEADERS, timeout=12)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"geocoder unavailable: {e}") from e
    out = []
    for it in r.json():
        addr = it.get("address") or {}
        short = ", ".join(x for x in (
            addr.get("suburb") or addr.get("neighbourhood") or addr.get("city_district") or addr.get("town") or addr.get("village"),
            addr.get("city") or addr.get("county") or addr.get("state_district"),
            addr.get("state"), addr.get("country")) if x)
        out.append({"name": it.get("display_name"), "short": short or it.get("display_name"),
                    "lat": float(it["lat"]), "lng": float(it["lon"]),
                    "bbox": [float(x) for x in it.get("boundingbox", [])] or None})
    return out


@app.get("/api/revgeocode")
def revgeocode(lat: float, lng: float) -> dict[str, Any]:
    import httpx

    try:
        r = httpx.get(f"{_NOMINATIM}/reverse", params={"lat": lat, "lon": lng, "format": "jsonv2", "zoom": 14},
                      headers=_GEO_HEADERS, timeout=12)
        r.raise_for_status()
        it = r.json()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"geocoder unavailable: {e}") from e
    addr = it.get("address") or {}
    short = ", ".join(x for x in (
        addr.get("suburb") or addr.get("neighbourhood") or addr.get("city_district") or addr.get("town") or addr.get("village"),
        addr.get("city") or addr.get("county") or addr.get("state_district"),
        addr.get("state"), addr.get("country")) if x)
    return {"name": it.get("display_name"), "short": short or it.get("display_name") or f"{lat:.4f}, {lng:.4f}"}


@app.get("/api/leads")
def all_leads(unique: bool = True, limit: int = 2000, source: str = "local") -> dict[str, Any]:
    """Every scraped lead. source=local (SQLite, unique per place) or supabase (cloud table)."""
    if source == "supabase":
        from webscraper import supa
        rows = supa.fetch_leads(limit=max(1, min(limit, 10000)))
        return {"total": len(rows), "rows": rows, "source": "supabase"}
    s = Store()
    try:
        rows = s.leads_all(unique)
        total = len(rows)
        rows = rows[:max(1, min(limit, 10000))]
        for r in rows:
            r.pop("raw", None)
        return {"total": total, "rows": rows, "source": "local"}
    finally:
        s.close()


@app.get("/api/supabase/status")
def supabase_status() -> dict[str, Any]:
    from webscraper import supa
    return supa.status()


@app.post("/api/supabase/setup")
def supabase_setup() -> dict[str, Any]:
    """Auto-create the Supabase table over direct Postgres (needs SUPABASE_DB_PASS)."""
    from webscraper import supa
    if not supa.enabled():
        raise HTTPException(400, "Supabase not configured in .env")
    if supa.status().get("table_exists"):
        return {"created": False, "already": True}
    if not supa.create_table_via_pg():
        raise HTTPException(502, "couldn't auto-create — paste the setup SQL in the Supabase SQL editor")
    return {"created": True}


@app.post("/api/supabase/sync")
def supabase_sync() -> dict[str, Any]:
    """Push every local lead to Supabase (upsert). Auto-creates the table if missing."""
    from webscraper import supa
    if not supa.enabled():
        raise HTTPException(400, "Supabase not configured in .env")
    st = supa.status()
    if not st.get("table_exists"):
        supa.create_table_via_pg()
        if not supa.status().get("table_exists"):
            raise HTTPException(409, "table missing — paste the setup SQL in the Supabase SQL editor")
    s = Store()
    try:
        n = supa.push_rows(s.leads_all(unique=True))
    finally:
        s.close()
    return {"pushed": n}


@app.get("/api/leads/export")
def export_leads(fmt: str = "xlsx", unique: bool = True) -> FileResponse:
    if fmt not in ("xlsx", "csv", "json"):
        raise HTTPException(400, "fmt must be xlsx|csv|json")
    s = Store()
    try:
        path = s.export_leads(fmt, unique)
    finally:
        s.close()
    media = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             "csv": "text/csv", "json": "application/json"}[fmt]
    return FileResponse(path, media_type=media, filename=path.name)


@app.get("/api/stats")
def stats() -> dict[str, Any]:
    s = Store()
    try:
        return s.stats()
    finally:
        s.close()


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    import webbrowser

    import uvicorn

    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://{host}:{port}/")).start()
    uvicorn.run(app, host=host, port=port, log_level="info")
