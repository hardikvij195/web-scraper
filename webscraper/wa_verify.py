"""Verify whether a phone number is on WhatsApp, using logged-in WhatsApp Web sessions.

Careful by design — this drives a *real* WhatsApp account, so:
  * It NEVER sends a message. It opens web.whatsapp.com/send?phone=<num>, reads whether
    WhatsApp accepts the number (chat opens) or rejects it (invalid popup), then leaves.
  * Each account is one persistent browser profile under data/wa-profiles/<name>/ — the
    session (IndexedDB/localStorage, not just cookies) is saved to disk, so you scan the
    QR once per account and it stays linked as a "linked device".
  * A per-account daily cap (settings.wa_daily_cap) and a randomised delay
    (settings.wa_delay_min..max) between checks keep the traffic human-paced. Multiple
    accounts raise the ceiling: total/day = cap x number of enabled accounts.
  * Login is always headed (you must see the QR). Verification defaults to headless.
  * A Chrome that dies mid-run (OOM, crashed renderer, Windows update, a human closing a
    headed window) is relaunched on the SAME profile dir and the one number in flight is
    retried - see `_check`. Before 2026-08-23 this step ran last in a sequence, so a dead
    browser only cost the tail; it is now a long-lived concurrent lane, where the same
    crash killed the whole lane.
  * Numbers are BARE digits inside the send URL and carry a leading '+' everywhere they
    are persisted or reported (user directive 2026-08-23).

Ban risk is never zero - use a spare number, not your main business WhatsApp.
"""
from __future__ import annotations

import os
import queue
import sys
import re

import logging
import random
import sqlite3
import threading
import time
from collections import deque
from datetime import date
from typing import Any, Callable

from playwright.sync_api import Error as PWError, Page, TimeoutError as PWTimeout, sync_playwright

from webscraper import browser_recovery as _br
from webscraper.chrome_args import js_heap_mb as lean_heap_mb, lean_args, merge_args
from webscraper.browser_recovery import (MAX_RELAUNCH, RESTORE_BUBBLE_ARGS, Relauncher,
                                         is_closed, mark_profile_clean)
from webscraper.config import settings
from webscraper.extractors import normalise_phone
from webscraper.store import Store, plus
from webscraper import wa_budget as _wb

#: W215 (CRM T1557): the account the current thread's last check ran on — the re-verify progress
#: callback reads it to send `wa_checked_by` to the CRM.
LAST_CHECK_ACCOUNT: dict[int, str | None] = {}

log = logging.getLogger("webscraper.wa_verify")

WA_SEND = "https://web.whatsapp.com/send?phone={num}&text&type=phone_number&app_absent=0"
_LOGIN_TIMEOUT_MS = 120_000     # QR scan grace
_CHECK_TIMEOUT_MS = 25_000      # per-number decision grace
# WhatsApp's "this number isn't registered" popup — exact wording varies, so match any.
_NOT_ON_WA = ("isn't on whatsapp", "not on whatsapp", "is invalid", "shared via url",
              "phone number shared", "no está en whatsapp")


class WaNotLoggedIn(RuntimeError):
    """The account's profile has no live WhatsApp Web session (needs `wa-login`)."""


class WaUnavailable(RuntimeError):
    """W93: WhatsApp Web rendered NEITHER the chat list nor the QR with any browser on this
    machine. That is the client, not the link — the account is skipped for this run and
    stays linked; it is never marked logged out or disabled for it."""


def profile_dir(name: str):
    d = settings.wa_profiles_dir / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _e164_digits(phone: str | None, wa_number: str | None, country: str | None) -> str | None:
    """Best full international number for a place - BARE digits, deliberately no '+'.

    web.whatsapp.com/send?phone= wants them bare, so this stays the URL-shaped form.
    Anything that leaves this module for the DB or a progress callback goes through
    `store.plus()` first (user directive 2026-08-23: every WA number shows a '+').
    """
    if wa_number:
        d = "".join(ch for ch in wa_number if ch.isdigit())
        if 8 <= len(d) <= 15:
            return d
    e164, digits = normalise_phone(phone, (country or settings.default_country or "IN").upper())
    if e164:
        return e164.lstrip("+")
    return digits if digits and 8 <= len(digits) <= 15 else None


# -- logged-in-state + per-number decision on WhatsApp Web ----------------------
_CHAT_SEL = 'div[aria-label="Chat list"], [data-testid="chat-list"], header [data-testid="menu-bar-menu"], #pane-side'
_QR_SEL = 'canvas[aria-label*="Scan"], [data-testid="qrcode"], div[data-ref]'
# WhatsApp Web's own boot / sync splash. "Your messages are downloading" only ever shows for a
# LINKED session that is (re)syncing from the phone — after a browser or window-mode switch it
# can take minutes. It is the client working, never a dead profile (W94).
_SPLASH_WORDS = ("messages are downloading", "loading your chats", "end-to-end encrypted",
                 "don't close this window", "loading")
WA_SYNC_MAX_SEC = 360.0
#: W115 (CRM T646): bound on the whole-batch pause `verify_places` takes when it finds an
#: account mid-sync BEFORE checking the next number (rather than checking into the sync and
#: getting a false 'unknown' the old reactive-only retry produced 13/42 of on one account).
WA_BATCH_PAUSE_MAX_SEC = 300.0
#: Sentinel `_check` returns for a number caught mid-sync even after its own wait — the
#: caller re-queues it (bounded by WA_REQUEUE_MAX) instead of recording a false 'unknown'.
_STILL_SYNCING = "__still_syncing__"
WA_REQUEUE_MAX = 2

#: W137 (CRM T1016, MAC 2026-10-04): consecutive sync-related non-answers on ONE account before it
#: is benched for the rest of the slice. WhatsApp Web that lands on "messages are downloading" on
#: every send-URL load never answers; each attempt cost 90-300 s and recorded 'unknown' against a
#: real number (34 unknowns, 0 verdicts in an hour, and the websites lane waited behind it).
#: Benched = skipped this slice, still linked, its Chrome closed so the next slice boots clean.
WA_SYNC_STRIKES = 3

#: W204 (CRM T1470, MAC 2026-10-30): a PINNED session (parallel re-verify) that hits WA_SYNC_STRIKES no
#: longer closes its browser and leaves the job — every `_check` is a fresh send-URL load, and WhatsApp Web
#: only finishes a sync while the page stays open, so closing it (and the next job reopening it) restarted
#: the sync forever (216 checks/h with 4 accounts, "keeps re-syncing" on all of them). The session now keeps
#: its page open and waits the sync out in place (no navigation), re-queuing the number, for up to this many
#: seconds in total per account; only then is it benched as W171 stuck syncing. 0 = old W137 behaviour.
#: `WA_SYNC_KEEPALIVE_SEC__<DEVICE>` > `WA_SYNC_KEEPALIVE_SEC` > 600.
WA_SYNC_KEEPALIVE_SEC = 600.0


def wa_sync_keepalive_sec() -> float:
    """W204: total in-place sync wait a pinned session may spend before it is benched."""
    try:
        from webscraper.lanes import _device_env
        raw = _device_env("WA_SYNC_KEEPALIVE_SEC")
    except Exception:                                             # noqa: BLE001
        raw = None
    raw = raw or os.getenv("WA_SYNC_KEEPALIVE_SEC")
    try:
        return max(0.0, float(raw)) if raw not in (None, "") else WA_SYNC_KEEPALIVE_SEC
    except (TypeError, ValueError):
        return WA_SYNC_KEEPALIVE_SEC


def sync_keepalive_action(pinned: bool, waited_sec: float, cap_sec: float) -> str:
    """W204: what a session does once it hit WA_SYNC_STRIKES sync non-answers in a row.

    'wait'  = keep the browser open, put the number back, wait the sync out in place (pinned only);
    'bench' = the W137 bench (close the browser, skip the account this slice) — unpinned lane runs,
              keep-alive switched off (cap 0), or the account already used its whole keep-alive budget.
    """
    if not pinned or cap_sec <= 0:
        return "bench"
    return "wait" if waited_sec < cap_sec else "bench"


#: W205 (CRM T1472, MAC 2026-10-30): every check used to be `page.goto(WA_SEND)` = a FULL reload of WhatsApp
#: Web per number (app boot + IndexedDB re-open + "messages are downloading" re-sync each time; 61 checks /
#: 10 min on 8 sessions). In-app mode keeps ONE booted WhatsApp Web page per account and asks the running
#: app whether the number exists — the same contact-exists query the app fires itself when a send URL is
#: opened (`WAWebQueryExistsJob.queryWidExists`, what whatsapp-web.js `getNumberId` uses). No navigation,
#: no UI, never a message. Safety: the first WA_INAPP_CALIBRATE verdicts per account (and every
#: WA_INAPP_AUDIT_EVERY-th after) are cross-checked against the old send-URL path; one disagreement, or
#: WA_INAPP_MAX_ERRS errors in a row, switches the account back to the send-URL path for the process.
#: `WA_INAPP__<DEVICE>` > `WA_INAPP`; default ON for MAC only.
WA_INAPP_CALIBRATE = 3
WA_INAPP_AUDIT_EVERY = 50
WA_INAPP_MAX_ERRS = 3
_INAPP_LOCK = threading.Lock()
_INAPP_OFF: dict[str, str] = {}      # account -> why in-app was switched off (process lifetime)
_INAPP_AGREE: dict[str, int] = {}    # account -> calibration verdicts that matched the send-URL path
_INAPP_N: dict[str, int] = {}        # account -> in-app verdicts so far
_INAPP_ERRS: dict[str, int] = {}     # account -> in-app errors in a row

_INAPP_JS = r"""async ({num, next, ahead}) => {
  if (!window.__hvtMark) window.__hvtMark = 'm' + Date.now() + Math.random();
  const mark = window.__hvtMark;
  const req = window.require;
  if (typeof req !== 'function') return {err: 'no window.require', mark};
  let Q, W;
  try { Q = req('WAWebQueryExistsJob'); W = req('WAWebWidFactory'); }
  catch (e) { return {err: 'module: ' + e, mark}; }
  const fn = Q && Q.queryWidExists;
  if (typeof fn !== 'function' || !W || typeof W.createWid !== 'function') return {err: 'no queryWidExists', mark};
  const P = window.__hvtQ = window.__hvtQ || {};
  const start = (n) => {
    if (!P[n]) {
      const t = new Promise((_, rej) => setTimeout(() => rej(new Error('timeout 15s')), 15000));
      P[n] = {at: Date.now(), p: Promise.race([fn(W.createWid(n + '@c.us')), t]).then((r) => ({r}), (e) => ({e: String(e)}))};
    }
    return P[n].p;
  };
  const p = start(num);
  if (next) start(next);                                  // W205b: pipelining — next lookup already in flight
  const keep = new Set([num, next].concat(ahead || []));
  for (const n of (ahead || [])) start(n);                // W207: up to N lookups in flight per account
  for (const k of Object.keys(P)) if (!keep.has(k) && Date.now() - P[k].at > 60000) delete P[k];
  const out = await p;
  delete P[num];
  if (out.e) return {err: 'call: ' + out.e, mark};
  const r = out.r;
  if (r && r.wid) return {v: 'yes', mark};
  if (r === null || r === undefined) return {v: 'no', mark};
  return {err: 'shape ' + Object.keys(r).join(','), mark};
}"""


def wa_inapp_enabled() -> bool:
    """W205: in-app checks on? `WA_INAPP__<DEVICE>` > `WA_INAPP` > on for MAC only."""
    try:
        from webscraper.lanes import _device_env
        raw = _device_env("WA_INAPP")
    except Exception:                                             # noqa: BLE001
        raw = None
    raw = raw if raw not in (None, "") else os.getenv("WA_INAPP")
    if raw not in (None, ""):
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    try:
        from webscraper.agent import DEVICE_NAME
    except Exception:                                             # noqa: BLE001
        DEVICE_NAME = ""
    return "MAC" in (DEVICE_NAME or "").upper()


def _inapp_int(key: str, default: int) -> int:
    try:
        from webscraper.lanes import _device_env
        raw = _device_env(key)
    except Exception:                                             # noqa: BLE001
        raw = None
    raw = raw if raw not in (None, "") else os.getenv(key)
    try:
        return max(0, int(float(raw))) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default


def wa_inapp_audit_every() -> int:
    """W205b: every Nth in-app verdict is re-checked with a send-URL load (`WA_INAPP_AUDIT_EVERY[__DEVICE]`);
    each audit is a full reload + re-sync, so fewer = faster. 0 = no audits after calibration."""
    return _inapp_int("WA_INAPP_AUDIT_EVERY", WA_INAPP_AUDIT_EVERY)


def wa_inapp_prefetch() -> bool:
    """W205b: start the next number's lookup while the current one is read (`WA_INAPP_PREFETCH[__DEVICE]`)."""
    return _inapp_int("WA_INAPP_PREFETCH", 0) > 0


#: W207 (CRM T1477): in-app lookups in flight at once per account (`WA_INAPP_CONCURRENCY[__DEVICE]`).
WA_INAPP_CONCURRENCY_MAX = 4


def wa_inapp_concurrency() -> int:
    """W207: 1 (default) = one lookup at a time (+ the W205b prefetch); 2..4 = the current number plus the
    next N-1 queued numbers are looked up together in the page; the per-account delay runs once per N."""
    return max(1, min(WA_INAPP_CONCURRENCY_MAX, _inapp_int("WA_INAPP_CONCURRENCY", 1) or 1))


def inapp_active(name: str) -> bool:
    return wa_inapp_enabled() and name not in _INAPP_OFF


def inapp_switch_off(name: str, why: str) -> None:
    with _INAPP_LOCK:
        if name not in _INAPP_OFF:
            _INAPP_OFF[name] = why
            log.warning("[%s] in-app checks switched OFF (%s) — back to one send-URL load per number (W205)",
                        name, why)


def inapp_needs_audit(name: str) -> bool:
    """W205: True while the account is calibrating, and on every WA_INAPP_AUDIT_EVERY-th verdict."""
    agreed = _INAPP_AGREE.get(name, 0)
    if agreed < WA_INAPP_CALIBRATE:
        return True
    every = wa_inapp_audit_every()
    return every > 0 and _INAPP_N.get(name, 0) % every == 0


def inapp_note_audit(name: str, inapp: str, sendurl: str) -> bool:
    """W205: compare an in-app verdict with the send-URL one. False (and in-app OFF) on a disagreement."""
    if sendurl not in ("yes", "no"):
        return True                                               # nothing to compare against
    if inapp != sendurl:
        inapp_switch_off(name, f"verdict mismatch: in-app {inapp!r} vs send-URL {sendurl!r}")
        return False
    with _INAPP_LOCK:
        _INAPP_AGREE[name] = _INAPP_AGREE.get(name, 0) + 1
    return True


def inapp_lookup(page: Any, name: str, num: str, next_num: str | None = None,
                 ahead: list[str] | None = None) -> str | None:
    """W205: 'yes' | 'no' from the running app without navigating, or None (caller uses the send URL).

    Never navigates, never opens a chat, never sends. A page that is not on the booted chat list, an
    error, or a lost window marker (= the document reloaded under us) all return None."""
    if not inapp_active(name):
        return None
    mark0 = None
    try:
        if _boot_state(page) != "chat":
            return None
        mark0 = page.evaluate("() => window.__hvtMark || null")
        res = page.evaluate(_INAPP_JS, {"num": num, "next": next_num if wa_inapp_prefetch() else None,
                                        "ahead": [a for a in (ahead or []) if a and a != num]}) or {}
    except Exception as e:                                        # noqa: BLE001 — fakes / dead page / closed ctx
        res = {"err": f"evaluate: {str(e).splitlines()[0] if str(e) else type(e).__name__}"}
    if not isinstance(res, dict):
        res = {"err": f"result {res!r}"}
    v = res.get("v")
    if mark0 is not None and res.get("mark") != mark0:
        v = None
        res = {"err": "window marker changed — the page reloaded"}
    if v in ("yes", "no"):
        with _INAPP_LOCK:
            _INAPP_ERRS[name] = 0
            _INAPP_N[name] = _INAPP_N.get(name, 0) + 1
        return v
    with _INAPP_LOCK:
        n = _INAPP_ERRS[name] = _INAPP_ERRS.get(name, 0) + 1
    log.info("[%s] in-app lookup failed for %s (%s) — send-URL path for this number (W205)",
             name, num, res.get("err"))
    if n >= WA_INAPP_MAX_ERRS:
        inapp_switch_off(name, f"{n} in-app errors in a row, last: {res.get('err')}")
    return None


#: W205: "sync once, then check" — the in-chat-list banner WhatsApp shows while history still downloads.
_SYNC_BANNER_SEL = "text=/messages are downloading|syncing older messages/i"


def wait_sync_banner(page: Any, name: str, cap_sec: float) -> bool:
    """W205: after the chat list painted, wait (bounded) for the sync / downloading banner to go.
    True = no banner (ready). Best effort: any error counts as ready."""
    t0 = time.monotonic()
    logged = False
    while True:
        try:
            if not page.locator(_SYNC_BANNER_SEL).count():
                if logged:
                    log.info("[%s] WhatsApp Web sync finished after %ds — chat list ready (W205)",
                             name, int(time.monotonic() - t0))
                return True
        except Exception:                                         # noqa: BLE001
            return True
        el = time.monotonic() - t0
        if not logged:
            log.info("[%s] chat list is up but WhatsApp is still syncing — waiting up to %ds before checking (W205)",
                     name, int(cap_sec))
            logged = True
        if el >= cap_sec:
            log.warning("[%s] sync banner still shown after %ds — checking anyway (W205)", name, int(el))
            return False
        time.sleep(2.0)

#: W143 (CRM T1021, MAC 2026-10-05: 92 five-minute pauses, 0 verdicts in 5.5 h — every job's lane
#: restarted the W137 park count from zero and nobody was told). Per-ACCOUNT ladder of consecutive
#: re-sync episodes (a slice that benched the account and decided nothing), module-level so it
#: survives jobs: episodes 1-2 the lane parks as before; episode 3 = full browser recovery (kill the
#: profile's Chrome, clear its lock files, relaunch, ONE long sync wait — cheaper than 90 short
#: ones); episode 4 = PROBE the profile first (W171, MI 2026-10-07 false flag): only a link-device /
#: QR screen flags `needs_relink` (out of rotation until a QR login); a chat list, a blank page or a
#: still-syncing splash means the phone is still linked and the account is benched `sync_stuck`
#: instead (auto re-probed every 5 min, no owner to-do). Either way the lane runs on as if no
#: account were linked. Any yes/no verdict resets the ladder. The profile is never wiped: the
#: owner's history survives a relink.
WA_RESYNC_RECOVERY_EPISODE = 3
WA_RESYNC_RELINK_EPISODE = 4
WA_RESYNC_LONG_WAIT_SEC = 900.0
#: W143: a load whose sync took longer than this marks the account "heavy" — the W131 recycle is held
#: off for WA_RECYCLE_BACKOFF_CHECKS checks so a heavy-history account is not re-synced every N numbers.
WA_RECYCLE_SLOW_SYNC_SEC = 60.0
WA_RECYCLE_BACKOFF_CHECKS = 400
_RESYNC_EPISODES: dict[str, int] = {}      # account -> consecutive zero-verdict re-sync episodes
_RESYNC_FIRST_AT: dict[str, float] = {}    # account -> time.time() of the first episode of the run
_RECYCLE_HOLD: dict[str, int] = {}         # account -> checks left before a W131 recycle may fire
_LAST_SYNC_SEC: dict[str, float] = {}      # account -> seconds the last load spent on the sync splash
_SYNC_MAX_OVERRIDE: dict[str, float] = {}  # account -> one-off sync window for its next `wait_boot`


#: W195 (CRM T1387): a due W131 count recycle is deferred while the account's Chrome tree (its W183
#: Windows job object) has peaked below this share of its RAM cap — the recycle exists to give memory
#: back, and every one costs a fresh WhatsApp Web boot. Hard ceiling: WA_RECYCLE_MEM_MAX_FACTOR x N.
WA_RECYCLE_MEM_PCT = 60.0
WA_RECYCLE_MEM_MAX_FACTOR = 4


def wa_recycle_mem_pct() -> float:
    """W195: `WA_RECYCLE_MEM_PCT__<DEVICE>` > `WA_RECYCLE_MEM_PCT` > 60; 0 = always recycle on count."""
    try:
        from webscraper.lanes import _device_env
        raw = _device_env("WA_RECYCLE_MEM_PCT")
    except Exception:                                             # noqa: BLE001
        raw = None
    raw = raw if raw is not None and str(raw).strip() else os.environ.get("WA_RECYCLE_MEM_PCT")
    try:
        return max(0.0, float(raw)) if raw is not None and str(raw).strip() else WA_RECYCLE_MEM_PCT
    except ValueError:
        return WA_RECYCLE_MEM_PCT


def recycle_deferred(count: int, every: int, mem_ratio: float | None, mem_pct: float) -> bool:
    """W195, pure: skip a count-due recycle while the Chrome is measurably small. `mem_ratio` =
    peak / cap of the account's job object, or off Windows its tree RSS / WA_RECYCLE_MEM_MB (W196,
    `account_mem_ratio`); None = unknown -> never deferred."""
    if every <= 0 or mem_pct <= 0 or mem_ratio is None:
        return False
    if count >= every * WA_RECYCLE_MEM_MAX_FACTOR:
        return False
    return mem_ratio < mem_pct / 100.0


class WaFeed:
    """W195 (CRM T1387): ONE shared, thread-safe queue of rows for every parallel WhatsApp session of
    a job. Fixed per-account slices left accounts idle once their share was done (PC #23253: poco +
    realme finished at 19:40, oneplus did the last ~900 alone for 2.5 h) — now each session pulls the
    next row the moment it is free, and a session that joins later (newly linked / slots raised) takes
    from the same queue. `verify_places` puts back what a session could not check (`put_back`)."""

    def __init__(self, rows=()) -> None:
        self._q: deque = deque(rows)
        self._lock = threading.Lock()

    def take(self) -> dict[str, Any] | None:
        with self._lock:
            return self._q.popleft() if self._q else None

    def put_back(self, rows) -> None:
        rows = list(rows)
        with self._lock:
            self._q.extendleft(reversed(rows))

    def __len__(self) -> int:
        with self._lock:
            return len(self._q)

    def __iter__(self):
        while (r := self.take()) is not None:
            yield r


#: W196 (CRM T1388): macOS has no W183 job object, so the W195 deferral never fired there (MAC kept a
#: cloud recycle of 80). Off Windows the account's Chrome tree RSS (`ps`, no psutil in this project) is
#: measured against this cap instead: `WA_RECYCLE_MEM_MB__<DEVICE>` > `WA_RECYCLE_MEM_MB` > 1500; 0 = off.
WA_RECYCLE_MEM_MB = 1500


def wa_recycle_mem_mb() -> int:
    """W196: the RSS cap the off-Windows recycle deferral measures against (0 = no fallback)."""
    try:
        from webscraper.lanes import _device_env
        raw = _device_env("WA_RECYCLE_MEM_MB")
    except Exception:                                             # noqa: BLE001
        raw = None
    raw = raw if raw is not None and str(raw).strip() else os.environ.get("WA_RECYCLE_MEM_MB")
    try:
        return max(0, int(float(raw))) if raw is not None and str(raw).strip() else WA_RECYCLE_MEM_MB
    except ValueError:
        return WA_RECYCLE_MEM_MB


def account_mem_ratio(name: str, *, platform: str | None = None,
                      rss_mb: Callable[[Any], float | None] | None = None) -> float | None:
    """W195/W196: how full `name`'s WhatsApp Chrome is (0..1). Windows: peak / W183 job-object cap.
    Elsewhere: current tree RSS / `wa_recycle_mem_mb()`. None = unknown -> the recycle is never deferred."""
    plat = platform or sys.platform
    pdir = profile_dir(name)
    if plat == "win32":
        return _br.profile_mem_ratio(pdir)
    cap = wa_recycle_mem_mb()
    if cap <= 0:
        return None
    try:
        mb = (rss_mb or _br.profile_tree_rss_mb)(pdir)
    except Exception:                                             # noqa: BLE001
        mb = None
    return None if mb is None else mb / cap


class WaSession:
    """W196 (CRM T1388): WhatsApp browsers kept open across `verify_places` calls — the live lane checks
    25 numbers a batch and used to close every account's Chrome after each one, so every batch paid a
    WhatsApp Web boot (+ its sync splash). Playwright's sync API is bound to the thread that started it,
    so a session belongs to ONE thread (`owner`) and is closed by that thread (`close`)."""

    def __init__(self) -> None:
        self.pw: Any = None
        self.open_ctx: dict[str, Any] = {}
        self.relaunchers: dict[str, Relauncher] = {}
        self.owner: int | None = None

    def close(self) -> None:
        for pair in list(self.open_ctx.values()):
            try:
                (pair[0] if isinstance(pair, tuple) else pair).close()
            except Exception:                                     # noqa: BLE001
                pass
        self.open_ctx.clear()
        self.relaunchers.clear()
        if self.pw is not None:
            try:
                self.pw.stop()
            except Exception:                                     # noqa: BLE001
                log.warning("WhatsApp session: Playwright did not stop cleanly", exc_info=True)
        self.pw = None
        self.owner = None


class WaWorker:
    """W196: one long-lived thread per account for the parallel live lane. It owns that account's
    `WaSession` and its own sqlite `Store` (both thread-bound) for the life of the lane; the lane hands
    it one batch at a time (`run`) and `stop()` closes the browser on the worker's own thread."""

    def __init__(self, name: str, new_store: Callable[[], Any]) -> None:
        self.name = name
        self.session = WaSession()
        self._new_store = new_store
        self.store_path: str | None = None
        self._q: "queue.Queue[Any]" = queue.Queue()
        self.thread = threading.Thread(target=self._loop, name=f"wa-{name}", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        st = None
        try:
            st = self._new_store()
            self.store_path = str(getattr(st, "path", "") or "") or None   # W200: pool key check
            while True:
                item = self._q.get()
                if item is None:
                    break
                fn, box, done = item
                try:
                    box["result"] = fn(st, self.session)
                except BaseException as e:                        # noqa: BLE001
                    box["error"] = e
                finally:
                    done.set()
        except BaseException as e:                                # noqa: BLE001 — store open failed
            log.warning("[%s] WhatsApp worker died: %s", self.name, e)
        finally:
            self.session.close()
            if st is not None:
                try:
                    st.close()
                except Exception:                                 # noqa: BLE001
                    pass

    def run(self, fn: Callable[[Any, "WaSession"], Any]) -> tuple[dict, threading.Event]:
        """Queue `fn(store, session)` on the worker; wait on the returned event, read the box."""
        box: dict[str, Any] = {}
        done = threading.Event()
        if not self.thread.is_alive():
            box["error"] = RuntimeError(f"WhatsApp worker {self.name} is not running")
            done.set()
            return box, done
        self._q.put((fn, box, done))
        return box, done

    def stop(self, timeout: float = 60.0) -> None:
        self._q.put(None)
        if self.thread is not threading.current_thread():
            self.thread.join(timeout)


#: W200 (CRM T1440): idle minutes after which a pooled WhatsApp browser is closed. CRM key
#: `wa_keep_open_idle_min__<device>` (env `WA_KEEP_OPEN_IDLE_MIN__<DEVICE>`) > `WA_KEEP_OPEN_IDLE_MIN` > 10.
#: 0 = close at the job boundary exactly as before W200.
WA_KEEP_OPEN_IDLE_MIN = 10.0
WA_POOL_REAP_SEC = 30.0


def wa_keep_open_idle_min() -> float:
    try:
        from webscraper.lanes import _device_env
        raw = _device_env("WA_KEEP_OPEN_IDLE_MIN")
    except Exception:                                             # noqa: BLE001
        raw = None
    raw = raw if raw is not None and str(raw).strip() else os.environ.get("WA_KEEP_OPEN_IDLE_MIN")
    try:
        return max(0.0, float(raw)) if raw is not None and str(raw).strip() else WA_KEEP_OPEN_IDLE_MIN
    except ValueError:
        return WA_KEEP_OPEN_IDLE_MIN


class WaPool:
    """W200 (CRM T1440): ONE `WaWorker` per account for the whole agent process, shared by every
    WhatsApp job (live lane + CRM re-verify). W196 kept browsers open across batches but closed them
    at the job boundary, so every small handed-off WhatsApp-only job (10–400 numbers, PC 26 Oct:
    11 checks in 15 min) re-launched every account's Chrome and sat on WhatsApp Web's sync splash
    (up to 360 s). Now a job end only RELEASES its workers; the next job on the same account reuses
    the already-synced page. A worker is closed (on its own thread) when it has been idle for
    `wa_keep_open_idle_min()`, when RAM is high for WhatsApp (W162 gate), when its account is paused
    for a CRM command / probed / logged in (`drop`), or when its thread died. Two callers on one
    account are serialised by the worker's own queue, so a Chrome profile is never opened twice.
    Everything verify_places did per call (logged-out / QR detection, W131/W195 recycle, crash
    relaunch) is unchanged — it still runs on every batch with the kept session."""

    def __init__(self, *, now: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._workers: dict[str, WaWorker] = {}
        self._busy: dict[str, int] = {}
        self._last: dict[str, float] = {}
        self._now = now
        self._reaper: threading.Thread | None = None

    def acquire(self, name: str, new_store: Callable[[], Any], path: Any = None) -> WaWorker:
        """`name`'s pooled worker (a new one if none is alive). `path` = the caller's sqlite file: a
        worker opened on another database (tests, a second checkout) is replaced, never shared."""
        stale = None
        with self._lock:
            w = self._workers.get(name)
            if (w is not None and path is not None and w.store_path is not None
                    and str(path) != w.store_path and self._busy.get(name, 0) <= 0):
                stale, w = self._workers.pop(name), None
            if w is None or not w.thread.is_alive():
                w = WaWorker(name, new_store)
                self._workers[name] = w
            else:
                log.info("[%s] reusing the open WhatsApp browser from the previous job (W200)", name)
            self._busy[name] = self._busy.get(name, 0) + 1
            self._start_reaper()
        if stale is not None:
            stale.stop(timeout=0.0)
        return w

    def release(self, name: str) -> None:
        with self._lock:
            self._busy[name] = max(0, self._busy.get(name, 0) - 1)
            self._last[name] = self._now()
        if wa_keep_open_idle_min() <= 0:
            self.reap()

    def run(self, name: str, fn: Callable[[Any, "WaSession"], Any], new_store: Callable[[], Any],
            path: Any = None) -> dict:
        """Run `fn(store, session)` on `name`'s pooled worker and wait; returns the result box."""
        w = self.acquire(name, new_store, path)
        try:
            box, done = w.run(fn)
            done.wait()
            return box
        finally:
            self.release(name)

    def held(self) -> set[str]:
        with self._lock:
            return {n for n, w in self._workers.items() if w.thread.is_alive()}

    def drop(self, name: str, why: str = "", *, wait: bool = True, if_idle: bool = False) -> bool:
        """Close `name`'s pooled browser (after its current batch, on its own thread). `if_idle` =
        leave a worker that is running a batch right now alone."""
        with self._lock:
            if if_idle and self._busy.get(name, 0) > 0:
                return False
            w = self._workers.pop(name, None)
            self._busy.pop(name, None)
            self._last.pop(name, None)
        if w is None or not w.thread.is_alive():
            return False
        log.info("[%s] closing the pooled WhatsApp browser%s (W200)", name, f" — {why}" if why else "")
        try:
            w.stop(timeout=60.0 if wait else 0.0)
        except Exception:                                         # noqa: BLE001
            pass
        return True

    def close_idle(self, why: str = "") -> None:
        for n in list(self.held()):
            self.drop(n, why, if_idle=True)

    def close_all(self, why: str = "", *, wait: bool = True) -> None:
        for n in list(self.held()):
            self.drop(n, why, wait=wait)

    def reap(self, *, mem_high: bool | None = None) -> list[str]:
        """Close idle workers past the idle limit (all idle ones while RAM is high). Never raises."""
        try:
            idle_sec = wa_keep_open_idle_min() * 60.0
            if mem_high is None:
                try:
                    from webscraper.lanes import memory_high_for_whatsapp
                    mem_high = bool(memory_high_for_whatsapp())
                except Exception:                                 # noqa: BLE001
                    mem_high = False
            now = self._now()
            with self._lock:
                dead = [n for n, w in self._workers.items() if not w.thread.is_alive()]
                for n in dead:
                    self._workers.pop(n, None)
                idle = [n for n in self._workers if self._busy.get(n, 0) <= 0
                        and (mem_high or now - self._last.get(n, now) >= idle_sec)]
            for n in idle:
                self.drop(n, "RAM high" if mem_high else f"idle {int(idle_sec // 60)} min", wait=False)
            return idle
        except Exception:                                         # noqa: BLE001
            log.debug("WhatsApp pool reap failed", exc_info=True)
            return []

    def _start_reaper(self) -> None:
        if self._reaper is not None and self._reaper.is_alive():
            return

        tick = threading.Event()          # never time.sleep: tests patch it to a no-op (busy loop)

        def loop() -> None:
            while True:
                tick.wait(WA_POOL_REAP_SEC)
                self.reap()

        self._reaper = threading.Thread(target=loop, name="wa-pool-reaper", daemon=True)
        self._reaper.start()


#: W200: the process-wide pool.
POOL = WaPool()


def is_crashed(e: BaseException) -> bool:
    """W197 (CRM T1388): Playwright's 'Page crashed' / 'Target crashed' — the renderer died (on a big
    WhatsApp business account usually the V8 heap: "Aw, Snap" / blank page). `is_closed` does not match
    it, so it used to be retried in place on the dead tab and recorded 'unknown'."""
    return "crashed" in str(e).lower()


def wa_resync_long_wait_sec() -> float:
    """W143: the single long sync window the episode-3 recovery waits (env WA_RESYNC_LONG_WAIT_SEC)."""
    import os
    try:
        return max(60.0, float(os.environ.get("WA_RESYNC_LONG_WAIT_SEC") or WA_RESYNC_LONG_WAIT_SEC))
    except ValueError:
        return WA_RESYNC_LONG_WAIT_SEC


def wa_recycle_backoff_checks() -> int:
    """W143: checks a heavy account skips the W131 recycle for (env WA_RECYCLE_BACKOFF_CHECKS; 0 = off)."""
    import os
    try:
        return max(0, int(os.environ.get("WA_RECYCLE_BACKOFF_CHECKS") or WA_RECYCLE_BACKOFF_CHECKS))
    except ValueError:
        return WA_RECYCLE_BACKOFF_CHECKS


def resync_step(episode: int) -> str:
    """W143 ladder: 'pause' (episodes 1-2) | 'recover' (3) | 'relink' (4 and up)."""
    if episode >= WA_RESYNC_RELINK_EPISODE:
        return "relink"
    return "recover" if episode == WA_RESYNC_RECOVERY_EPISODE else "pause"


def resync_reset(name: str) -> None:
    """W143: a decided verdict ends the account's re-sync ladder."""
    _RESYNC_EPISODES.pop(name, None)
    _RESYNC_FIRST_AT.pop(name, None)


def _relink_probe(name: str) -> str:
    """W171: the proof step at ladder episode 4 — `account_status` on the (closed) profile.

    'logged_out' = the link-device screen was rendered = the phone really dropped this device, the
    only thing that may set `needs_relink`. 'logged_in' / 'unknown' (blank, still syncing, Chrome
    would not paint) = a load symptom on THIS machine, never proof of a logout. A probe that throws
    answers 'unknown'."""
    try:
        return account_status(name)
    except Exception as e:                                        # noqa: BLE001
        log.warning("[%s] relink proof probe failed: %s", name, str(e).splitlines()[0][:160])
        return "unknown"


def note_sync_duration(name: str, sec: float) -> None:
    """W143: remember how long `name`'s last load spent syncing; a slow one holds off the recycle."""
    _LAST_SYNC_SEC[name] = sec
    if sec > WA_RECYCLE_SLOW_SYNC_SEC:
        hold = wa_recycle_backoff_checks()
        if hold:
            _RECYCLE_HOLD[name] = hold
            log.info("[%s] sync took %ds — holding the W131 browser recycle for the next %d checks (W143)",
                     name, int(sec), hold)


def recycle_allowed(name: str) -> bool:
    """W143: one tick of the account's post-slow-sync hold per check; False while it is counting down."""
    hold = _RECYCLE_HOLD.get(name, 0)
    if hold <= 0:
        return True
    _RECYCLE_HOLD[name] = hold - 1
    return False


def wa_sync_max_sec() -> float:
    """How long a sync splash may run before we give up on it for THIS open (env WA_SYNC_MAX_SEC)."""
    import os
    try:
        return max(30.0, float(os.environ.get("WA_SYNC_MAX_SEC") or WA_SYNC_MAX_SEC))
    except ValueError:
        return WA_SYNC_MAX_SEC


_BOOT_TXT = threading.local()   # W195: the last splash text `_boot_state` read on this thread


def _boot_state(page: Page) -> str:
    """'chat' (linked, ready) | 'qr' (link-device screen) | 'syncing' (WhatsApp's splash) | 'blank'."""
    _BOOT_TXT.txt = ""
    try:
        if page.locator(_CHAT_SEL).count():
            return "chat"
        if page.locator(_QR_SEL).count():
            return "qr"
        txt = (page.locator("body").inner_text(timeout=2_000) or "").lower()
    except Exception:                                             # noqa: BLE001
        return "blank"
    _BOOT_TXT.txt = txt
    return "syncing" if any(w in txt for w in _SPLASH_WORDS) else "blank"


def _splash_label() -> str:
    """W195: the plain boot screen ("loading your chats", the end-to-end lock) after every page load is
    NOT the history download — only say "messages are downloading" when WhatsApp says so."""
    txt = getattr(_BOOT_TXT, "txt", "") or ""
    if "messages are downloading" in txt or "don't close this window" in txt:
        return "syncing (\"messages are downloading\")"
    return "loading"


def wait_boot(page: Page, name: str, *, blank_ms: int, sync_max_sec: float | None = None) -> str:
    """Wait for WhatsApp Web to show something decisive; returns the final `_boot_state`.

    A page that shows nothing gets `blank_ms`. A page on WhatsApp's own sync splash keeps the
    wait alive up to `sync_max_sec` (default WA_SYNC_MAX_SEC): the PC's `spare1` sat on
    "Don't close this window. Your messages are downloading." for minutes after a headless run,
    the Mac's `main` did the same after a browser switch, and both were read as "never rendered"
    — which wiped profiles (W70) and unlinked accounts (the W65 misread) that were fine (W94).
    """
    start = time.monotonic()
    # W143: the episode-3 recovery sets a one-off long window for this account's next boot.
    sync_max = sync_max_sec if sync_max_sec is not None else (_SYNC_MAX_OVERRIDE.get(name) or wa_sync_max_sec())
    seen_sync = False
    last_log = -30.0
    while True:
        st = _boot_state(page)
        el = time.monotonic() - start
        if st in ("chat", "qr"):
            if seen_sync:
                note_sync_duration(name, el)                      # W143: heavy account -> recycle hold
            return st
        if st == "syncing":
            seen_sync = True
            if el - last_log >= 30:
                log.info("[%s] WhatsApp Web is %s — %ds, waiting up to %ds",
                         name, _splash_label(), int(el), int(sync_max))
                last_log = el
        if seen_sync:
            if el >= sync_max:
                note_sync_duration(name, el)                      # W143
                return "syncing"
        elif el >= blank_ms / 1000:
            return "blank"
        time.sleep(1.0)


def _is_logged_in(page: Page, name: str = "?", sync_max_sec: float | None = None) -> bool:
    """Chat list present (logged in) vs anything else. Callers that must tell a QR from a
    sync splash use `wait_boot` / `_boot_state` directly (W94)."""
    st = wait_boot(page, name, blank_ms=40_000, sync_max_sec=sync_max_sec)
    if st == "blank":
        log.warning("[%s] WhatsApp Web showed nothing in 40s — neither the chat list, a QR nor its own loading screen", name)
    elif st == "syncing":
        log.warning("[%s] WhatsApp Web is still downloading messages after %ds — the session is linked; it finishes on a later open",
                    name, int(sync_max_sec if sync_max_sec is not None else wa_sync_max_sec()))
    return st == "chat"


def _decide(page: Page, timeout_ms: int | None = None) -> str:
    """On an already-loaded send URL, return 'yes' | 'no' | 'unknown'.

    Valid number      -> WhatsApp opens the conversation (#main chat pane appears).
    Not-on-WhatsApp    -> a popup, e.g. "The number +44 … isn't on WhatsApp." (~2 s).
    """
    deadline = time.monotonic() + (timeout_ms or _CHECK_TIMEOUT_MS) / 1000
    compose_sel = ('footer div[contenteditable="true"][data-tab], '
                   'div[contenteditable="true"][data-tab], div[title="Type a message"]')
    while time.monotonic() < deadline:
        dlg = page.locator('div[role="dialog"]')
        if dlg.count():
            try:
                txt = dlg.first.inner_text().lower()
            except Exception:  # noqa: BLE001
                txt = ""
            if any(p in txt for p in _NOT_ON_WA):
                return "no"
        # Chat pane / compose box present => the number opened a conversation => on WA.
        if page.locator('#main').count() or page.locator(compose_sel).count():
            return "yes"
        # Session dropped mid-run (rare) — surface as not-logged-in so the caller stops.
        if page.locator('canvas[aria-label*="Scan"], [data-testid="qrcode"]').count():
            raise WaNotLoggedIn("session ended mid-run")
        page.wait_for_timeout(400)
    return "unknown"


def _dismiss_popup(page: Page) -> None:
    """Close the invalid-number popup so the next number starts clean."""
    for sel in ('div[role="dialog"] button:has-text("OK")',
                '[data-testid="popup-controls-ok"]',
                'div[role="button"]:has-text("OK")'):
        loc = page.locator(sel)
        if loc.count():
            try:
                loc.first.click(timeout=2000)
            except PWTimeout:
                pass
            return


#: W63 — how long WhatsApp Web gets to render anything at all (splash → QR or chat list)
#: before the human's scan window starts counting. It is not the scan time; it is the
#: client's own boot, which is what a "very slow" session actually is.
_BOOT_TIMEOUT_MS = 90_000

# -- login (headed, one-time per account) ---------------------------------------
#: W68 — the accounts a `wa-login` is holding a window open for, right now.
#:
#: The WhatsApp LANE and the login command are two threads of one process reaching for
#: the same persistent Chrome profile. The lane gives up in milliseconds when there is no
#: session — which is exactly when someone is most likely to be linking one — and since
#: W67 it also reaped the profile's browser on its way out. That killed the very window
#: the user was scanning: "Page.wait_for_selector: Target page, context or browser has
#: been closed" on the Mac, 2026-09-08.
#:
#: While a name is in here, nothing else opens, probes or reaps that profile.
_LOGIN_ACTIVE: set[str] = set()
#: W163 (CRM T1047): what the last `login(name)` saw, for the CRM command result — "QR shown, not
#: scanned" is a very different thing from "WhatsApp Web never rendered" (the machine, not the link).
LAST_LOGIN_RESULT: dict[str, str] = {}


def login_in_progress(name: str | None = None) -> bool:
    """True while a wa-login window is open — for `name`, or for any account."""
    return bool(_LOGIN_ACTIVE) if name is None else name in _LOGIN_ACTIVE


# -- W142 (CRM T1020): CRM WhatsApp commands while a job runs -----------------------------
#: Accounts a CRM command (wa_login / wa_unlink / wa_delete / wa_reset) has taken out of the
#: lanes' rotation for the moment. In memory on purpose: the lanes run in this same process,
#: and `disabled` in the store means "logged out", which a paused account is not.
_PAUSED: set[str] = set()
WA_PAUSE_WAIT_SEC = 90.0          #: a command waits this long for the lane to let the profile go
WA_PAUSED_LANE_WAIT_SEC = 240.0   #: a lane with no other account waits this long for the pause to lift


def account_paused(name: str) -> bool:
    return name in _PAUSED


def with_lane_paused(name: str, fn: Callable[[], Any], *, wait_sec: float = WA_PAUSE_WAIT_SEC,
                     in_use: Callable[[str], bool] | None = None,
                     evict: Callable[[str], Any] | None = None,
                     sleep: Callable[[float], None] = time.sleep,
                     now: Callable[[], float] = time.monotonic) -> Any:
    """Run `fn` on `name`'s profile while a job's WhatsApp lane may be using it. The Mac
    (2026-10-05 15:09) refused `wa_delete main` with "a job is running — stop it, then delete"
    and the owner had no terminal to stop anything from. Now: take the account out of the
    rotation (`_PAUSED` — `verify_places` closes its Chrome at the next number and picks
    another account, or waits if there is none), wait ≤`wait_sec` for that Chrome to be gone,
    evict it if it is not, run the command, then put the account back. A login that succeeded
    is linked again; delete / reset removed the row; unlink marks the row disabled."""
    raw = settings.wa_profiles_dir / name          # raw path: profile_dir() would create it
    in_use = in_use or (lambda n: _br.profile_in_use(raw))
    evict = evict or (lambda n: _br.kill_profile_holder(raw, "wa command while a lane held it"))
    _PAUSED.add(name)
    try:
        POOL.drop(name, "paused for a CRM WhatsApp command", wait=False)   # W200: free the profile
        deadline = now() + wait_sec
        waited = False
        while in_use(name) and now() < deadline:
            if not waited:
                log.info("[%s] paused for a CRM WhatsApp command — waiting for the lane to release it", name)
            waited = True
            sleep(2.0)
        if in_use(name):
            log.warning("[%s] the WhatsApp lane did not release this profile in %ds — evicting its Chrome",
                        name, int(wait_sec))
            evict(name)
        elif waited:
            log.info("[%s] lane released the profile — running the command", name)
        return fn()
    finally:
        _PAUSED.discard(name)


def _wait_while_paused(should_stop: Callable[[], bool], name: str | None = None, *,
                       max_sec: float = WA_PAUSED_LANE_WAIT_SEC,
                       sleep: Callable[[float], None] = time.sleep,
                       now: Callable[[], float] = time.monotonic) -> bool:
    """W142, lane side: block (≤`max_sec`, stop-aware) while `name` — or, None, any account at
    all — is paused for a CRM command, instead of ending the slice as "no enabled account
    left". True when the pause lifted, False on stop / timeout."""
    def paused() -> bool:
        return name in _PAUSED if name else bool(_PAUSED)
    deadline = now() + max_sec
    logged = False
    while paused() and now() < deadline:
        if should_stop():
            return False
        if not logged:
            log.info("WhatsApp lane waiting: %s paused for a CRM command", name or "every account is")
            logged = True
        sleep(2.0)
    return not paused()


_ACCOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,29}$")


def rename_account(old: str, new: str, *, busy: bool = False, store: "Store | None" = None) -> tuple[bool, str]:
    """W80: rename a WhatsApp account on this machine — its profile directory and its
    store row — so the CRM can call a number what it is ("sales", "hardik-personal")
    instead of main/spare1. Refused while anything could be holding the profile: a login
    window on either name, or a job in flight (`busy`), since a Chrome with the old
    directory open would keep writing into a folder that no longer exists."""
    old, new = (old or "").strip(), (new or "").strip()
    if not old or not new:
        return False, "usage: <old>><new>"
    if not _ACCOUNT_RE.match(new):
        return False, f"bad name {new!r} — lowercase letters, digits, - and _ only (max 30)"
    if old == new:
        return False, "same name"
    if busy:
        return False, "a job is running on this machine — stop it, then rename"
    if login_in_progress(old) or login_in_progress(new):
        return False, "a WhatsApp login window is open — finish or close it first"
    # Raw paths: profile_dir() creates the folder it names, which would make every
    # target look taken.
    src, dst = settings.wa_profiles_dir / old, settings.wa_profiles_dir / new
    if dst.exists():
        return False, f"{new} already exists on this machine"
    from webscraper.store import Store as _Store
    st = store or _Store()
    known = {a["name"] for a in st.list_wa_accounts()}
    if old not in known and not src.exists():
        return False, f"{old} is not an account on this machine"
    if new in known:
        return False, f"{new} already exists on this machine"
    if src.exists():
        try:
            from webscraper.browser_recovery import kill_profile_holder
            kill_profile_holder(src, "wa rename")
        except Exception:                                         # noqa: BLE001
            pass
        src.rename(dst)
    if old in known:
        st.rename_wa_account(old, new)
    else:
        st.add_wa_account(new)
    log.info("[%s] renamed to %s", old, new)
    return True, f"renamed {old} → {new}"


def reset_account(name: str, *, busy: bool = False) -> tuple[bool, str]:
    """W91 (CRM T528): forget a WhatsApp account on this machine — evict any Chrome holding
    its profile, delete the profile directory and the store row — so the next wa-login
    starts from a clean QR. Refused while a job or a login could be using the profile."""
    name = (name or "").strip()
    if not name or not _ACCOUNT_RE.match(name):
        return False, f"bad name {name!r}"
    if busy:
        # W142: pause the lane for this account and run, instead of refusing.
        return with_lane_paused(name, lambda: reset_account(name))
    if login_in_progress(name):
        return False, "a login window is open for this account — close it first"
    import shutil
    d = settings.wa_profiles_dir / name
    if d.exists():
        try:
            from webscraper.browser_recovery import kill_profile_holder
            kill_profile_holder(d, "wa reset")
        except Exception:                                         # noqa: BLE001
            pass
        shutil.rmtree(d, ignore_errors=True)
    # W198 (CRM T1391): the row removal used to be `except: pass` — a "database is locked" left `main`
    # enabled on 1 - PC after "deleted main", and the next re-verify gave it a session slot. Retry, then
    # check the row is really gone; say so instead of reporting a delete that did not happen.
    gone = False
    for attempt in range(3):
        try:
            st = Store()
            st.remove_wa_account(name)
            gone = not any(str(a["name"]) == name for a in st.list_wa_accounts())
        except Exception as e:                                    # noqa: BLE001
            log.warning("[%s] could not remove the account row (attempt %d/3): %s", name, attempt + 1,
                        str(e).splitlines()[0][:120])
        if gone:
            break
        time.sleep(2.0 * (attempt + 1))
    if not gone:
        return False, (f"{name}: profile wiped but its account row could not be removed (database busy) — "
                       "run the delete again")
    log.info("[%s] WhatsApp profile reset — next wa-login starts from a fresh QR", name)
    return True, f"reset {name} — start a new session to link it again"


# -- unlink / delete (W110, CRM T592) --------------------------------------------------
#: WhatsApp Web's chat-list menu (⋮) and, in newer builds, the Settings entry of the left
#: rail. Either leads to "Log out", which asks once more before logging out.
_MENU_SEL = ('div[role="button"][aria-label="Menu"], [aria-label="Menu"], '
             'span[data-icon="menu"], span[data-icon="more-refreshed"], [title="Menu"]')
_SETTINGS_SEL = ('[aria-label="Settings"], span[data-icon="settings-refreshed"], '
                 'span[data-icon="settings"], [title="Settings"]')
_LOGOUT_ITEM_SEL = ('div[role="menuitem"]:has-text("Log out"), li:has-text("Log out"), '
                    'div[role="button"]:has-text("Log out"), [aria-label="Log out"]')
_LOGOUT_CONFIRM_SEL = ('div[role="dialog"] button:has-text("Log out"), '
                       'div[data-animate-modal-popup="true"] button:has-text("Log out"), '
                       '[data-testid="popup-controls-ok"]')
_PHONE_HINT = "unlink it from the phone: WhatsApp → Settings → Linked devices"


def _account_guard(name: str, busy: bool, verb: str) -> tuple[str, str | None]:
    """The refusals unlink / delete share with reset: bad label, or a login window holding
    the profile. W142: a job in flight (`busy`) no longer refuses — the caller runs under
    `with_lane_paused` instead (the Mac, 2026-10-05: "stop it, then delete" with no terminal)."""
    name = (name or "").strip()
    if not name or not _ACCOUNT_RE.match(name):
        return name, f"bad name {name!r}"
    if login_in_progress(name):
        return name, "a login window is open for this account — close it first"
    return name, None


def _click_first(page: Page, selectors: str, timeout_ms: int) -> bool:
    try:
        page.locator(selectors).first.click(timeout=timeout_ms)
        return True
    except Exception:                                             # noqa: BLE001
        return False


def _log_out_of_whatsapp(name: str) -> tuple[bool, str]:
    """Open the account's WhatsApp Web and log it out (Menu → Log out → Log out). Logging
    out from the web client is what removes it from the phone's Linked devices; deleting the
    profile folder alone leaves a stale linked device on the phone until WhatsApp expires it."""
    d = settings.wa_profiles_dir / name
    if not d.exists():
        return True, "no saved session on this machine"
    try:
        from webscraper.browser_recovery import kill_profile_holder
        kill_profile_holder(d, "wa unlink")
    except Exception:                                             # noqa: BLE001
        pass
    mark_profile_clean(d)
    with sync_playwright() as pw:
        ctx = _br.launch_evicting(lambda: pw.chromium.launch_persistent_context(
            user_data_dir=str(d), locale="en", **_launch_kwargs(wa_window_mode(), name)), d, "wa unlink")
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://web.whatsapp.com/", timeout=60_000, wait_until="domcontentloaded")
            st = wait_boot(page, name, blank_ms=60_000, sync_max_sec=120)
            if st == "qr":
                Store().set_wa_status(name, "logged_out")
                return True, "already unlinked (WhatsApp Web shows the QR)"
            if st != "chat":
                return False, f"WhatsApp Web did not load ({st}) — {_PHONE_HINT}"
            found = _click_first(page, _MENU_SEL, 15_000) and _click_first(page, _LOGOUT_ITEM_SEL, 8_000)
            if not found:
                page.keyboard.press("Escape")
                found = _click_first(page, _SETTINGS_SEL, 10_000) and _click_first(page, _LOGOUT_ITEM_SEL, 10_000)
            if not found:
                return False, f"could not find WhatsApp Web's Log out — {_PHONE_HINT}"
            _click_first(page, _LOGOUT_CONFIRM_SEL, 10_000)      # newer builds confirm; older log out at once
            try:
                page.wait_for_selector(_QR_SEL, timeout=45_000)
            except PWTimeout:
                return False, f"pressed Log out but WhatsApp Web did not return to the QR — {_PHONE_HINT}"
            Store().set_wa_status(name, "logged_out")
            log.info("[%s] logged out of WhatsApp Web — removed from the phone's Linked devices", name)
            return True, "unlinked — removed from the phone's Linked devices"
        finally:
            ctx.close()


def unlink_account(name: str, *, busy: bool = False) -> tuple[bool, str]:
    """W110 (CRM T592): log a WhatsApp account out of WhatsApp Web on this machine. The
    account and its (now logged-out) profile stay, shown as not linked, so Start session can
    link it again."""
    name, err = _account_guard(name, busy, "unlink")
    if err:
        return False, err
    if busy:
        return with_lane_paused(name, lambda: unlink_account(name))
    try:
        ok, msg = _log_out_of_whatsapp(name)
    except Exception as e:                                        # noqa: BLE001
        ok, msg = False, f"could not open WhatsApp Web: {str(e).splitlines()[0][:120]} — {_PHONE_HINT}"
    if ok:
        # W142: an unlinked account stays out of the lanes' rotation (the next login re-enables it).
        try:
            Store().disable_wa_account(name, "unlinked")          # W185: logs the drop once
        except Exception:                                         # noqa: BLE001
            log.debug("[%s] could not mark disabled after unlink", name, exc_info=True)
    return ok, (f"{name}: {msg}" if ok else msg)


def delete_account(name: str, *, busy: bool = False) -> tuple[bool, str]:
    """W110 (CRM T592): unlink, then forget the account on this machine (profile folder +
    store row, as `reset_account`) with no new QR. User choice 2026-09-14: if the log-out
    cannot happen, delete anyway and say to remove the device from the phone."""
    name, err = _account_guard(name, busy, "delete")
    if err:
        return False, err
    if busy:
        return with_lane_paused(name, lambda: delete_account(name))
    try:
        logged_out, msg = _log_out_of_whatsapp(name)
    except Exception as e:                                        # noqa: BLE001
        logged_out, msg = False, f"could not open WhatsApp Web: {str(e).splitlines()[0][:120]} — {_PHONE_HINT}"
    wiped, wmsg = reset_account(name)
    if not wiped:
        return False, wmsg
    log.info("[%s] WhatsApp account deleted (%s)", name, "logged out first" if logged_out else "logout failed")
    if logged_out:
        return True, f"deleted {name} — logged out of WhatsApp and removed from this machine"
    return True, f"deleted {name} from this machine, but WhatsApp was NOT logged out: {msg}"


def _disable_account(store, name: str, kind: str, detail: str = "") -> None:
    """W185: `disabled=1` + a one-time drop event; a store without the W185 helper (test doubles)
    gets the plain flag.
    W216 (CRM T1580): a logout is WhatsApp's ban warning — the number rests on every machine."""
    if kind == "logged_out":
        try:
            _wb.BUDGET.report_logout(name)
        except Exception as e:                                    # noqa: BLE001
            log.warning("[%s] logout rest not recorded: %s", name, e)
    if hasattr(store, "disable_wa_account"):
        store.disable_wa_account(name, kind, detail)
    else:
        store.conn.execute("UPDATE wa_accounts SET disabled=1 WHERE name=?", (name,))
        store.conn.commit()


def login(name: str, *, busy: bool = False) -> bool:
    """Open WhatsApp Web headed; wait for the QR to be scanned. Returns True on success.
    W142: `busy` (a job runs on this machine) pauses the lane for this account instead of
    colliding with its Chrome — see `with_lane_paused`.

    W70: a profile whose WhatsApp Web client never gets past the splash is wiped and
    relaunched once. The ASUS spent two whole windows on that screen (2026-09-08) and
    never saw a QR; a fresh profile boots to the QR in seconds. A profile that shows
    the chat list is linked and is never touched. Only a profile that shows NOTHING
    within the boot window is treated as broken — and nothing linked ever looks like
    that.
    """
    if _wb.is_blocked(name):                                      # W216: banned number, never relinked
        log.error("wa_login %r: this number is on the WhatsApp blocklist (banned) — not opening a login", name)
        return False
    if _wb.BUDGET.resting_until(name):
        log.warning("wa_login %r: %s — logging in anyway because it was asked for by hand", name,
                    _wb.BUDGET.reason_text(name))
    if _wa_off():                                                 # W184: a hand-run relink still works
        log.warning("wa_login %r: WhatsApp is switched off on this machine (wa_off, W184) — opening the "
                    "login window anyway; no job uses WhatsApp here until wa_off is cleared", name)
    if busy:
        return with_lane_paused(name, lambda: login(name))
    Store().add_wa_account(name)
    POOL.drop(name, "login window", if_idle=True)               # W200
    _LOGIN_ACTIVE.add(name)
    ok = False
    try:
        with sync_playwright() as pw:
            used = browser_for(name)
            fell_back = False
            booted = _login_attempt(pw, name, browser=used)
            alt = other_browser(used)
            if booted is None and alt:
                # W91: "never rendered" can be the BROWSER, not the profile — the Mac's
                # `main` was wiped three times in an hour (2026-09-09) by this rule while
                # the installed Chrome simply would not paint WhatsApp Web. Try the other
                # binary once before destroying a possibly-linked session.
                log.warning("[%s] WhatsApp Web never rendered with %s — retrying with %s",
                            name, _browser_label(used), _browser_label(alt))
                try:
                    booted = _login_attempt(pw, name, browser=alt)
                except PWError as e:
                    # W94: bundled Chromium refuses a profile the installed Chrome upgraded
                    # ("Target page, context or browser has been closed" at launch). Not a
                    # failed command — the other browser simply cannot open this profile.
                    log.warning("[%s] %s could not open this profile: %s", name, _browser_label(alt), str(e).splitlines()[0][:120])
                    booted = None
                if booted is not None:
                    used, fell_back = alt, True
            if booted is None:
                # W163 (CRM T1047): this used to WIPE the profile ("never rendered -> broken"). On an
                # 8 GB machine at 90 % RAM WhatsApp Web can take longer than the boot window to paint —
                # DELL / ASUS / MI lost LINKED sessions to this on 2026-10-06/07 and then needed a real
                # QR. "Did not render" is the machine or Chrome, never proof the link is gone. The
                # session is kept; `wa_reset` is the deliberate wipe.
                LAST_LOGIN_RESULT[name] = ("WhatsApp Web did not render in either browser within the boot window — "
                                           "that is this machine (RAM / Chrome), not the link; the saved session was "
                                           "kept. Try Start session again when the machine is quieter, or use "
                                           "WhatsApp reset to wipe it on purpose")
                log.warning("[%s] %s", name, LAST_LOGIN_RESULT[name])
            if booted is not None:
                # W93: the binary that painted this profile (QR or chat list) is the one every
                # later open — job checks, probes, the next Start session — must use.
                remember_browser(name, used, machine=fell_back)
                _BROWSER_FELL_BACK.pop(name, None)
            ok = bool(booted)
            if ok:
                LAST_LOGIN_RESULT.pop(name, None)
                try:
                    Store().set_wa_needs_relink(name, False)       # W143: a fresh QR link ends the flag
                except Exception:                                 # noqa: BLE001
                    log.warning("[%s] could not clear needs_relink", name, exc_info=True)
    finally:
        _LOGIN_ACTIVE.discard(name)                                # W68
    return ok


def _browser_label(browser: str) -> str:
    return "the installed Chrome" if browser == "chrome" else "the bundled Chromium"


def _login_attempt(pw, name: str, browser: str | None = None) -> bool | None:
    """One headed login window. True = linked, False = QR shown but not scanned in time,
    None = the client never rendered anything at all (the profile is the problem).
    `browser` = "chrome" | "chromium" (W91/W93); default = the profile's own (`browser_for`)."""
    mark_profile_clean(profile_dir(name))
    # W142: a stale Chrome on this profile (the Mac, 2026-10-05 15:05) is evicted and the
    # launch retried once instead of failing the command.
    ctx = _br.launch_evicting(lambda: pw.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir(name)), headless=False, locale="en",
        **_channel_of(browser or browser_for(name)),
        viewport={"width": 1100, "height": 820},
        # W116 (CRM T648): Chrome reopens a profile at the window position it last had. A profile
        # that ever ran "hidden" was parked at -32000,-32000, so the QR window came up off-screen on
        # 5 - MI (only a sliver at the left edge, QR unscannable). Pin it on screen explicitly.
        args=merge_args(["--disable-blink-features=AutomationControlled", *RESTORE_BUBBLE_ARGS,
                         *ON_SCREEN_ARGS], lean_args("wa"))),
        profile_dir(name), "wa-login")
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # W92: domcontentloaded, not the full load — WhatsApp Web keeps loading assets
        # long after the QR / chat list is on screen; the selector wait below is the gate.
        page.goto("https://web.whatsapp.com/", timeout=60_000, wait_until="domcontentloaded")
        # W63: the scan window starts once the page has actually rendered — QR or chat
        # list — not the moment the tab opened; WhatsApp Web's own boot took the whole
        # window on the ASUS before, and no QR was ever shown.
        state = wait_boot(page, name, blank_ms=_BOOT_TIMEOUT_MS)
        if state == "blank":
            log.warning("[%s] WhatsApp Web showed nothing after %ds", name, _BOOT_TIMEOUT_MS // 1000)
            return None
        if state == "syncing":
            # W94: a session that is downloading messages IS linked (a QR would show otherwise).
            # Say so and keep the profile — the sync resumes on the next open.
            log.info("[%s] linked — WhatsApp is still downloading messages (%ds); the session is saved and the sync finishes on the next run",
                     name, int(wa_sync_max_sec()))
            Store().set_wa_status(name, "logged_in")
            return True
        if state == "chat":
            log.info("[%s] already linked - session in %s", name, profile_dir(name))
            Store().set_wa_status(name, "logged_in")
            return True
        log.info("[%s] scan the QR in the window (2 min)...", name)
        try:
            page.wait_for_selector(
                'div[aria-label="Chat list"], [data-testid="chat-list"], #pane-side',
                timeout=_LOGIN_TIMEOUT_MS)
            log.info("[%s] logged in - session saved to %s", name, profile_dir(name))
            Store().set_wa_status(name, "logged_in")               # W64
            try:
                Store().mark_wa_linked(name)                       # W185: a real QR scan restarts the count
            except Exception:                                     # noqa: BLE001
                log.warning("[%s] could not reset checks_since_link", name, exc_info=True)
            time.sleep(1.5)   # let WA flush the session to disk before we close
            return True
        except PWTimeout:
            log.warning("[%s] timed out waiting for QR scan", name)
            LAST_LOGIN_RESULT[name] = "QR code was shown but not scanned within 2 min — open Start session again and scan it"
            Store().set_wa_status(name, "logged_out")              # W64
            return False
    finally:
        # T336: a goto that throws (offline, DNS hiccup) must not leak this window —
        # it stayed open at about:blank until the process was killed by hand.
        ctx.close()


class WaOff(RuntimeError):
    """W184: WhatsApp is switched off on this machine (`WA_OFF` / `WA_OFF__<DEVICE>`)."""


def _wa_off() -> bool:
    try:
        from webscraper.lanes import wa_off
        return wa_off()
    except Exception:                                             # noqa: BLE001
        return False


def account_status(name: str) -> str:
    """Probe a profile: 'logged_in' | 'logged_out' | 'unknown'.

    W65: 'unknown' matters. `_is_logged_in` returns False both when WhatsApp shows the
    QR (really logged out) and when the page never rendered at all (slow client, the
    profile already open in another Chrome, no network). Recording the second as
    'logged_out' is how a working machine ends up marked dead — the same misread the
    `disabled` flag was once set by. Only a page that actually showed the link-device
    screen counts as logged out; anything else leaves the last known answer alone.
    """
    if _wa_off():                                                 # W184: no WhatsApp Chrome here
        log.info("WhatsApp probe for %r skipped — WhatsApp is switched off on this machine (wa_off, W184)", name)
        return "unknown"
    POOL.drop(name, "status probe", if_idle=True)               # W200: an idle pooled browser holds the profile
    mark_profile_clean(profile_dir(name))
    with sync_playwright() as pw:
        # W88: the installed Chrome in new-headless mode — headless CHROMIUM never rendered
        # WhatsApp Web on these profiles, so this probe answered "unknown" after a 40 s
        # wait on every job boundary (the T499 gap). Same launch the headless verify mode
        # uses, which answered in ~5 s.
        ctx = _br.launch_evicting(lambda: pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir(name)), locale="en",
            **_launch_kwargs("headless", name)), profile_dir(name), "wa status probe")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto("https://web.whatsapp.com/", timeout=60_000, wait_until="domcontentloaded")
            st = wait_boot(page, name, blank_ms=40_000, sync_max_sec=90)
            if st == "chat":
                state = "logged_in"
            elif st == "qr":
                state = "logged_out"        # the link-device screen: it really is unlinked
            else:
                state = "unknown"           # blank or still syncing — say nothing rather than lie
            if state != "unknown":
                Store().set_wa_status(name, state)                 # W64
        finally:
            ctx.close()
    return state


# -- batch verification with account rotation + daily cap -----------------------
#: W131b: per-account check counter, module-level so it survives the lane's 25-number calls.
_CHECKS_SINCE_RECYCLE: dict[str, int] = {}


def verify_places(
    store: Store,
    rows: "list[dict[str, Any]] | WaFeed",
    # (place_key, status, resolved_number|None, source|None). W26 added the 4th arg —
    # which of the place's numbers this verdict is about (maps | wa_link | site).
    on_progress: Callable[..., None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    job_id: int | None = None,
    # W59: this job's own window choice for WhatsApp Web. None = the agent's
    # WA_VERIFY_HEADLESS setting, which is what every run used before.
    headless: bool | None = None,
    # W76: run every number on THIS account instead of rotating. The WhatsApp lane
    # splits a batch across linked accounts and runs the slices at once; each slice
    # pins its own account so two threads never share one Chrome profile.
    account: str | None = None,
    # W196: keep the browsers open after this call (the live lane, one session per thread). None =
    # everything is closed in `finally`, exactly as before.
    session: "WaSession | None" = None,
) -> dict[str, int]:
    """Verify numbers against WhatsApp, one verdict per NUMBER (W26).

    A row carrying `number` (+ `source`) — what `Store.pending_wa_verify` hands the lane —
    is checked on that one number. A bare place row (CLI, the CRM re-verify) expands to
    every distinct candidate via `store.wa_candidates`: the Maps phone, a WhatsApp link,
    the website's own numbers. With `job_id` each verdict lands in `wa_checks` and the
    place-level `wa_verified` / `whatsapp_number` are re-derived (`record_wa_check`).

    Rotates across enabled accounts, respects each account's daily cap, paces checks.
    Returns counts: {yes, no, unknown, checked, capped, no_number}.
    """
    if _wa_off():                                                 # W184: never launch WhatsApp Chrome here
        raise WaOff("WhatsApp is switched off on this machine (wa_off, W184)")
    from webscraper.store import wa_candidates
    on_progress = on_progress or (lambda pk, s, num=None, source=None: None)
    should_stop = should_stop or (lambda: False)
    cap = settings.wa_daily_cap
    today = date.today().isoformat()
    counts = {"yes": 0, "no": 0, "unknown": 0, "checked": 0, "capped": 0, "no_number": 0}

    all_accounts = store.list_wa_accounts()
    accounts = [a for a in all_accounts if not a["disabled"] and not a.get("needs_relink")
                and not a.get("sync_stuck")]                   # W171: benched = out of rotation too
    if not accounts:
        relink = [str(a["name"]) for a in all_accounts if a.get("needs_relink")]
        if relink:                                                # W143
            raise WaNotLoggedIn(f"WhatsApp account(s) need a fresh QR relink: {', '.join(relink)}")
        stuck = [str(a["name"]) for a in all_accounts if a.get("sync_stuck")]
        if stuck:                                                 # W171: linked, benched on this machine
            raise WaNotLoggedIn("WhatsApp account(s) linked but stuck syncing on this machine (benched, "
                                f"re-probed every 5 min): {', '.join(stuck)}")
        raise WaNotLoggedIn("no WhatsApp accounts - run `python -m webscraper wa-login <name>` first")

    open_ctx: dict[str, Any] = {}      # name -> (pw_ctx, page); all closed in `finally`
    relaunchers: dict[str, Relauncher] = {}   # name -> its own relaunch budget
    # W131b: the counter MUST live outside this call — the WhatsApp lane calls verify_places
    # with 25 numbers at a time (`pending_wa_verify(job_id, 25)`) and the re-verify slices
    # similarly, so a per-call dict never reached 150 and the recycle never fired (measured:
    # 0 recycles in 3 h on every machine while the Maps ones fired constantly).
    checks_since_recycle = _CHECKS_SINCE_RECYCLE
    # W102: the Playwright driver is started INSIDE the try below (after the targets are
    # expanded), so there is no window where a live driver sits outside the `finally`.
    # It used to start here, before the expansion loop — and that loop writes to sqlite
    # (`set_wa_verify`, the progress callback), so a `database is locked` there leaked
    # the driver process, its two pipes and its event loop for the rest of the agent.
    pw: Any = None
    if session is not None and session.owner not in (None, threading.get_ident()):
        log.warning("WhatsApp session belongs to another thread — this call opens its own (W196)")
        session = None
    if session is not None:
        # W196: carry on with the browsers the previous batch left open. The relaunch budget is per
        # call as before (a crash in batch 1 must not eat batch 40's budget).
        session.owner = threading.get_ident()
        open_ctx, relaunchers, pw = session.open_ctx, session.relaunchers, session.pw
        for _rl in relaunchers.values():
            _rl.attempts = 0

    def _relaunch(name: str, where: str) -> bool:
        """Rebuild `name`'s dead browser and refresh its handle. False once its cap is spent.

        The rebuild reuses data/wa-profiles/<name>/ because the WhatsApp session lives in
        that profile (IndexedDB, not cookies) - a fresh dir comes back as an unlinked
        device demanding a QR, i.e. it would silently kill a perfectly good account.
        """
        rl = relaunchers.get(name)
        if rl is None:
            return False
        try:
            if not rl.recover(where):
                return False
        except WaNotLoggedIn:
            open_ctx.pop(name, None)      # relaunched profile came back unlinked
            raise
        open_ctx[name] = rl.current
        return True

    def _close_account(name: str) -> None:
        """W137: drop `name`'s browser so its next open is a clean WhatsApp Web boot."""
        pair = open_ctx.pop(name, None)
        ctx = pair[0] if isinstance(pair, tuple) else pair
        try:
            if ctx is not None:
                ctx.close()
        except Exception:                                         # noqa: BLE001
            pass

    if session is not None:
        # W196: a kept browser whose account left the rotation (disabled / NEEDS RELINK / benched) or
        # is being linked / paused for a CRM command right now is closed before anything else.
        _usable = {str(a["name"]) for a in accounts}
        for _n in [n for n in list(open_ctx)
                   if n not in _usable or n in _PAUSED or login_in_progress(n)]:
            log.info("[%s] closing its kept WhatsApp browser — out of rotation / paused (W196)", _n)
            _close_account(_n)
            relaunchers.pop(_n, None)

    def _resync_recover(name: str, ep: int) -> bool:
        """W143 episode 3: kill the profile's Chrome + its lock files (SingletonLock/Socket/Cookie,
        lockfile), relaunch, and wait ONE long sync out. True = the chat list came up, the account
        is usable again. The profile itself is never touched."""
        wait = wa_resync_long_wait_sec()
        msg = (f"{name}: re-sync episode {ep} — full browser recovery: closing its Chrome, clearing the "
               f"profile locks and waiting up to {int(wait / 60)} min for one sync to finish")
        log.warning("[%s] %s", name, msg)
        if job_id is not None:
            store.log(job_id, "whatsapp", msg, "warn")
        _close_account(name)
        relaunchers.pop(name, None)
        try:
            _br.kill_profile_holder(profile_dir(name), "W143 re-sync recovery")
        except Exception as e:                                    # noqa: BLE001
            log.warning("[%s] could not evict the profile holder: %s", name, e)
        _SYNC_MAX_OVERRIDE[name] = wait
        t0 = time.monotonic()
        try:
            page = _ensure_session(pw, open_ctx, relaunchers, name, headless)
        except (WaUnavailable, WaNotLoggedIn) as e:
            log.warning("[%s] recovery did not help: %s", name, e)
            return False
        finally:
            _SYNC_MAX_OVERRIDE.pop(name, None)
        if page is None:
            return False
        unavailable.discard(name)
        done = f"{name}: WhatsApp Web finished syncing after {int(time.monotonic() - t0)}s — checks resume"
        log.info("[%s] %s", name, done)
        if job_id is not None:
            store.log(job_id, "whatsapp", done, "info")
        return True

    def _check(name: str, num: str) -> str:
        """One number on one account, retried on a fresh browser if Chrome dies.

        A relaunch is NOT another check: `bump_wa_account` and the counters run once per
        number in the caller, so a crash can never eat into the daily cap. Pacing is
        untouched too - the caller's randomised sleep still happens once per number.
        """
        _nx = targets[pos[0]][1] if pos[0] < len(targets) else None   # W205b: next number, for pipelining
        _conc = wa_inapp_concurrency()
        _ahead = [t[1] for t in targets[pos[0]:pos[0] + _conc - 1]] if _conc > 1 else None   # W207
        last_inapp[0] = False
        inapp = inapp_lookup(open_ctx[name][1], name, num, _nx, _ahead)     # W205: no reload
        if inapp is not None and not inapp_needs_audit(name):
            last_inapp[0] = True
            return inapp
        st = _check_sendurl(name, num)
        if inapp is not None:
            if inapp_note_audit(name, inapp, st):
                log.info("[%s] in-app verdict %s for %s matches the send URL (%d/%d calibration, W205)",
                         name, inapp, num, min(_INAPP_AGREE.get(name, 0), WA_INAPP_CALIBRATE), WA_INAPP_CALIBRATE)
            elif job_id is not None:
                try:
                    store.log(job_id, "whatsapp", f"{name}: in-app check disagreed with the send URL on {num} "
                              f"(in-app {inapp}, send URL {st}) — in-app switched off for this account (W205)", "warn")
                except Exception:                                 # noqa: BLE001
                    pass
        return st

    def _check_sendurl(name: str, num: str) -> str:
        """The pre-W205 path: one full send-URL load per number."""
        nav_retries = 0
        while True:
            page = open_ctx[name][1]
            try:
                page.goto(WA_SEND.format(num=num), timeout=60_000, wait_until="domcontentloaded")
                st = _decide(page)
                if st == "unknown" and _boot_state(page) in ("syncing", "blank"):
                    # W96: "could not decide" was mostly WhatsApp Web not being ready, not the
                    # number. The lane relaunches Chrome per batch, a real account re-syncs on
                    # every boot, and each send-URL goto is a full reload that can land on the
                    # sync splash / a blank page again — 25 s later `_decide` gave up. MI
                    # answered 'unknown' on 59 % of 699 checks that way, DELL on 63 %. Wait
                    # for the client once (bounded), reload the number, decide again.
                    boot_after = wait_boot(page, name, blank_ms=40_000, sync_max_sec=min(wa_sync_max_sec(), 120))
                    if boot_after == "syncing":
                        # W115 (CRM T646): still mid-sync after waiting — WhatsApp itself was
                        # never ready to answer for this number, so it was never really
                        # "checked". Tell the caller to re-queue it rather than record 'unknown'.
                        return _STILL_SYNCING
                    # W195 (CRM T1387): the send URL is already loaded — once the client is up it opens
                    # the chat / not-on-WhatsApp popup by itself. Decide on THIS page first; a second
                    # full reload (DELL: another slow boot per number) only when that still cannot tell.
                    st = _decide(page, timeout_ms=8_000)
                    if st == "unknown":
                        page.goto(WA_SEND.format(num=num), timeout=60_000, wait_until="domcontentloaded")
                        st = _decide(page)
                    log.info("[%s] number %s: WhatsApp Web was still loading — re-checked (%s)", name, num, st)
                    if st == "unknown":
                        # W137: a re-check straight off the sync splash that still cannot decide
                        # is not an answer either — the caller re-queues it (bounded) or benches
                        # the account; it is never recorded 'unknown' here.
                        return _STILL_SYNCING
                _dismiss_popup(page)
                return st
            except PWTimeout:                 # subclass of PWError - must stay above it
                return "unknown"
            except PWError as e:
                if is_crashed(e) and not is_closed(e):
                    # W197 (CRM T1388): the renderer died (V8 heap / RAM) — the tab is dead, retrying
                    # navigation in place only produced 'unknown'. Say so, then relaunch like a crash.
                    msg = (f"{name}: WhatsApp tab crashed (out of memory?) on number {num} — relaunching "
                           f"its Chrome (JS heap cap {lean_heap_mb('wa')} MB)")
                    log.warning("[%s] %s", name, msg)
                    if job_id is not None:
                        try:
                            store.log(job_id, "whatsapp", msg, "warn")
                        except Exception:                         # noqa: BLE001
                            pass
                    if not _relaunch(name, f"number {num} (tab crashed)"):
                        raise
                    continue
                if is_closed(e):
                    # maps.py has had this since job #3 died mid-feed with TargetClosedError;
                    # the lanes split (2026-08-23) gave WhatsApp its own long-lived browser
                    # and no recovery at all, so one dead Chrome took the entire lane with it.
                    if not _relaunch(name, f"number {num}"):
                        raise
                    continue
                # T338: a plain navigation failure (net::ERR_CONNECTION_CLOSED/RESET/…) is
                # NOT "the browser died" — `is_closed()` correctly says no, but before this
                # fix that meant the error was re-raised anyway and killed the whole lane
                # (screenshot: 2h46m of good checks thrown away by one flaky request). The
                # browser and page are still alive here, so just retry navigation in place.
                if nav_retries >= 2:
                    log.warning("[%s] number %s: navigation kept failing (%s) - skipping",
                                name, num, e)
                    return "unknown"
                nav_retries += 1
                time.sleep(3.0)
                # loop: retry this ONE number on the relaunched browser.

    # Expand to (row, bare digits, source) — one entry per number to check.
    # W195: a `WaFeed` (shared by every parallel session of the job) is expanded one row at a time
    # as this session gets free; a plain list is expanded up front exactly as before.
    feed = rows if isinstance(rows, WaFeed) else None
    targets: list[tuple[dict[str, Any], str, str]] = []

    def _expand(r: dict[str, Any]) -> None:
        pk = r["place_key"]
        if r.get("number"):
            d = "".join(ch for ch in str(r["number"]) if ch.isdigit())
            if 8 <= len(d) <= 15:
                targets.append((r, d, str(r.get("source") or "maps")))
            return
        cands = wa_candidates(r)
        if not cands:
            # Legacy single-number fallback covers a row whose phone did not parse for its
            # region but is still a plausible bare number.
            legacy = _e164_digits(r.get("phone"), r.get("whatsapp_number"), r.get("country"))
            if legacy:
                cands = [(f"+{legacy}", "maps")]
        if not cands:
            counts["no_number"] += 1
            if job_id is not None:
                store.set_wa_verify(job_id, pk, "unknown", None)
            on_progress(pk, "unknown", None, None)
            return
        for e164, src in cands:
            targets.append((r, e164.lstrip("+"), src))

    if feed is None:
        for r in rows:
            _expand(r)
    pos = [0]                              # W195: index of the next target to hand out
    last_inapp = [False]                   # W207: the last verdict came from an in-app lookup (no audit)
    batch_i = [0]                          # W207: in-app verdicts since the last per-account delay

    def _next_targets():
        """W195: the targets in order (W115 re-queues append to the list), then — feed mode — the
        next row from the shared queue, until it is empty."""
        while True:
            if pos[0] < len(targets):
                # W205b: one row of look-ahead; W207: N-1 numbers for N lookups in flight (handed back
                # to the shared queue if this session ends before checking them).
                _need = max(1 if wa_inapp_prefetch() else 0, wa_inapp_concurrency() - 1)
                while (feed is not None and _need and wa_inapp_enabled()
                       and len(targets) - pos[0] - 1 < _need):
                    _la = feed.take()
                    if _la is None:
                        break
                    _expand(_la)
                pos[0] += 1
                yield targets[pos[0] - 1]
                continue
            nxt = feed.take() if feed is not None else None
            if nxt is None:
                return
            _expand(nxt)

    unavailable: set[str] = set()          # W93: accounts whose client never rendered this run
    requeue_tries: dict[tuple[str, str], int] = {}   # W115: (place_key, num) -> re-queues so far
    sync_strikes: dict[str, int] = {}      # W137: account -> consecutive sync non-answers
    sync_benched: set[str] = set()         # W137: accounts benched this slice for re-syncing
    sync_kept: dict[str, float] = {}       # W204: account -> seconds spent waiting a sync out in place
    stuck_cleared: set[str] = set()        # W171: accounts whose verdict already cleared `sync_stuck`
    clean_end = False                      # W196: only a call that ran to its end may keep its browsers
    try:
        for r, num, source in _next_targets():
            if should_stop():
                break
            if pw is None:
                pw = sync_playwright().start()     # W102/W195: only once there is a number to check
            pk = r["place_key"]

            # W142: a CRM command asked for one of our accounts — drop its Chrome now and keep off
            # it until the command is done (`with_lane_paused`); a pinned slice waits for it.
            for _p in [p for p in _PAUSED if p in open_ctx]:
                log.info("[%s] paused for a CRM WhatsApp command — closing its browser", _p)
                _close_account(_p)
                relaunchers.pop(_p, None)
            if account and account in _PAUSED and not _wait_while_paused(should_stop, account):
                break
            # W215 (CRM T1557): a number in its per-number cooldown is out of the rotation too.
            _cool = _wb.BUDGET.cooling_names(str(a["name"]) for a in accounts)
            name = account if account else store.pick_wa_account(cap, today, exclude=unavailable | _PAUSED | _cool)
            if name is None and not account and _PAUSED and _wait_while_paused(should_stop):
                name = store.pick_wa_account(cap, today, exclude=unavailable | _PAUSED | _cool)
            if name is None and not account and _cool:
                log.info("every usable WhatsApp number is cooling down (W215) — slice ends, numbers stay queued")
                break
            if name is not None and name not in unavailable:
                _ok, _until, _ev = _wb.BUDGET.take(name)
                if _ev == "end" and job_id is not None:
                    store.log(job_id, "whatsapp", f"{name}: per-number cooldown over — checks resume (W215)", "info")
                if not _ok:
                    if _ev == "start":
                        msg = f"{name}: {_wb.BUDGET.reason_text(name, _until)} — other numbers carry on (W216)"
                        log.warning("[%s] %s", name, msg)
                        if job_id is not None:
                            store.log(job_id, "whatsapp", msg, "warn")
                    _close_account(name)
                    relaunchers.pop(name, None)
                    if account:
                        break     # pinned slice: this number goes back to the queue
                    continue
            LAST_CHECK_ACCOUNT[threading.get_ident()] = name
            if name is None or name in unavailable:
                if name in unavailable:
                    break                       # this slice's own account cannot render — done here
                if cap > 0:
                    counts["capped"] += 1
                    log.info("all accounts hit the daily cap (%d) - stopping; re-run tomorrow", cap)
                else:
                    # No cap, so None means every account is disabled (logged out).
                    log.warning("no enabled WhatsApp account left - stopping")
                    if job_id is not None:
                        store.log(job_id, "whatsapp", "no enabled WhatsApp account left — run wa-login", "error")
                break

            try:
                page = _ensure_session(pw, open_ctx, relaunchers, name, headless)
            except WaUnavailable as e:
                # W93: the client never painted with any browser — skip the account for this
                # run only. It is NOT logged out: `disabled` and the W64 status stay as they are.
                unavailable.add(name)
                if getattr(e, "syncing", False):
                    sync_benched.add(name)                        # W143: a sync-out at boot is an episode too
                log.warning("%s", e)
                if job_id is not None:
                    store.log(job_id, "whatsapp", f"{name}: WhatsApp Web did not render on this machine — skipped this run, still linked", "warn")
                if account:
                    break         # W195: a pinned session ends here; this number goes back to the queue
                continue
            if page is None:      # account logged out — disable it and try the next row
                _disable_account(store, name, "logged_out", "session open found it logged out")   # W185
                log.warning("[%s] logged out - disabled; run wa-login to re-link", name)
                if account:
                    break         # W102: a pinned slice has no other account to move to
                continue

            # W115 (CRM T646): pause the WHOLE batch here if this account is mid-sync, instead
            # of walking into it number by number and reactively catching false 'unknown's —
            # one account answered 'unknown' on 13 of 42 numbers that way (syncing, not really
            # unresolvable). Bounded so a session that never finishes syncing does not hang.
            if _boot_state(page) == "syncing":
                if job_id is not None:
                    store.log(job_id, "whatsapp",
                              f"{name}: WhatsApp Web is syncing (messages downloading) — "
                              "pausing this batch until it's ready", "warn")
                wait_boot(page, name, blank_ms=1000, sync_max_sec=WA_BATCH_PAUSE_MAX_SEC)

            try:
                status = _check(name, num)
            except WaUnavailable as e:
                # W108 (CRM T566): Chrome died mid-number, `_check` relaunched it, and the fresh
                # profile sat on WhatsApp's "messages are downloading" splash for the whole sync
                # wait. That raised out of the run and failed the entire re-verify (#6621 on the
                # Mac: 129 numbers checked, three healthy accounts) — the same condition at
                # session start is already a skip-this-account-for-the-run. Treat it the same
                # way here: the account stays linked, this number stays unchecked for next time.
                unavailable.add(name)
                open_ctx.pop(name, None)
                if getattr(e, "syncing", False):
                    sync_benched.add(name)                        # W143
                log.warning("%s", e)
                if job_id is not None:
                    store.log(job_id, "whatsapp", f"{name}: WhatsApp Web was still syncing after a browser restart — skipped this run, still linked", "warn")
                if account:
                    break         # a pinned slice has no other account to move to
                continue
            except WaNotLoggedIn:
                # Session dropped mid-run, or a relaunch found the profile unlinked.
                try:
                    _disable_account(store, name, "logged_out", "session dropped mid-run")   # W185
                except sqlite3.Error:
                    # W113 (CRM T624): a lock here must not stop us ending the slice below —
                    # worst case the account gets re-tried once more before it is disabled.
                    log.warning("%s: could not mark disabled (db busy)", name)
                if account:
                    # W102: `account=` pins this slice, so `continue` re-opened the same
                    # unlinked profile for EVERY remaining number (a Chrome launch + a 40 s
                    # wait each) instead of ending the slice.
                    break
                continue

            if status == _STILL_SYNCING:
                # W137: three sync non-answers in a row = this account's WhatsApp Web is not
                # going to answer this slice. Bench it (still linked), close its browser, put
                # the number back untouched — never burn a real number's checks on a splash.
                strikes = sync_strikes.get(name, 0) + 1
                sync_strikes[name] = strikes
                _cap = wa_sync_keepalive_sec()
                if (strikes >= WA_SYNC_STRIKES
                        and sync_keepalive_action(bool(account), sync_kept.get(name, 0.0), _cap) == "wait"):
                    # W204 (CRM T1470): keep the browser OPEN and let WhatsApp Web finish its sync without
                    # loading another send URL (each load restarts it); the number goes back on this
                    # session's queue (handed to the job's shared queue if the session ends).
                    sync_strikes[name] = 0
                    targets.append((r, num, source))
                    waited0 = sync_kept.get(name, 0.0)
                    msg = (f"{name}: WhatsApp Web still syncing after {strikes} numbers — keeping its browser "
                           f"open and waiting the sync out in place ({int(waited0)}/{int(_cap)} s used, W204)")
                    log.info("[%s] %s", name, msg)
                    if job_id is not None:
                        store.log(job_id, "whatsapp", msg, "warn")
                    state = "syncing"
                    while not should_stop() and sync_kept.get(name, 0.0) < _cap:
                        t0 = time.monotonic()
                        try:
                            state = wait_boot(page, name, blank_ms=1000,
                                              sync_max_sec=min(120.0, _cap - sync_kept.get(name, 0.0)))
                        except Exception as e:                    # noqa: BLE001 — page died: the next number relaunches it
                            log.warning("[%s] in-place sync wait failed: %s", name, e)
                            state = "error"
                        sync_kept[name] = sync_kept.get(name, 0.0) + max(1.0, time.monotonic() - t0)
                        if state != "syncing":
                            break
                    log.info("[%s] in-place sync wait ended on %r after %d s in total (W204)",
                             name, state, int(sync_kept.get(name, 0.0)))
                    continue
                if strikes >= WA_SYNC_STRIKES:
                    if account and _cap > 0:
                        # W204: the keep-alive budget is spent — this is W171 stuck syncing, say so.
                        try:
                            store.set_wa_sync_stuck(name, True)
                        except Exception:                         # noqa: BLE001 — db busy / legacy store
                            pass
                    unavailable.add(name)
                    sync_benched.add(name)
                    _close_account(name)
                    msg = (f"{name}: WhatsApp Web keeps re-syncing (messages downloading) on every load — "
                           f"{strikes} numbers in a row got no answer; account skipped for this slice, still "
                           f"linked; its browser was closed to force a clean boot")
                    log.warning("[%s] %s", name, msg)
                    if job_id is not None:
                        store.log(job_id, "whatsapp", msg, "warn")
                    if account:
                        break         # a pinned slice has no other account to move to
                    continue
                # W115 (CRM T646): checked into a sync that never finished — this was not a
                # real answer, so put the number back on the queue (bounded) instead of
                # recording it 'unknown' and never revisiting it this batch. Does not touch
                # the daily cap: a re-queue is not a check.
                tries = requeue_tries.get((pk, num), 0) + 1
                requeue_tries[(pk, num)] = tries
                if tries <= WA_REQUEUE_MAX:
                    targets.append((r, num, source))
                    if job_id is not None:
                        store.log(job_id, "whatsapp",
                                  f"{name}: number re-queued ({tries}/{WA_REQUEUE_MAX}) — "
                                  "WhatsApp Web was still syncing", "warn")
                    continue
                log.warning("[%s] number %s: still syncing after %d re-queues — recording unknown",
                            name, num, WA_REQUEUE_MAX)
                status = "unknown"

            try:
                store.bump_wa_account(name, today)
            except sqlite3.Error:
                # W113 (CRM T624): job #279 (agent "4 - DELL", 2026-09-15 00:01:40 UTC) died here
                # on "database is locked" — `bump_wa_account` is a rotation counter, not the
                # verdict; losing one bump must not take the WhatsApp lane down with it.
                log.warning("%s: could not bump daily count (db busy) — continuing", name)
            counts[status] += 1
            counts["checked"] += 1
            if status in ("yes", "no"):
                sync_strikes[name] = 0                             # W137: a real answer clears the strikes
                sync_kept.pop(name, None)                          # W204: and refills the keep-alive budget
                resync_reset(name)                                 # W143: and ends the re-sync ladder
                if name not in stuck_cleared:                      # W171: a verdict proves the sync works
                    stuck_cleared.add(name)
                    try:
                        store.set_wa_sync_stuck(name, False)
                    except Exception:                             # noqa: BLE001 — db busy / legacy store
                        pass
            # W131 (2026-09-19): recycle this account's Chrome every `WA_RELAUNCH_EVERY`
            # checks. Each verdict is a full `page.goto` of a wa.me send URL, so the WhatsApp
            # tab grows exactly the way W120 measured on the Maps tab (0.5 -> 1.45 GB over ~40
            # navigations; only closing the context gives it back). W120 recycled Maps but not
            # this loop — which is why an 8 GB laptop running ONE job still sat at 86-92 % with
            # 4-5 GB of Chrome. Close + reopen costs ~2 s plus WhatsApp Web's own re-sync,
            # hence a much larger N than Maps uses.
            checks_since_recycle[name] = checks_since_recycle.get(name, 0) + 1
            _recycle_every = wa_relaunch_every()
            _allowed = recycle_allowed(name)                       # W143: one tick of the hold per check
            if (_recycle_every and _allowed and checks_since_recycle[name] >= _recycle_every
                    and recycle_deferred(checks_since_recycle[name], _recycle_every,
                                         account_mem_ratio(name), wa_recycle_mem_pct())):   # W196: + macOS RSS
                # W195 (CRM T1387): Chrome is still small — a recycle now only buys another boot.
                if checks_since_recycle[name] == _recycle_every:
                    log.info("[%s] WhatsApp recycle due after %d checks but Chrome is below %d%% of its RAM cap — "
                             "deferred (W195)", name, _recycle_every, int(wa_recycle_mem_pct()))
                _deferred = True
            else:
                _deferred = False
            if _recycle_every and checks_since_recycle[name] >= _recycle_every and _deferred:
                pass                                               # W195: keep counting, Chrome is small
            elif _recycle_every and checks_since_recycle[name] >= _recycle_every and not _allowed:
                # W143: this account's last load needed a long sync — a recycle now would only
                # re-sync it again. Keep counting; the recycle fires once the hold has run out.
                if checks_since_recycle[name] == _recycle_every:
                    log.info("[%s] WhatsApp recycle due but held — last sync took %ds, %d checks of backoff "
                             "left (W143)", name, int(_LAST_SYNC_SEC.get(name, 0)), _RECYCLE_HOLD.get(name, 0))
            elif _recycle_every and checks_since_recycle[name] >= _recycle_every:
                checks_since_recycle[name] = 0
                log.info("[%s] WhatsApp recycle due after %d checks (W131)", name, _recycle_every)
                rl = relaunchers.get(name)
                if rl is None:
                    # W131c: no Relauncher registered for this account (the session was opened
                    # on an earlier call and this `verify_places` invocation only reused the
                    # handle) — close the context directly; the next check re-opens it through
                    # `_ensure_session`, which is exactly what the recycle wants.
                    pair = open_ctx.pop(name, None)
                    ctx = pair[0] if isinstance(pair, tuple) else pair
                    try:
                        if ctx is not None:
                            ctx.close()
                        log.info("[%s] closed the WhatsApp browser after %d checks — it reopens on "
                                 "the next number (W131c)", name, _recycle_every)
                    except Exception as e:                        # noqa: BLE001
                        log.warning("[%s] could not close the WhatsApp browser: %s", name, e)
                if rl is not None:
                    try:
                        # `open_ctx` holds the (context, page) PAIR that `_ensure_session`
                        # stored — store both, or the next check gets a context where it
                        # expects a page.
                        open_ctx[name] = rl.recycle(f"{name}: {_recycle_every} numbers checked")
                        log.info("[%s] recycled the WhatsApp browser after %d checks (W131)",
                                 name, _recycle_every)
                    except Exception as e:                        # noqa: BLE001
                        log.warning("[%s] could not recycle the WhatsApp browser: %s", name, e)
                        open_ctx.pop(name, None)
            # Bare digits were only ever for the send URL; everything persisted or reported
            # carries the '+' (directive 2026-08-23). plus() is idempotent. The cloud path
            # (job_id=None) never touches set_wa_verify - agent.py writes the callback's
            # number straight into whatsapp_number - so it has to be +'d here, not in store.
            e164 = plus(num)
            if job_id is not None:
                # Per-number verdict; the place-level wa_verified / whatsapp_number are
                # re-derived from every verdict so far (any yes → yes, all no → no).
                store.record_wa_check(job_id, pk, e164, source, status, name)
            on_progress(pk, status, e164, source)
            # W207: with N in-app lookups in flight the account's delay runs once per N verdicts (between
            # batches), never between the lookups of one batch; a send-URL check always waits.
            _conc = wa_inapp_concurrency()
            if last_inapp[0] and _conc > 1:
                batch_i[0] += 1
                if batch_i[0] % _conc:
                    continue
            else:
                batch_i[0] = 0
            lo, hi = wa_delay_range()
            time.sleep(random.uniform(lo, hi))
            # W216 (CRM T1580): long random pauses + passive chat browsing per session
            _pz = _wb.PACER.after_check(name, page, should_stop, n=_conc if last_inapp[0] and _conc > 1 else 1)
            if _pz and job_id is not None:
                store.log(job_id, "whatsapp", f"{name}: {'long pause' if _pz == 'pause' else 'browsed chats'} "
                          "(human-like pacing, W216)", "info")
        else:
            pos[0] = 0                           # W195: ran dry — nothing to hand back
        if feed is not None and pos[0] > 0:
            # W195: this session stopped early (account unusable / capped / stop) — hand the numbers
            # it took but never checked back to the shared queue for the other sessions.
            rest = targets[pos[0] - 1:]
            if rest:
                feed.put_back([{**r0, "number": plus(n0), "source": s0} for r0, n0, s0 in rest])
                log.info("[%s] handed %d unchecked number(s) back to the job's queue (W195)",
                         account or "wa", len(rest))
        # W143: the per-account re-sync ladder. Runs while the driver is still up so episode 3 can
        # relaunch the profile right here and wait one long sync out.
        counts["needs_relink"] = 0
        counts["sync_stuck"] = 0                                  # W171
        blocked = False
        if sync_benched and counts["yes"] + counts["no"] == 0:
            for name in sorted(sync_benched):
                ep = _RESYNC_EPISODES.get(name, 0) + 1
                _RESYNC_EPISODES[name] = ep
                first = _RESYNC_FIRST_AT.setdefault(name, time.time())
                step = resync_step(ep)
                if step == "recover" and pw is not None:
                    if _resync_recover(name, ep):
                        continue                  # synced — the lane goes straight on, no park
                    blocked = True
                elif step == "relink":
                    mins = int((time.time() - first) / 60)
                    # W171 (MI 2026-10-07 15:24, Maps at 84-87 % RAM): four zero-verdict slices are a
                    # load / Chrome symptom, not proof the phone unlinked — the owner was told to press
                    # Start session and found it already linked. Probe first; only a rendered
                    # link-device screen flags `needs_relink`, anything else benches `sync_stuck`.
                    _close_account(name)
                    proof = _relink_probe(name)
                    if proof == "logged_out":
                        msg = (f"WhatsApp [{name}] needs a fresh QR relink — the phone removed this device: "
                               f"WhatsApp Web showed its link-device screen after {ep} zero-verdict episodes "
                               f"({mins} min); scan a QR via Start session")
                        log.error("%s", msg)
                        if job_id is not None:
                            store.log(job_id, "whatsapp", msg, "error")
                        try:
                            store.set_wa_needs_relink(name, True)
                        except Exception:                         # noqa: BLE001 — db busy: the next slice retries
                            log.warning("[%s] could not flag needs_relink (db busy)", name)
                        counts["needs_relink"] += 1
                    else:
                        msg = (f"WhatsApp [{name}] is linked but WhatsApp Web on this machine is stuck syncing "
                               f"({ep} episodes, {mins} min) — benched here, retrying every 5 min; no QR needed")
                        log.info("%s (probe: %s)", msg, proof)
                        if job_id is not None:
                            store.log(job_id, "whatsapp", msg, "info")
                        try:
                            store.set_wa_sync_stuck(name, True)
                        except Exception:                         # noqa: BLE001 — db busy: the next slice retries
                            log.warning("[%s] could not bench sync_stuck (db busy)", name)
                        counts["sync_stuck"] += 1
                    resync_reset(name)
                else:
                    log.warning("[%s] re-sync episode %d with no verdict — the lane parks; episode %d = browser "
                                "recovery, %d = needs relink (W143)", name, ep,
                                WA_RESYNC_RECOVERY_EPISODE, WA_RESYNC_RELINK_EPISODE)
                    blocked = True
        counts["sync_blocked"] = blocked
        clean_end = True
    finally:
        keep = session is not None and clean_end
        if keep:
            try:
                keep = not should_stop()
            except Exception:                                     # noqa: BLE001
                keep = False
        if keep:
            # W196: leave the healthy browsers open for the lane's next batch; an account that could
            # not render / was benched / is paused is closed so its next use is a clean boot.
            for _n in [n for n in list(open_ctx) if n in unavailable or n in sync_benched or n in _PAUSED]:
                _close_account(_n)
                relaunchers.pop(_n, None)
            if not open_ctx and pw is not None:
                try:
                    pw.stop()
                except Exception:                                 # noqa: BLE001
                    pass
                pw = None
            session.pw = pw
            log.info("[%s] keeping %d WhatsApp browser(s) open for the next batch (W196)",
                     account or "wa", len(open_ctx))
        for pw_ctx, _ in ([] if keep else open_ctx.values()):
            try:
                pw_ctx.close()
            except Exception:  # noqa: BLE001
                pass
        if not keep and session is not None:
            session.open_ctx.clear()
            session.relaunchers.clear()
            session.pw = None
            session.owner = None
        if pw is not None and not keep:
            # W102: `stop()` must not be allowed to raise — Playwright marks the session
            # as exited BEFORE it closes the event loop, so an exception here leaves the
            # loop's descriptors open for good and hides the error that ended the slice.
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                log.warning("[%s] Playwright did not stop cleanly", account or "wa", exc_info=True)
        from webscraper.fdcount import fd_status
        log.info("[%s] verify slice done: %d checked, %s", account or "wa", counts["checked"], fd_status())
    # W137: `sync_blocked` (set above, W143 ladder) tells the lane NOTHING was decided because
    # WhatsApp Web never left its sync splash — it parks instead of asking again right away.
    return counts


_BROWSER_MARK = ".wa-browser"            # inside a profile dir: "chrome" | "chromium"
_BROWSER_PREF = ".wa-browser-default"    # inside wa_profiles_dir: the machine-wide preference
_BROWSER_FELL_BACK: dict[str, str] = {}  # W93: account -> browser that rendered when the marked one did not


def _chrome_installed() -> bool:
    try:
        from webscraper.healthcheck import chrome_path
        return bool(chrome_path())
    except Exception:                                             # noqa: BLE001
        return False


def _read_mark(path) -> str | None:
    try:
        v = path.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return v if v in ("chrome", "chromium") else None


def browser_for(name: str | None = None) -> str:
    """W93: which binary opens a WhatsApp profile — "chrome" (installed) or "chromium" (bundled).

    W90 made every launch use the installed Chrome; W91 let a LOGIN fall back to the bundled
    Chromium when Chrome never rendered. Together they linked the Mac's three accounts with
    Chromium and then opened the same profiles with Chrome for the job's checks — which never
    rendered there, so all three were marked "logged out" inside one job (#30, 2026-09-09).
    The browser that linked a profile is now written into it and wins for every later open;
    a machine whose Chrome failed once prefers Chromium for new logins too. Order: an
    in-run fallback, the profile's marker, the machine preference, installed Chrome, Chromium.
    """
    if name and name in _BROWSER_FELL_BACK:
        return _BROWSER_FELL_BACK[name]
    chrome = _chrome_installed()
    if name:
        m = _read_mark(settings.wa_profiles_dir / name / _BROWSER_MARK)
        if m:
            return m if (m == "chromium" or chrome) else "chromium"
    m = _read_mark(settings.wa_profiles_dir / _BROWSER_PREF)
    if m:
        return m if (m == "chromium" or chrome) else "chromium"
    return "chrome" if chrome else "chromium"


def other_browser(browser: str) -> str | None:
    """The alternative binary to try, or None when there is none on this machine."""
    if browser == "chrome":
        return "chromium"
    return "chrome" if _chrome_installed() else None


def remember_browser(name: str, browser: str, *, machine: bool = False) -> None:
    """Write the marker that `browser_for` reads. `machine=True` also sets the preference
    for new profiles (a fallback proved the other binary does not render here)."""
    try:
        (profile_dir(name) / _BROWSER_MARK).write_text(browser, encoding="utf-8")
    except OSError:
        log.debug("[%s] could not write the browser marker", name, exc_info=True)
    if machine:
        try:
            settings.wa_profiles_dir.mkdir(parents=True, exist_ok=True)
            (settings.wa_profiles_dir / _BROWSER_PREF).write_text(browser, encoding="utf-8")
        except OSError:
            log.debug("could not write the machine browser preference", exc_info=True)


def _channel_of(browser: str) -> dict[str, Any]:
    return {"channel": "chrome"} if browser == "chrome" else {}


def _chrome_channel(name: str | None = None) -> dict[str, Any]:
    """Playwright channel kwargs for `browser_for(name)` (W90 kept every launch on one binary;
    W93 makes that binary the one that linked the profile)."""
    return _channel_of(browser_for(name))


#: W131: recycle an account's WhatsApp Chrome after this many checks (0 = never). Each check is
#: a full navigation and the tab's DOM/compositor memory only comes back when the context is
#: closed — the same finding as W120 for Maps. 150 keeps the re-sync cost (a few seconds every
#: ~15 min of checking) far below the memory it reclaims.
def wa_relaunch_every() -> int:
    """W131 / T793: `WA_RELAUNCH__<DEVICE>` (CRM setting `wa_relaunch__<device>`, refreshed live)
    beats `WA_RELAUNCH_EVERY_NUMBERS` in .env, which beats the 150 default. 0 = never recycle."""
    import os
    try:
        from webscraper.agent import DEVICE_NAME
    except Exception:                                             # noqa: BLE001
        DEVICE_NAME = ""
    raw = (os.getenv(f"WA_RELAUNCH__{DEVICE_NAME.upper()}") if DEVICE_NAME else None) \
        or os.getenv("WA_RELAUNCH_EVERY_NUMBERS") or "150"
    try:
        return max(0, int(str(raw).strip()))
    except ValueError:
        return 150


def wa_delay_range() -> tuple[float, float]:
    """W89 (CRM T521): the random pause between two numbers on one session, in seconds.

    Per machine from the CRM Systems card (lead_gen_settings `wa_delay__<device>`, pushed
    as env WA_DELAY__<DEVICE>, value "<min>-<max>" e.g. "1.5-4"), or WA_DELAY in .env;
    else the WA_VERIFY_DELAY_MIN/MAX settings (default 1.5-4 since 1.6.4, was 3-8).
    Read at call time on purpose: the agent pushes cloud config into os.environ AFTER
    `settings` was built, so a dataclass default would never see it. Floor 0.5 s and
    a non-inverted range, whatever the value says.
    """
    import os
    try:
        from webscraper.agent import DEVICE_NAME
    except Exception:                                             # noqa: BLE001
        DEVICE_NAME = ""
    raw = (os.getenv(f"WA_DELAY__{DEVICE_NAME.upper()}") if DEVICE_NAME else None) or os.getenv("WA_DELAY")
    lo, hi = settings.wa_delay_min, settings.wa_delay_max
    if raw:
        parts = [x.strip() for x in str(raw).replace("–", "-").split("-") if x.strip()]
        try:
            if len(parts) == 2:
                lo, hi = float(parts[0]), float(parts[1])
            elif len(parts) == 1:
                lo = hi = float(parts[0])
        except ValueError:
            pass
    lo = max(0.5, lo)
    hi = max(lo, hi)
    return lo, hi


def wa_window_mode() -> str:
    """W86 (CRM T521): how the verify session's Chrome runs on THIS machine.

    visible  — a normal window (W65 default: a quietly unlinked session is at least seen)
    hidden   — a real headed Chrome parked far off-screen: invisible to the user, identical
               to Meta. Probed 2026-09-09 on the PC's spare1 profile: chat list in 6 s.
    headless — real Chrome `--headless=new` (NOT headless Chromium, which WhatsApp Web
               refuses to render on these profiles — the W65 lesson): chat list in 5 s.
    Set per machine on the CRM Systems card (lead_gen_settings `wa_window__<device>`,
    pushed as env WA_WINDOW__<DEVICE>), or WA_WINDOW in .env as a local override.
    """
    import os
    try:
        from webscraper.agent import DEVICE_NAME
    except Exception:                                             # noqa: BLE001
        DEVICE_NAME = ""
    raw = (os.getenv(f"WA_WINDOW__{DEVICE_NAME.upper()}") if DEVICE_NAME else None) \
        or os.getenv("WA_WINDOW") or "visible"
    raw = str(raw).strip().lower()
    return raw if raw in ("visible", "hidden", "headless") else "visible"


_WINDOW_FELL_BACK: set[str] = set()


def lowmem_hidden_pct() -> float:
    """W169: used-RAM % at which a `visible` WhatsApp window opens `hidden` instead; 0 = never."""
    try:
        return max(0.0, float((os.getenv("WA_LOWMEM_HIDDEN_PCT") or "85").strip()))
    except ValueError:
        return 85.0


def pick_window_mode(configured: str, used_pct: float | None, threshold: float) -> str:
    """Pure: `visible` becomes `hidden` at/above the threshold (a parked + minimised window
    skips compositing and lets Chrome drop its tile memory). `hidden` / `headless` stay as
    configured; headless Chromium never rendered WhatsApp Web (W65/W88), so never promote to it."""
    if configured != "visible" or used_pct is None or threshold <= 0 or used_pct < threshold:
        return configured
    return "hidden"


def window_mode_under_pressure(configured: str, name: str | None = None) -> str:
    if configured != "visible":
        return configured
    try:
        from webscraper import healthcheck
        used = healthcheck._memory().get("used_pct")
    except Exception:                                             # noqa: BLE001
        return configured
    mode = pick_window_mode(configured, used, lowmem_hidden_pct())
    if mode != configured:
        log.info("[%s] RAM %.0f%% used — WhatsApp window opens hidden instead of visible (W169)", name, used)
    return mode


def _launch_kwargs(mode: str, name: str | None = None) -> dict[str, Any]:
    """Playwright launch options for a mode. Hidden/headless use the installed Chrome —
    that is what made both render where headless Chromium never did. `name` picks the
    profile's own browser (W93)."""
    # W169: + the shared Chrome RAM diet (`chrome_args.lean_args("wa")`, 512 MB V8 heap).
    base = merge_args(["--disable-blink-features=AutomationControlled", *RESTORE_BUBBLE_ARGS], lean_args("wa"))
    ch = _chrome_channel(name)
    if mode == "headless" and not ch:
        # Bundled Chromium never renders WhatsApp Web headless (W65): without an installed
        # Chrome, "headless" degrades to hidden, which at least keeps working.
        # W116 (CRM T648): `ch` is empty when the PROFILE is pinned to the bundled Chromium (W93
        # marker / machine preference), not only when Chrome is missing — 5 - MI has Chrome and
        # still logged "no installed Chrome". Say which one it is.
        log.warning("%s — WhatsApp 'headless' runs as 'hidden' here",
                    "profile %r is pinned to the bundled Chromium" % name if _chrome_installed() else "no installed Chrome")
        mode = "hidden"
    if mode == "hidden":
        return {"headless": False, **ch,
                "args": base + ["--window-position=-32000,-32000", "--window-size=1100,820"]}
    if mode == "headless":
        return {"headless": False, **ch, "args": base + ["--headless=new"]}
    # W116: a visible window must not inherit the off-screen spot a hidden run left in the profile.
    return {"headless": False, **ch, "args": base + ON_SCREEN_ARGS}


#: W116 (CRM T648): explicit on-screen bounds for every visible WhatsApp window (login + visible mode).
ON_SCREEN_ARGS = ["--window-position=60,40", "--window-size=1180,900"]


def _ensure_session(pw, open_ctx: dict[str, Any],
                    relaunchers: dict[str, Relauncher] | None, name: str,
                    headless: bool | None = None) -> Page | None:
    """Return a live, logged-in page for `name`, launching its profile once. None if logged out.

    The launch closure is handed to a Relauncher so a later crash can rebuild *exactly*
    this context - same persistent profile dir, same headless flag - without the caller
    needing to know how the browser was built. One Relauncher per account: a flaky account
    must not spend the relaunch budget of the others.
    """
    if _wa_off():                                                 # W184: covers the Relauncher recovery path too
        raise WaOff("WhatsApp is switched off on this machine (wa_off, W184)")
    if name in open_ctx:
        return open_ctx[name][1]

    # W68: someone is linking this account right now. Opening the same persistent profile
    # from here would either fail on its lock or fight the window they are scanning.
    if login_in_progress(name):
        raise WaNotLoggedIn(f"[{name}] a WhatsApp login is open on this machine — waiting for it")

    def _open() -> tuple[Any, Page]:
        mark_profile_clean(profile_dir(name))
        # W65 (user directive 2026-09-08) made the window always visible; W86 (T521) makes
        # that the per-machine DEFAULT and adds hidden / headless (real Chrome) — a mode
        # that failed to render once on this account falls back to visible for the run.
        mode = "visible" if name in _WINDOW_FELL_BACK else wa_window_mode()
        mode = window_mode_under_pressure(mode, name)                 # W169
        if mode != "visible":
            log.info("[%s] WhatsApp window mode: %s", name, mode)
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir(name)),
            locale="en", viewport={"width": 1100, "height": 820},
            **_launch_kwargs(mode, name))
        _br._cap(profile_dir(name), "WhatsApp")                   # W183: Job Object RAM cap (win32 only)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:                                                  # W197: say it the moment it happens
                page.on("crash", lambda _p: log.warning(
                    "[%s] WhatsApp tab crashed (out of memory?) — renderer died, JS heap cap %d MB (W197)",
                    name, lean_heap_mb("wa")))
            except Exception:                                     # noqa: BLE001
                pass
            if mode == "hidden":
                # Off-screen is honoured (probe: bounds stay at -32000), but the window
                # still has a taskbar entry; minimising it too keeps it out of Alt-Tab.
                # Best effort — a failure here must never cost the session.
                try:
                    cdp = ctx.new_cdp_session(page)
                    wid = cdp.send("Browser.getWindowForTarget")["windowId"]
                    cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})
                except Exception:                                 # noqa: BLE001
                    log.debug("[%s] could not minimise the hidden window", name, exc_info=True)
            # W60: retry the first navigation instead of letting one slow load end the lane.
            # `Page.goto: Timeout 60000ms exceeded` was the recorded end reason on six jobs
            # (#5797 stopped at 109 of 497 numbers, #5798 at 54 of 272), and the run reported
            # itself "done" over the top of it. WhatsApp Web is a heavy first paint on a cold
            # profile, so the timeout is generous and `domcontentloaded` is enough — the
            # login probe below waits for what actually matters.
            last: Exception | None = None
            for attempt in range(3):
                try:
                    page.goto("https://web.whatsapp.com/", timeout=90_000,
                              wait_until="domcontentloaded")
                    last = None
                    break
                except Exception as e:                            # noqa: BLE001
                    last = e
                    log.warning("[%s] WhatsApp Web did not load (attempt %d/3): %s",
                                name, attempt + 1, str(e).splitlines()[0])
                    time.sleep(3 * (attempt + 1))
            if last is not None:
                raise last
            state = wait_boot(page, name, blank_ms=40_000)
            _ka = wa_sync_keepalive_sec() if wa_inapp_enabled() else 0.0   # MAC-first rollout
            if state == "syncing" and _ka > 0:
                # W205 (CRM T1472): the W204 keep-alive lived in the per-number loop, but a sync-out
                # happens HERE at boot first — the session raised, closed Chrome and the next job
                # restarted the sync, so the keep-alive never ran. Keep the page open and let it finish.
                log.info("[%s] still syncing at boot — keeping it open, waiting up to %ds more (W204/W205)",
                         name, int(_ka))
                state = wait_boot(page, name, blank_ms=1000, sync_max_sec=_ka)
            if state == "chat" and _ka > 0:
                wait_sync_banner(page, name, _ka)                 # W205: sync once, then check
            if state == "syncing":
                # W94: linked, still downloading messages. Not this run's problem — skip the
                # account without touching its flag; the sync finishes in a later open.
                ctx.close()
                err = WaUnavailable(f"[{name}] WhatsApp Web is still downloading messages after "
                                    f"{int(_SYNC_MAX_OVERRIDE.get(name) or wa_sync_max_sec())}s — skipped this run (still linked)")
                err.syncing = True                                 # W143: counts as a re-sync episode
                raise err
            if state != "chat":
                qr_shown = state == "qr"
                if not qr_shown:
                    # Nothing rendered — the client, never the link.
                    # W86: a hidden / headless launch that shows NEITHER the chat list nor
                    # the QR is the mode failing: fall back to a visible window for this
                    # account for the rest of the run.
                    if mode != "visible":
                        _WINDOW_FELL_BACK.add(name)
                        log.warning("[%s] WhatsApp Web did not render in %s mode — retrying with a visible window", name, mode)
                        ctx.close()
                        return _open()
                    # W93: a visible window that still shows nothing is the BROWSER failing
                    # (the Mac's installed Chrome sits on the splash forever). Try the
                    # other binary once for this account, then skip it for the run — it
                    # stays linked and is never disabled for this.
                    cur = browser_for(name)
                    alt = other_browser(cur)
                    if alt and name not in _BROWSER_FELL_BACK:
                        _BROWSER_FELL_BACK[name] = alt
                        log.warning("[%s] WhatsApp Web did not render with %s — retrying with %s",
                                    name, _browser_label(cur), _browser_label(alt))
                        ctx.close()
                        return _open()
                    ctx.close()
                    raise WaUnavailable(f"[{name}] WhatsApp Web did not render with any browser on this machine — skipped this run (still linked)")
                # Raised, not returned: a relaunch happens deep inside `_check`, and this is
                # its only way to report "profile came back unlinked" through Relauncher.open().
                Store().set_wa_status(name, "logged_out")      # W64
                raise WaNotLoggedIn(f"[{name}] profile has no live WhatsApp Web session")
            if name in _BROWSER_FELL_BACK:
                # The other binary painted it: make that the profile's browser from now on,
                # and the machine's default for new links.
                remember_browser(name, _BROWSER_FELL_BACK[name], machine=True)
            Store().set_wa_status(name, "logged_in")           # W64
            return ctx, page
        except BaseException:
            # T336: `ctx` is a real Chrome process the moment launch_persistent_context
            # returns. Before this, a goto that threw (offline, DNS hiccup, WA down) skipped
            # straight past `ctx.close()` and left the window sitting at about:blank forever
            # — the reported "opened a lot, lagged my Mac". Any failure here closes it.
            ctx.close()
            raise

    rl = Relauncher(_open, profile_dir=profile_dir(name), on_restart=lambda where, n: log.warning(
        "[%s] WhatsApp browser died during %s - relaunching from %s (%d/%d)",
        name, where, profile_dir(name), n, MAX_RELAUNCH))
    try:
        ctx, page = rl.open()
    except WaNotLoggedIn:
        return None
    if relaunchers is not None:
        relaunchers[name] = rl
    open_ctx[name] = (ctx, page)
    return page
