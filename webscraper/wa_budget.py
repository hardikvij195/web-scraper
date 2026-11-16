"""W215 (CRM T1557): WhatsApp per-NUMBER check budget + cooldown.

Owner rule 2026-11-09: "do 1k checks on poco biz, iphone, realme papa, realme biz and mi and take a
cooldown for 2 hrs and then resume". The night of 11-08/09 all five numbers were logged out by
WhatsApp after 1.3k-4k checks each. The SAME number is linked on several machines (MAC + DELL + PC),
so the budget is counted per NUMBER (the 10-digit suffix of the account name, e.g.
`poco_biz_9315646352`) in the CRM (`wa_number_take` RPC through the `lead-finder-agent` Edge
Function, action `wa_budget`), reserved in small blocks (`RESERVE`) to keep RPC traffic low.

When the CRM refuses, that account leaves the rotation until `cooldown_until` (the lane drops it
from its session list, its Chrome closes, the other numbers carry on) and comes back by itself.
CRM unreachable -> a local per-number counter enforces the same cap (fail-safe).

Settings (lead_gen_settings -> env, live-refreshed): WA_NUMBER_CAP (default 1000; 0 = off),
WA_NUMBER_COOLDOWN_MIN (default 120), WA_NUMBER_CAP_NUMBERS (comma list of 10-digit numbers, or
`all`; default `all`).

W216 (CRM T1580, OnePlus 9773603818 banned 2026-11-16) — the CRM RPC also refuses with a `reason`:
`blocked` (WA_NUMBER_BLOCKLIST, never used / relinked), `logout_rest` (a machine saw WhatsApp log the
number out -> `report_logout` -> every machine leaves it alone WA_NUMBER_LOGOUT_REST_H, default 36 h),
`held` (another machine holds the number's lease, WA_NUMBER_LEASE_MIN 20), `daily_cap`
(WA_NUMBER_DAILY_CAP 1500 per IST day, all machines) and `cooldown` (the 1k / 2 h cap). Every refusal =
out of the rotation until `cooldown_until`. `Pacer` = per-session long pauses (WA_LONG_PAUSE_EVERY
"40-80" checks, WA_LONG_PAUSE_MIN "2-6" minutes) + passive chat-list activity every 30-60 min
(WA_IDLE_ACTIVITY, default on; never types or sends).
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

#: Owner 2026-11-09 (after OnePlus 9773603818 was logged out too): every number is capped by default.
DEFAULT_NUMBERS = "all"
#: W216: banned by WhatsApp 2026-11-16 — never used or relinked again.
DEFAULT_BLOCKLIST = "9773603818"
RESERVE = 10                     #: checks reserved per CRM call
FOREVER = 3650 * 86400.0
IST = timezone(timedelta(hours=5, minutes=30))
_NUM_RE = re.compile(r"(\d{10})$")
#: CRM refusal reasons that hold whatever WA_NUMBER_CAP / _CAP_NUMBERS say.
_HARD = ("logout_rest", "held", "daily_cap")


def account_number(name: str | None) -> str | None:
    """`poco_biz_9315646352` -> `9315646352`; no 10-digit suffix -> None (never capped)."""
    if not name:
        return None
    m = _NUM_RE.search(str(name).strip())
    return m.group(1) if m else None


def _int_env(key: str, default: int) -> int:
    try:
        return int(float(str(os.getenv(key, "")).strip()))
    except (TypeError, ValueError):
        return default


def _numbers(raw: str) -> set[str]:
    return {d[-10:] for d in ("".join(ch for ch in p if ch.isdigit()) for p in raw.split(",")) if len(d) >= 10}


def number_cap() -> int:
    return _int_env("WA_NUMBER_CAP", 1000)


def cooldown_sec() -> float:
    return max(1, _int_env("WA_NUMBER_COOLDOWN_MIN", 120)) * 60.0


def logout_rest_sec() -> float:
    return max(0, _int_env("WA_NUMBER_LOGOUT_REST_H", 36)) * 3600.0


def applies(number: str | None) -> bool:
    if not number or number_cap() <= 0:
        return False
    raw = (os.getenv("WA_NUMBER_CAP_NUMBERS") or DEFAULT_NUMBERS).strip().lower()
    if raw in ("all", "*"):
        return True
    return number in _numbers(raw)


def is_blocked(name_or_number: str | None) -> bool:
    """W216: a number on WA_NUMBER_BLOCKLIST (default the banned OnePlus) is never checked or relinked."""
    num = account_number(name_or_number)
    if not num:
        return False
    raw = os.getenv("WA_NUMBER_BLOCKLIST")
    return num in _numbers(DEFAULT_BLOCKLIST if raw is None else raw)


def _range_env(key: str, default: tuple[float, float]) -> tuple[float, float]:
    """`"40-80"` -> (40, 80); `"0"` -> (0, 0) = off; blank / unreadable -> default."""
    raw = str(os.getenv(key, "") or "").replace("–", "-").strip()
    if not raw:
        return default
    try:
        parts = [float(x) for x in raw.split("-") if x.strip()]
    except ValueError:
        return default
    if not parts:
        return default
    return (min(parts[0], parts[-1]), max(parts[0], parts[-1]))


def _parse_ts(v: Any) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Budget:
    """Thread-safe per-number budget. `remote(number, n)` returns the RPC answer
    {allowed:int, cooldown_until:iso|None, reason?} or raises / returns None when the CRM is unreachable."""

    def __init__(self, remote: Callable[[str, int], dict | None] | None = None,
                 now: Callable[[], float] = time.time, state_path: Path | None = None):
        self.remote = remote
        self.logout_remote: Callable[[str], dict | None] | None = None
        self.now = now
        self.state_path = state_path
        self._lock = threading.Lock()
        self._left: dict[str, int] = {}          # number -> reserved checks not yet used
        self._cool: dict[str, float] = {}        # number -> cooldown end (epoch)
        self._reason: dict[str, str] = {}        # W216: number -> why it is out (CRM reason)
        self._local: dict[str, int] = {}         # number -> checks in the current local window
        self._announced: set[str] = set()        # numbers whose cooldown start was reported
        self._load()

    # -- local fail-safe state ---------------------------------------------------------------
    def _load(self) -> None:
        if not self.state_path:
            return
        try:
            d = json.loads(self.state_path.read_text("utf-8"))
            self._local = {str(k): int(v) for k, v in (d.get("local") or {}).items()}
            self._cool = {str(k): float(v) for k, v in (d.get("cool") or {}).items() if float(v) > self.now()}
            self._reason = {str(k): str(v) for k, v in (d.get("reason") or {}).items() if str(k) in self._cool}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"local": self._local, "cool": self._cool,
                                                   "reason": self._reason}), "utf-8")
        except OSError:
            pass

    # -- queries -----------------------------------------------------------------------------
    def cooling_until(self, name: str) -> float | None:
        """Cooldown end for `name`'s number, or None when it may check."""
        num = account_number(name)
        if not num:
            return None
        if is_blocked(num):
            return self.now() + FOREVER
        if not applies(num) and self._reason.get(num) not in _HARD:
            return None
        with self._lock:
            until = self._cool.get(num)
            return until if until and until > self.now() else None

    def cooling_names(self, names) -> set[str]:
        return {n for n in names if self.cooling_until(n)}

    def resting_until(self, name: str) -> float | None:
        """W216: end of a post-logout rest (or a block) — no auto relink / re-probe until then."""
        num = account_number(name)
        if not num:
            return None
        if is_blocked(num):
            return self.now() + FOREVER
        with self._lock:
            until = self._cool.get(num)
            ok = until and until > self.now() and self._reason.get(num) == "logout_rest"
            return until if ok else None

    def reason_text(self, name: str, until: float | None = None) -> str:
        num = account_number(name) or ""
        if is_blocked(num):
            return "BLOCKED (banned by WhatsApp) — never used again"
        r = self._reason.get(num, "cooldown")
        u = fmt_ist(until if until is not None else self._cool.get(num))
        if r == "logout_rest":
            return f"resting after WhatsApp logout until {u}"
        if r == "held":
            return f"in use on another machine (one machine per number) — retry after {u}"
        if r == "daily_cap":
            return f"daily cap reached ({_int_env('WA_NUMBER_DAILY_CAP', 1500)}/day) — resumes {u}"
        return f"{number_cap()} checks reached — cooling down until {u}"

    def status_lines(self, names) -> list[str]:
        """W216: one line per account that is out of the rotation, for the wa_session self-check."""
        return [f"{n}: {self.reason_text(n)}" for n in names if self.cooling_until(n)]

    def report_logout(self, name: str) -> float | None:
        """W216: WhatsApp logged this number out (ban warning). Rest it here at once and tell the CRM so
        every other machine rests it too. Never raises."""
        num = account_number(name)
        rest = logout_rest_sec()
        if not num or rest <= 0:
            return None
        ans = None
        if self.logout_remote is not None:
            try:
                ans = self.logout_remote(num)
            except Exception as e:                                # noqa: BLE001
                log.warning("WhatsApp logout rest: CRM unreachable (%s) — resting %s on this machine only", e, num)
        cu = _parse_ts(ans.get("rest_until")) if isinstance(ans, dict) else None
        with self._lock:
            self._cool[num] = max(cu or 0.0, self.now() + rest, self._cool.get(num) or 0.0)
            self._reason[num] = "logout_rest"
            self._left[num] = 0
            self._announced.add(num)
            self._save()
            until = self._cool[num]
        log.warning("[%s] WhatsApp logged this number out — resting it on every machine until %s (W216)",
                    name, fmt_ist(until))
        return until

    # -- the gate ----------------------------------------------------------------------------
    def take(self, name: str) -> tuple[bool, float | None, str | None]:
        """One check on `name`. Returns (allowed, cooldown_until, event); event is "start" the
        first time a number's cooldown is seen, "end" when a finished cooldown is lifted."""
        num = account_number(name)
        if num and is_blocked(num):
            with self._lock:
                ev = None if num in self._announced else "start"
                self._announced.add(num)
            return False, self.now() + FOREVER, ev
        # W216: rest / lease / daily cap are CRM-side for every number, so ask even when the 1k cap is off
        if not num or (not applies(num) and self.remote is None):
            return True, None, None
        with self._lock:
            event = None
            t = self.now()
            until = self._cool.get(num)
            if until:
                if until > t:
                    ev = None if num in self._announced else "start"
                    self._announced.add(num)
                    return False, until, ev
                self._cool.pop(num, None)                       # cooldown over -> resume
                self._reason.pop(num, None)
                self._announced.discard(num)
                self._local[num] = 0
                self._save()
                event = "end"
            if self._left.get(num, 0) > 0:
                self._left[num] -= 1
                self._local[num] = self._local.get(num, 0) + 1
                return True, None, event
            ans = None
            if self.remote is not None:
                try:
                    ans = self.remote(num, RESERVE)
                except Exception as e:                            # noqa: BLE001
                    log.warning("WhatsApp number budget: CRM unreachable (%s) — local counter", e)
                    ans = None
            if isinstance(ans, dict) and "allowed" in ans:
                allowed = max(0, int(ans.get("allowed") or 0))
                cu = _parse_ts(ans.get("cooldown_until"))
                if allowed <= 0:
                    self._reason[num] = str(ans.get("reason") or "cooldown")
                    self._cool[num] = cu if cu and cu > t else t + cooldown_sec()
                    self._left[num] = 0
                    self._local[num] = 0
                    self._announced.add(num)
                    self._save()
                    return False, self._cool[num], "start"
                self._left[num] = allowed - 1
                self._local[num] = self._local.get(num, 0) + 1
                return True, None, event
            # fail-safe: the CRM did not answer — enforce the cap on this machine's own count
            if not applies(num):
                return True, None, event
            if self._local.get(num, 0) >= number_cap():
                self._cool[num] = t + cooldown_sec()
                self._reason[num] = "cooldown"
                self._local[num] = 0
                self._announced.add(num)
                self._save()
                return False, self._cool[num], "start"
            self._local[num] = self._local.get(num, 0) + 1
            if self._local[num] % 50 == 0:
                self._save()
            return True, None, event


def _default_state() -> Path:
    try:
        from webscraper.config import settings
        return Path(settings.wa_profiles_dir).parent / "wa_number_budget.json"
    except Exception:                                             # noqa: BLE001
        return Path("data") / "wa_number_budget.json"


BUDGET = Budget(state_path=_default_state())


def set_remote(fn: Callable[[str, int], dict | None] | None,
               logout_fn: Callable[[str], dict | None] | None = None) -> None:
    """The agent wires the CRM calls in at start (`CrmCloud.wa_budget` / `wa_logout`); CLI runs stay local."""
    BUDGET.remote = fn
    BUDGET.logout_remote = logout_fn


def fmt_until(until: float | None) -> str:
    return datetime.fromtimestamp(until).strftime("%H:%M") if until else "?"


def fmt_ist(until: float | None) -> str:
    return datetime.fromtimestamp(until, IST).strftime("%d %b %H:%M IST") if until else "?"


class Pacer:
    """W216: human-like pacing per WhatsApp session (account). `after_check` runs after the per-check
    delay: every WA_LONG_PAUSE_EVERY ("40-80", random) checks it sleeps WA_LONG_PAUSE_MIN ("2-6", random)
    minutes, and every 30-60 min (random) it opens 1-3 existing chats from the chat list, scrolls, stays
    10-40 s and goes back (WA_IDLE_ACTIVITY, default on). Never types or sends. Any error = skip."""

    def __init__(self, now: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.now = now
        self.sleep = sleep
        self._n: dict[str, int] = {}
        self._next_pause: dict[str, int] = {}
        self._next_idle: dict[str, float] = {}

    @staticmethod
    def _due_pause() -> int:
        lo, hi = _range_env("WA_LONG_PAUSE_EVERY", (40, 80))
        return 0 if hi <= 0 else random.randint(max(1, int(lo)), max(1, int(hi)))

    def _wait(self, sec: float, should_stop: Callable[[], bool] | None) -> None:
        end = self.now() + sec
        while self.now() < end:
            if should_stop is not None and should_stop():
                return
            self.sleep(min(5.0, max(0.0, end - self.now())))

    def after_check(self, name: str, page: Any = None, should_stop: Callable[[], bool] | None = None,
                    n: int = 1) -> str | None:
        """Returns "pause" / "idle" when it did something (for the job log), else None."""
        did = None
        try:
            self._n[name] = self._n.get(name, 0) + max(1, int(n))
            if name not in self._next_pause:
                self._next_pause[name] = self._due_pause()
            due = self._next_pause[name]
            if due > 0 and self._n[name] >= due:
                self._n[name] = 0
                self._next_pause[name] = self._due_pause()
                lo, hi = _range_env("WA_LONG_PAUSE_MIN", (2, 6))
                if hi > 0:
                    sec = random.uniform(lo, hi) * 60.0
                    log.info("[%s] long pause %.1f min (W216 pacing)", name, sec / 60)
                    self._wait(sec, should_stop)
                    did = "pause"
            idle_on = str(os.getenv("WA_IDLE_ACTIVITY", "1")).strip().lower() not in ("0", "false", "off", "no")
            if page is not None and idle_on and not (should_stop is not None and should_stop()):
                t = self.now()
                nxt = self._next_idle.setdefault(name, t + random.uniform(30, 60) * 60)
                if t >= nxt:
                    self._next_idle[name] = t + random.uniform(30, 60) * 60
                    if idle_activity(page, should_stop):
                        did = did or "idle"
        except Exception as e:                                    # noqa: BLE001
            log.debug("[%s] pacer skipped: %s", name, e)
        return did


def idle_activity(page: Any, should_stop: Callable[[], bool] | None = None) -> bool:
    """W216: open 1-3 existing chats from the chat list, scroll a little, stay 10-40 s, go back.
    Read-only: no typing, no sending. Fail-safe — any error returns False."""
    try:
        rows = page.locator('#pane-side [role="listitem"], #pane-side [role="row"]')
        count = min(rows.count(), 12)
        if count <= 0:
            return False
        for idx in random.sample(range(count), k=min(count, random.randint(1, 3))):
            if should_stop is not None and should_stop():
                break
            rows.nth(idx).click(timeout=5000)
            page.wait_for_timeout(random.uniform(1500, 3000))
            end = time.monotonic() + random.uniform(10, 40)
            while time.monotonic() < end:
                try:
                    page.mouse.wheel(0, random.choice((-1, -1, 1)) * random.randint(200, 700))
                except Exception:                                 # noqa: BLE001
                    pass
                page.wait_for_timeout(random.uniform(2000, 5000))
            page.keyboard.press("Escape")
            page.wait_for_timeout(random.uniform(800, 1600))
        log.info("idle activity: browsed a few chats (W216)")
        return True
    except Exception as e:                                        # noqa: BLE001
        log.debug("idle activity skipped: %s", e)
        try:
            page.keyboard.press("Escape")
        except Exception:                                         # noqa: BLE001
            pass
        return False


PACER = Pacer()
