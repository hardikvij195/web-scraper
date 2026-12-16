"""Relaunch a Playwright browser that died mid-run, and retry the one unit that was in
flight — instead of losing the whole lane.

Chrome dies on its own: OOM, a crashed renderer, a Windows update, or a human closing the
window on a headed run. Job #3 died exactly that way, mid-feed, with `TargetClosedError`,
and threw away every place it had already collected.

`maps.py` grew this logic first (commit `a544ae7`). It lives here now because the lanes
change (2026-08-23) gave WhatsApp verification its own long-lived browser, which had **no**
recovery at all — a dead WhatsApp Chrome took the whole lane down. Same failure, same fix,
one implementation.

Usage:

    rl = Relauncher(open_fn, on_restart=lambda where, n: emit(...))
    ctx, page = rl.open()
    ...
    except PWError as e:
        if not is_closed(e) or not rl.recover(f"place {i}"):
            raise
        ctx, page = rl.current      # retry this one unit on the fresh browser
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger("webscraper.browser_recovery")

#: A browser that cannot start at all must fail fast rather than loop.
MAX_RELAUNCH = 3
#: Seconds to wait between closing the dead context and launching a fresh one.
RELAUNCH_SETTLE_SEC = 2.0
#: W142: how long an evicted profile gets to drop its lock before the one retry.
EVICT_WAIT_SEC = 5.0

#: T397 (2026-09-06, the Mac's dozen `about:blank` tabs + "Restore pages?"). Chrome flags
#: that stop a persistent profile from ever offering session restore. The old
#: `--disable-session-crashed-bubble` was removed from Chrome years ago and did nothing;
#: `--hide-crash-restore-bubble` is the live switch. Kept both — unknown flags are ignored.
RESTORE_BUBBLE_ARGS = ["--hide-crash-restore-bubble", "--disable-session-crashed-bubble",
                       "--no-first-run", "--no-default-browser-check"]

#: Chrome's own words for "another Chrome already owns this user-data-dir". When a launch
#: dies with one of these, the running instance has just been handed our `about:blank`
#: start URL as a NEW TAB (its process-singleton IPC) — that is where the tabs came from.
_PROFILE_BUSY = ("opening in existing browser session", "processsingleton",
                 "profile is already in use", "profile directory is in use",
                 "already in use by another instance")


def is_profile_busy(e: BaseException | str) -> bool:
    m = str(e).lower()
    return any(s in m for s in _PROFILE_BUSY)


def mark_profile_clean(profile_dir: Path) -> None:
    """Rewrite the profile's exit state so Chrome never shows "Restore pages? Chrome didn't
    shut down correctly" — an agent restart (`os._exit`) kills its Chromes hard, so every
    profile on this machine reads as crashed by the next launch. Best effort."""
    try:
        d = Path(profile_dir) / "Default"
        d.mkdir(parents=True, exist_ok=True)
        pf = d / "Preferences"
        prefs: dict[str, Any] = {}
        if pf.exists():
            try:
                prefs = json.loads(pf.read_text(encoding="utf-8") or "{}")
            except (ValueError, OSError):
                prefs = {}
        prefs.setdefault("profile", {})["exit_type"] = "Normal"
        prefs["profile"]["exited_cleanly"] = True
        prefs.setdefault("session", {})["restore_on_startup"] = 5      # 5 = new tab page
        pf.write_text(json.dumps(prefs), encoding="utf-8")
    except OSError as e:                                          # noqa: BLE001
        log.debug("could not mark %s clean: %s", profile_dir, e)


def close_blank_pages(ctx: Any, keep: Any = None) -> int:
    """Close every `about:blank` tab in `ctx` except `keep` (the working page). A Chrome
    that received other launches' start URLs through its process singleton accumulates
    one blank tab per collision; a headed run shows them all to the user."""
    n = 0
    try:
        pages = list(getattr(ctx, "pages", []) or [])
    except Exception:                                             # noqa: BLE001
        return 0
    for p in pages:
        if p is keep:
            continue
        try:
            if (p.url or "about:blank") in ("about:blank", ""):
                p.close()
                n += 1
        except Exception:                                         # noqa: BLE001
            pass
    if n:
        log.info("closed %d blank tab(s)", n)
    return n


# -- profile lock / orphan Chrome handling -----------------------------------------
_LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie", "lockfile")


def lock_holder_pid(profile_dir: Path) -> int | None:
    """PID of the Chrome holding `profile_dir` (from its `SingletonLock` symlink,
    `<host>-<pid>`); None on Windows (no symlink) or when there is no lock."""
    try:
        target = os.readlink(str(Path(profile_dir) / "SingletonLock"))
    except OSError:
        return None
    tail = target.rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parent_pid(pid: int) -> int | None:
    if sys.platform == "win32":
        return None
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        return int(out) if out.isdigit() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _is_descendant_of(pid: int, ancestor: int, max_depth: int = 12) -> bool:
    """True when `ancestor` is `pid` itself or somewhere up its parent chain. A Chrome we
    launched hangs off Playwright's node driver, which hangs off THIS process; a Chrome
    from a previous agent process hangs off a driver whose parent is gone (launchd/init)."""
    cur = pid
    for _ in range(max_depth):
        if cur == ancestor:
            return True
        parent = _parent_pid(cur)
        if parent is None or parent <= 1:
            return False
        cur = parent
    return False


def _remove_lock_files(profile_dir: Path) -> None:
    for name in _LOCK_FILES:
        try:
            (Path(profile_dir) / name).unlink()
        except OSError:
            pass


def profile_holder_pids(profile_dir: Path, procs: Iterable[tuple[int, str]]) -> list[int]:
    """W142 (CRM T1020): the pids among `procs` (pid, command line) whose Chrome runs ON
    `profile_dir` — `--user-data-dir=<dir>` bare or quoted, anchored on the dir's END so
    `main` never matches `main-2` or `main/Default`. Pure: `_list_processes()` is the OS
    side (no psutil in this project); tests feed fakes. Case-insensitive, both slashes."""
    d = str(Path(profile_dir)).lower()
    alts = {d, d.replace("\\", "/"), d.replace("/", "\\")}
    forms = [f"--user-data-dir={a}" for a in alts] + [f'--user-data-dir="{a}"' for a in alts]
    out: list[int] = []
    for pid, cmd in procs:
        c = (cmd or "").lower()
        if "--user-data-dir=" not in c:
            continue
        hit = False
        for f in forms:
            i = c.find(f)
            while i >= 0 and not hit:
                end = i + len(f)
                if end == len(c) or c[end] in " \t\"'":
                    hit = True
                i = c.find(f, i + 1)
            if hit:
                break
        if hit:
            out.append(int(pid))
    return out


def _list_processes() -> list[tuple[int, str]]:
    """W142: (pid, command line) of every process — `ps` on POSIX, PowerShell/CIM on Windows
    (wmic is gone from Windows 11 24H2). Best effort: [] when the listing fails."""
    try:
        out: list[tuple[int, str]] = []
        if sys.platform == "win32":
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"],
                capture_output=True, text=True, timeout=20)
            for line in r.stdout.splitlines():
                pid, _, cmd = line.partition("\t")
                if pid.strip().isdigit():
                    out.append((int(pid), cmd.strip()))
            return out
        r = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if parts and parts[0].isdigit():
                out.append((int(parts[0]), parts[1] if len(parts) > 1 else ""))
        return out
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


# -- W183 (CRM T1101, 2026-10-11): leftover Playwright drivers + Chrome nobody owns ------------
#: this checkout (`.../web-scraper`) — every match below is anchored on it, so the user's own
#: Chrome / node (no path under this root on their command line) is never touched.
ROOT_DIR = Path(__file__).resolve().parents[1]


def _norm(s: str) -> str:
    return (s or "").lower().replace("\\", "/")


def stray_kind(cmd: str, root: Path | str = ROOT_DIR) -> str | None:
    """Pure: "driver" for a Playwright node driver running out of THIS checkout (its venv /
    site-packages: `node ...playwright/driver/package/cli.js run-driver`), "chrome" for a Chrome on
    one of this checkout's `data/` profile dirs, else None. Case-insensitive, both slash styles."""
    c = _norm(cmd)
    r = _norm(str(root)).rstrip("/")
    if not r or r not in c:
        return None
    if "node" in c and "playwright" in c and ("cli.js" in c or "run-driver" in c):
        return "driver"
    if f"--user-data-dir={r}/data/" in c or f'--user-data-dir="{r}/data/' in c:
        return "chrome"
    return None


def descends_from(pid: int, ancestor: int, parents: dict[int, int], max_depth: int = 16) -> bool:
    """Pure: `ancestor` is `pid` or up its parent chain in `parents` (pid -> ppid)."""
    cur = pid
    for _ in range(max_depth):
        if cur == ancestor:
            return True
        nxt = parents.get(cur)
        if not nxt or nxt <= 1 or nxt == cur:
            return False
        cur = nxt
    return False


def is_owner_cmd(cmd: str) -> bool:
    """Pure: a live `python -m webscraper ...` (the agent, `serve`, a manual `wa-login`) — the
    Chromes / drivers under it are owned, never strays."""
    c = _norm(cmd)
    return "python" in c and ("-m webscraper" in c or "webscraper/cli.py" in c or "webscraper/__main__" in c)


def stray_pids(table: Iterable[tuple[int, int, str]], me: int, root: Path | str = ROOT_DIR) -> dict[str, list[int]]:
    """Pure: {"driver": [...], "chrome": [...]} — our drivers / Chromes that no live webscraper process
    owns (not descended from `me` nor from any other live `python -m webscraper`): what a previous
    agent left behind after a hard exit. `table` = (pid, ppid, cmd)."""
    rows = list(table)
    parents = {int(p): int(pp or 0) for p, pp, _ in rows}
    owners = {int(me)} | {int(p) for p, _pp, c in rows if is_owner_cmd(c)}
    out: dict[str, list[int]] = {"driver": [], "chrome": []}
    for pid, _pp, cmd in rows:
        if pid in owners:
            continue
        kind = stray_kind(cmd, root)
        if kind and not any(descends_from(int(pid), o, parents) for o in owners):
            out[kind].append(int(pid))
    return out


def _process_table() -> list[tuple[int, int, str]]:
    """(pid, ppid, command line) of every process; [] when the listing fails (W183)."""
    try:
        out: list[tuple[int, int, str]] = []
        if sys.platform == "win32":
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.CommandLine)\" }"],
                capture_output=True, text=True, timeout=20)
            for line in r.stdout.splitlines():
                parts = line.split("\t", 2)
                if len(parts) == 3 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
                    out.append((int(parts[0]), int(parts[1]), parts[2].strip()))
            return out
        r = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                out.append((int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else ""))
        return out
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def reap_strays(reason: str = "agent start") -> int:
    """W183: kill leftover Playwright drivers and Chromes on our profile dirs that the live agent
    (this process) does not own. Runs at agent start and after every job. Never raises; returns the
    number killed (logged)."""
    try:
        found = stray_pids(_process_table(), os.getpid())
    except Exception:                                             # noqa: BLE001
        return 0
    n = 0
    for kind in ("chrome", "driver"):
        for pid in found[kind]:
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=10)
                else:
                    os.kill(pid, signal.SIGKILL)
                n += 1
            except (OSError, subprocess.SubprocessError):
                pass
    if n:
        log.warning("W183: killed %d leftover process(es) not owned by this agent (%d Chrome, %d Playwright driver) — %s",
                    n, len(found["chrome"]), len(found["driver"]), reason)
    return n


# -- W183: RAM-pressure recycle request (the Worker asks; Maps loops honour it at their next unit) --
_RECYCLE_GEN = [0]


def request_recycle(reason: str = "") -> None:
    _RECYCLE_GEN[0] += 1
    log.warning("W183: asking every Maps browser to recycle (%s)", reason or "memory pressure")


def _cap(profile_dir: Path | None, what: str) -> None:
    try:
        from webscraper.job_objects import cap_browser
        cap_browser(profile_dir, what)
    except Exception:                                             # noqa: BLE001
        log.debug("W183 cap hook failed", exc_info=True)


def profile_mem_ratio(profile_dir: Path | None) -> float | None:
    """W195: how near `profile_dir`'s Chrome got to its W183 RAM cap (0..1); None = unknown."""
    try:
        from webscraper.job_objects import profile_mem_ratio as _ratio
        return _ratio(profile_dir)
    except Exception:                                             # noqa: BLE001
        return None


def tree_rss_mb(profile_dir: Path | str, procs: Iterable[tuple[int, int, int, str]]) -> float | None:
    """W196 (CRM T1388), pure: resident MB of the Chrome tree on `profile_dir` — every process whose
    command line carries its `--user-data-dir` plus all their descendants (macOS renderers/helpers do
    not always repeat the flag). `procs` = (pid, ppid, rss_kb, command). None = no such Chrome."""
    rows = list(procs)
    roots = set(profile_holder_pids(Path(profile_dir), [(pid, cmd) for pid, _pp, _rss, cmd in rows]))
    if not roots:
        return None
    kids: dict[int, list[int]] = {}
    for pid, ppid, _rss, _cmd in rows:
        kids.setdefault(ppid, []).append(pid)
    seen: set[int] = set()
    stack = list(roots)
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        stack.extend(kids.get(p, ()))
    rss = {pid: r for pid, _pp, r, _c in rows}
    return sum(rss.get(p, 0) for p in seen) / 1024.0


def _list_processes_rss() -> list[tuple[int, int, int, str]]:
    """W196: (pid, ppid, rss KB, command) via `ps` (POSIX only; [] elsewhere / on failure)."""
    if sys.platform == "win32":
        return []
    try:
        r = subprocess.run(["ps", "-axo", "pid=,ppid=,rss=,command="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    out: list[tuple[int, int, int, str]] = []
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit():
            out.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3] if len(parts) > 3 else ""))
    return out


def profile_tree_rss_mb(profile_dir: Path | str | None) -> float | None:
    """W196: current RSS (MB) of `profile_dir`'s Chrome tree off Windows; None = unknown."""
    if profile_dir is None:
        return None
    return tree_rss_mb(profile_dir, _list_processes_rss())


def profile_in_use(profile_dir: Path) -> bool:
    """W142: is some Chrome on `profile_dir` right now — a live lock holder, or any process
    whose command line names the directory (Windows has no SingletonLock symlink)?"""
    pid = lock_holder_pid(profile_dir)
    if pid and pid_alive(pid):
        return True
    return bool(profile_holder_pids(profile_dir, _list_processes()))


def wait_profile_free(profile_dir: Path, max_sec: float = EVICT_WAIT_SEC) -> bool:
    """W142: poll ≤`max_sec` for `profile_dir` to have no Chrome on it. True when it is free."""
    deadline = time.monotonic() + max_sec
    while time.monotonic() < deadline:
        if not profile_in_use(profile_dir):
            return True
        time.sleep(0.5)
    return not profile_in_use(profile_dir)


def launch_evicting(open_fn: Callable[[], Any], profile_dir: Path, what: str = "", *,
                    evict: Callable[[Path, str], Any] | None = None,
                    settle: Callable[[Path, float], Any] | None = None) -> Any:
    """W142 (CRM T1020; the Mac's `wa_login main` died at 15:05 on "Opening in existing browser
    session … the profile is already in use" because an older Chrome still held the profile):
    run `open_fn()`; when Chrome refuses because another Chrome owns `profile_dir`, kill that
    holder, wait ≤EVICT_WAIT_SEC for the lock to go, and try ONCE more. Any other error, and a
    second refusal, propagate. Only OUR profiles are ever passed here. `Relauncher.open()` and
    every WhatsApp launch go through this."""
    try:
        out = open_fn()
    except Exception as e:                                        # noqa: BLE001
        if not is_profile_busy(e):
            raise
        log.warning("profile %s is held by another Chrome — evicting it and relaunching%s",
                    Path(profile_dir).name, f" ({what})" if what else "")
        (evict or kill_profile_holder)(Path(profile_dir), "profile busy on launch")
        (settle or wait_profile_free)(Path(profile_dir), EVICT_WAIT_SEC)
        out = open_fn()
    _cap(Path(profile_dir), what)                                 # W183: Job Object RAM cap (win32 only)
    return out


def kill_profile_holder(profile_dir: Path, reason: str = "") -> bool:
    """Kill whatever Chrome owns `profile_dir` and clear its lock. Only OUR profiles are
    ever passed here, so the user's own Chrome (its default profile) is never touched.
    Returns True when a process was killed."""
    profile_dir = Path(profile_dir)
    killed = False
    pid = lock_holder_pid(profile_dir)
    if pid and pid_alive(pid):
        log.warning("killing Chrome pid %d holding %s%s", pid, profile_dir.name,
                    f" ({reason})" if reason else "")
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(30):
                if not pid_alive(pid):
                    break
                time.sleep(0.1)
            if pid_alive(pid):
                os.kill(pid, signal.SIGKILL)
            killed = True
        except OSError as e:
            log.debug("kill %d failed: %s", pid, e)
    # W142: by command line, pid by pid — Windows has no lock symlink, so this is the only
    # path that finds the holder there; on the Mac it catches a Chrome whose lock file is gone.
    for p in profile_holder_pids(profile_dir, _list_processes()):
        if p in (pid, os.getpid()):
            continue
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/PID", str(p)], capture_output=True, timeout=10)
            else:
                os.kill(p, signal.SIGKILL)
            killed = True
        except (OSError, subprocess.SubprocessError):
            pass
    # Children and helpers do not hold the lock; sweep by command line (best effort).
    # Anchored on the dir's END: `browser-profile` must never match `browser-profile-open`.
    try:
        if sys.platform == "win32":
            d = str(profile_dir).replace("\\", "\\\\")
            subprocess.run(["wmic", "process", "where",
                            f"CommandLine like '%--user-data-dir={d}\"%' or CommandLine like '%--user-data-dir={d} %'",
                            "call", "terminate"], capture_output=True, timeout=15)
        else:
            import re as _re
            needle = "--user-data-dir=" + _re.escape(str(profile_dir)) + "( |$)"
            r = subprocess.run(["pkill", "-9", "-f", "--", needle], capture_output=True, timeout=10)
            killed = killed or r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    _remove_lock_files(profile_dir)
    return killed


def reap_orphan_browsers(profile_dirs: Iterable[Path], reason: str = "agent start") -> int:
    """For each of OUR profile dirs: a lock whose PID is dead is cleared; a live holder
    that is not descended from THIS process (the agent that started it exited with
    `os._exit`, leaving Chrome and its Playwright driver behind) is an orphan and is
    killed. One agent per machine, so nothing else may legitimately own these dirs.
    Returns the number killed."""
    n = 0
    me = os.getpid()
    for d in profile_dirs:
        d = Path(d)
        if not d.exists():
            continue
        pid = lock_holder_pid(d)
        if pid is None:
            continue
        if not pid_alive(pid):
            log.info("clearing stale lock on %s (pid %d is gone)", d.name, pid)
            _remove_lock_files(d)
            continue
        if not _is_descendant_of(pid, me):
            if kill_profile_holder(d, f"orphan, {reason}"):
                n += 1
    return n


def is_closed(e: Exception) -> bool:
    """True when the exception means "the browser/page is gone", not "the page misbehaved".

    Playwright has no stable exception class for this across versions, and the same
    condition surfaces as several different messages depending on which call noticed it.
    """
    m = str(e).lower()
    return ("target page, context or browser has been closed" in m
            or "browser has been closed" in m
            or "target closed" in m
            or "connection closed" in m
            or "browser closed" in m)


#: W220 (CRM T1843): profile dirs whose browser is open right now (Maps tabs + the websites fallback).
#: `pause.snapshot` reads it: the floating button says "stopped" only once this is empty.
OPEN_PROFILES: set[str] = set()


class Relauncher:
    """Owns a browser context+page pair and can rebuild it after a crash.

    `open_fn` returns a fresh `(context, page)`. `on_restart(where, attempt)` is optional
    and exists so a lane can report the restart to the user rather than only the log.
    """

    def __init__(self, open_fn: Callable[[], tuple[Any, Any]],
                 on_restart: Callable[[str, int], None] | None = None,
                 max_relaunch: int = MAX_RELAUNCH,
                 profile_dir: Path | None = None) -> None:
        self._open_fn = open_fn
        self._on_restart = on_restart
        self._max = max_relaunch
        #: T397: the persistent profile this browser owns, so a relaunch can evict a
        #: half-dead Chrome still holding its lock instead of colliding with it.
        self._profile_dir = Path(profile_dir) if profile_dir else None
        self.attempts = 0
        self.ctx: Any = None
        self.page: Any = None
        self._recycle_gen = _RECYCLE_GEN[0]

    def recycle_requested(self) -> bool:
        """W183: the Worker asked every browser to recycle (RAM >= 90 % for 2 min) since this
        context was opened. Callers check it next to their planned-recycle cadence."""
        return self._recycle_gen != _RECYCLE_GEN[0]

    @property
    def current(self) -> tuple[Any, Any]:
        return self.ctx, self.page

    def open(self) -> tuple[Any, Any]:
        # T397: "Opening in existing browser session" = an orphan Chrome owns our profile and
        # just swallowed this launch as a blank tab. Kill it, try once more (W142: shared
        # `launch_evicting`, the same path every WhatsApp launch takes).
        if self._profile_dir is None:
            self.ctx, self.page = self._open_fn()
        else:
            self.ctx, self.page = launch_evicting(self._open_fn, self._profile_dir, "relaunch")
            OPEN_PROFILES.add(str(self._profile_dir))             # W220
        self._recycle_gen = _RECYCLE_GEN[0]
        close_blank_pages(self.ctx, keep=self.page)
        return self.current

    def recover(self, where: str) -> bool:
        """Relaunch after a crash. False once the cap is spent — the caller re-raises."""
        if self.attempts >= self._max:
            log.error("browser died during %s and the relaunch cap (%d) is spent", where, self._max)
            return False
        self.attempts += 1
        log.warning("browser died during %s — relaunching (%d/%d)", where, self.attempts, self._max)
        if self._on_restart:
            try:
                self._on_restart(where, self.attempts)
            except Exception:                                     # noqa: BLE001
                log.debug("on_restart callback failed", exc_info=True)
        self.close()
        # Let the dead Chrome release its persistent profile lock before the relaunch
        # attaches to the same user_data_dir — an immediate relaunch can land on the
        # still-exiting process and die again within seconds.
        time.sleep(RELAUNCH_SETTLE_SEC)
        # T397: a "dead" context whose Chrome process is actually still up (hung renderer,
        # lost driver pipe) keeps the profile lock; the relaunch would then be swallowed as
        # a blank tab in that zombie. Evict it first.
        if self._profile_dir is not None:
            kill_profile_holder(self._profile_dir, f"relaunch after {where}")
        self.open()
        return True

    def close(self) -> None:
        """Best effort — the context is usually already gone, which is why we are here."""
        try:
            if self.ctx is not None:
                self.ctx.close()
        except Exception:                                         # noqa: BLE001
            pass
        self.ctx = self.page = None
        if self._profile_dir is not None:
            OPEN_PROFILES.discard(str(self._profile_dir))         # W220

    def recycle(self, where: str) -> tuple[Any, Any]:
        """W120 (CRM T767): planned relaunch to hand memory back — a headed Maps tab grows
        ~500 MB → ~1.4 GB over a few dozen navigations and `new_page()` does not reclaim it
        (old renderers linger); closing the context does (~280 MB, ~2 s). Not a crash: the
        relaunch cap and `on_restart` are untouched."""
        log.info("browser recycle at %s — relaunching to release memory", where)
        self.close()
        time.sleep(RELAUNCH_SETTLE_SEC)
        return self.open()
