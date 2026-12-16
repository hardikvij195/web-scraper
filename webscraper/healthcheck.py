"""Agent self-check: is this machine able to run every Lead Finder lane?

Sent to the CRM on the heartbeat (`lead_gen_agents.checks`) so the Setup tab can show,
per device, what is fine and what is pending — instead of the user learning it from a
lane ending `wa_not_logged_in` or a Chrome-less enrichment hours later. Also printed by
`python -m webscraper doctor`. Every check is cheap (no network, no browser launch) and
never raises: a broken check reports itself as failed with the exception text.
"""
from __future__ import annotations

import importlib
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from webscraper.config import ROOT

from .config import settings

def _read_version() -> str:
    """`VERSION` at the repo root (1.0.1, 1.0.2 ... 1.0.9 -> 1.1.0; bump with
    scripts/bump-version.py). The CRM compares this against main's VERSION to say
    "up to date" / "outdated". Date-style values are the pre-1.0 agents."""
    try:
        return (ROOT / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


AGENT_VERSION = _read_version()

#: Where the Windows scheduled task / macOS launchd job live (see scripts/).
_LAUNCHD_PLIST = Path.home() / "Library" / "LaunchAgents" / "app.hvtechnologies.leadfinder-agent.plist"
_WIN_TASK = "HVT Lead Finder Agent"


def _check(ok: bool, detail: str, fix: str = "", optional: bool = False) -> dict:
    c = {"ok": bool(ok), "detail": detail[:200], "fix": ("" if ok else fix)[:200]}
    if optional:
        c["optional"] = True
    return c


def _python() -> dict:
    v = sys.version_info
    return _check((v.major, v.minor) >= (3, 11), f"Python {v.major}.{v.minor}.{v.micro}",
                  "Install Python 3.11+ and reinstall the agent")


def _module(name: str, fix: str, optional: bool = False) -> dict:
    try:
        m = importlib.import_module(name)
        ver = getattr(m, "__version__", "")
        return _check(True, f"{name} {ver}".strip(), optional=optional)
    except Exception as e:  # noqa: BLE001
        return _check(False, f"{name} missing ({type(e).__name__})", fix, optional=optional)


def _playwright_browser() -> dict:
    """Bundled Chromium present? Playwright keeps it under its own cache dir."""
    env = os.getenv("PLAYWRIGHT_BROWSERS_PATH")
    sysname = platform.system()
    if env:
        base = Path(env)
    elif sysname == "Windows":
        base = Path(os.getenv("LOCALAPPDATA", "")) / "ms-playwright"
    elif sysname == "Darwin":
        base = Path.home() / "Library" / "Caches" / "ms-playwright"
    else:
        base = Path.home() / ".cache" / "ms-playwright"
    found = sorted(p.name for p in base.glob("chromium*")) if base.exists() else []
    return _check(bool(found), f"chromium: {', '.join(found) or 'not installed'} ({base})",
                  "python -m playwright install chromium")


def chrome_path() -> str | None:
    """The machine's real Google Chrome, which browser_fetch prefers over bundled Chromium."""
    sysname = platform.system()
    cands: list[str] = []
    if sysname == "Windows":
        for root in (os.getenv("PROGRAMFILES"), os.getenv("PROGRAMFILES(X86)"), os.getenv("LOCALAPPDATA")):
            if root:
                cands.append(str(Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    elif sysname == "Darwin":
        cands.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        cands.append(str(Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome"))
    else:
        for n in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            p = shutil.which(n)
            if p:
                cands.append(p)
    for c in cands:
        if Path(c).exists():
            return c
    return None


def _real_chrome() -> dict:
    p = chrome_path()
    return _check(bool(p), p or "Google Chrome not found - bundled Chromium will be used (more WAF blocks)",
                  "Install Google Chrome from google.com/chrome", optional=True)


def _wa_session() -> dict:
    d = settings.wa_profiles_dir
    accounts = sorted(p.name for p in d.iterdir() if p.is_dir()) if d.exists() else []
    # A profile that completed wa-login has a Default/ dir with WhatsApp Web's storage.
    live = [a for a in accounts if (d / a / "Default").exists()]
    # W64: a directory is not a session. A profile unlinked from the phone keeps every
    # file it ever had, so this check used to pass while the WhatsApp lane died on
    # `wa_not_logged_in` in every job. Report what was last actually SEEN.
    seen: dict[str, tuple[str, str]] = {}
    relink: dict[str, str] = {}          # W143: account -> since when it needs a QR relink
    stuck: dict[str, str] = {}           # W171: account -> since when it is benched (linked, sync never finishes)
    disabled: set[str] = set()           # W198: out of every lane's rotation (`disabled=1`)
    since: dict[str, int] = {}           # W185: account -> number checks since its last QR link
    drops: list[dict] = []               # W185: newest session drops with the count they happened at
    try:
        from webscraper.store import Store
        _st = Store()
        drops = [{"name": e["name"], "at": e["at"], "kind": e["kind"], "checks": int(e["checks_since_link"] or 0)}
                 for e in _st.wa_drop_events(10)]
        for row in _st.list_wa_accounts():
            since[str(row["name"])] = int(row.get("checks_since_link") or 0)
            if row.get("disabled"):
                disabled.add(str(row["name"]))
            if row.get("status"):
                seen[str(row["name"])] = (str(row["status"]), str(row.get("status_at") or ""))
            if row.get("needs_relink"):
                relink[str(row["name"])] = str(row.get("needs_relink_at") or "")
            elif row.get("sync_stuck"):
                stuck[str(row["name"])] = str(row.get("sync_stuck_at") or "")
    except Exception:                                             # noqa: BLE001 — no store yet
        pass

    try:
        from webscraper.lanes import wa_off as _wa_off_fn
        _off = _wa_off_fn()
    except Exception:                                             # noqa: BLE001
        _off = False

    def _label(a: str) -> str:
        # W185: the count goes AFTER the existing text — the CRM splits on ';' then the first ':',
        # so it must never contain either.
        return f"{_label0(a)} · {since.get(a, 0)} checks since link"

    def _label0(a: str) -> str:
        if _off:                                                  # W184: CRM reads "not WA-usable", no to-do
            return f"{a}: WhatsApp switched OFF on this machine (wa_off) — checks go to another machine"
        # The CRM parses this text: `lead_gen_wa_usable` strips `NOT linked|NEEDS RELINK` then tests
        # ~* 'linked'; the agents table turns NEEDS RELINK into an owner to-do. So the W171 benched
        # label must contain neither "linked" (nor "unlinked") nor "NEEDS RELINK" — the machine then
        # reads as not WA-usable without raising a to-do.
        if a in relink:                                           # W143 / W171: proof-based (QR screen seen)
            return (f"{a}: NEEDS RELINK (since {_hhmm(relink[a])} — the phone removed this device, WhatsApp Web "
                    "showed its QR screen, so scan a QR via Start session)")
        if a in stuck:                                            # W171
            return (f"{a}: STUCK SYNCING (WhatsApp Web on this machine never finished syncing since "
                    f"{_hhmm(stuck[a])} — session intact, auto-retry every 5 min, no action needed)")
        st, at = seen.get(a, ("unknown", ""))
        when = f" {_ago(at)}" if at else ""
        if a in disabled:
            # W198 (CRM T1391): `disabled=1` = no lane opens it, whatever `status` last said — the label
            # used to read "linked" for accounts every re-verify skipped. QR proof -> NOT linked (owner
            # to-do); no proof -> PAUSED, auto re-probed (neither "linked" nor "NEEDS RELINK": no to-do).
            if st == "logged_out":
                return f"{a}: NOT linked (logged out{when} — scan a QR via Start session)"
            return (f"{a}: PAUSED (out of rotation after a session error, no QR seen — re-probed every "
                    "5 min, re-enabled by itself when WhatsApp Web shows the chat list)")
        return f"{a}: {'linked' if st == 'logged_in' else 'NOT linked' if st == 'logged_out' else 'unchecked'}{when}"

    linked = [a for a in live if seen.get(a, ("", ""))[0] == "logged_in" and a not in relink and a not in stuck
              and a not in disabled and not _off]
    detail = "WhatsApp accounts — " + ("; ".join(_label(a) for a in live) if live else "none")
    try:                                                          # W216: why a number is out of the rotation
        from webscraper import wa_budget as _wb
        _out = _wb.BUDGET.status_lines(live)
        if _out:
            detail += " | number limits — " + "; ".join(_out)
    except Exception:                                             # noqa: BLE001
        pass
    # Only a profile we have SEEN logged in counts as ok; unchecked stays a warning
    # rather than a green tick, because "we never looked" is not "it works".
    c = _check(bool(linked), detail,
               "python -m webscraper wa-login <label>  (scan the QR once on this machine)", optional=True)
    c["detail"] = detail[:1000]          # W185: several accounts + counts overflow the generic 200 chars
    c["drops"] = drops
    return c


def _hhmm(iso: str) -> str:
    """W143: local `HH:MM` of an ISO timestamp this module wrote; `?` if it cannot be read."""
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%H:%M")
    except Exception:                                             # noqa: BLE001
        return "?"


def _ago(iso: str) -> str:
    """`3m ago` for a timestamp this module wrote; empty string if it cannot be read."""
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        secs = max(0, int((datetime.now(timezone.utc) - t).total_seconds()))
    except Exception:                                             # noqa: BLE001
        return ""
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def _ai_keys() -> dict:
    have = [k for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY",
                        "NVIDIA_API_KEY", "OPENAI_API_KEY") if os.getenv(k)]
    # research step degrades without it; the chain tries them in this order (T208)
    return _check(bool(have), f"AI keys: {', '.join(have) or 'none'}",
                  "Set any AI key on the CRM Lead Finder Setup tab (pushed to the agent on start)",
                  optional=True)


def _crm_token() -> dict:
    has = bool(os.getenv("CRM_AGENT_TOKEN"))
    return _check(has, "CRM_AGENT_TOKEN set" if has else "CRM_AGENT_TOKEN missing in .env",
                  "Put the wsk_ token from the CRM Setup tab into .env")


def _disk() -> dict:
    try:
        u = shutil.disk_usage(str(settings.profile_dir.parent.parent))
        free_gb = u.free / 1e9
        return _check(free_gb >= 2, f"{free_gb:.1f} GB free",
                      "Free up disk space (browser profiles + leads.db need room)")
    except Exception as e:  # noqa: BLE001
        return _check(False, f"disk check failed: {e}")


def _fd_limit() -> dict:
    """W102: open-files limit. macOS defaults to 256 per process, which the WhatsApp lane
    (a Playwright driver per slice, per batch) exhausted in ~2 h on the Mac (job #6619).
    The agent raises its own soft limit at start; this reports what it actually got."""
    try:
        from webscraper.fdcount import WARN_BELOW, fd_count, fd_limit
        lim = fd_limit()
        n = fd_count()
        used = f", {n} in use" if n is not None else ""
        if lim is None:
            return _check(True, f"no per-process open-files limit on this OS{used}")
        soft, hard = lim
        if soft < 0:
            return _check(True, f"open-files limit unlimited{used}")
        return _check(soft >= WARN_BELOW, f"open-files limit {soft} (hard {hard if hard >= 0 else 'unlimited'}){used}",
                      "Restart the agent (it raises the limit itself); on macOS re-run "
                      "scripts/install-agent-autostart-mac.sh so launchd grants 4096")
    except Exception as e:  # noqa: BLE001
        return _check(False, f"open-files check failed: {e}")


def _autostart() -> dict:
    sysname = platform.system()
    try:
        if sysname == "Windows":
            r = subprocess.run(["schtasks", "/Query", "/TN", _WIN_TASK, "/V", "/FO", "LIST"],
                               capture_output=True, text=True, timeout=10)
            fix = "powershell -ExecutionPolicy Bypass -File scripts\\install-agent-autostart.ps1"
            if r.returncode != 0:
                return _check(False, f'scheduled task "{_WIN_TASK}" not registered', fix)
            # W73: registered is not enough. A task set to "run whether the user is logged
            # on or not" runs on a window station with no desktop: every headed browser the
            # agent opens - the Maps window, the WhatsApp window, the retry crawl - exists
            # and is invisible. "The PC is doing WhatsApp verification but I can't see the
            # window" (2026-09-08). The installer registers it Interactive; a task made any
            # other way, or edited since, does not say so anywhere the user would look.
            mode = ""
            for line in r.stdout.splitlines():
                if line.strip().lower().startswith("logon mode"):
                    mode = line.split(":", 1)[1].strip()
                    break
            if "interactive only" in mode.lower():
                return _check(True, f'scheduled task "{_WIN_TASK}" registered - runs on the desktop', fix)
            return _check(False,
                          f'scheduled task "{_WIN_TASK}" registered but its logon mode is '
                          f'"{mode or "unknown"}" - browser windows will be INVISIBLE. Re-run the '
                          f'installer, or set the task to "Run only when user is logged on".', fix)
        # W125: absolute paths — under launchd the PATH has no /usr/sbin, so `sysctl` was
        # not found and the Mac reported memory null (2026-09-19).
        if sysname == "Darwin":
            ok = _LAUNCHD_PLIST.exists()
            return _check(ok, f"launchd job {'installed' if ok else 'not installed'}",
                          "bash scripts/install-agent-autostart-mac.sh")
        return _check(True, "autostart not managed on this OS")
    except Exception as e:  # noqa: BLE001
        return _check(False, f"autostart check failed: {e}")


#: W177: HKLM Winlogon key `scripts/enable-autologon.ps1` (W173) writes to.
_WINLOGON_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
_LID_TEXT = {0: "do nothing", 1: "sleep", 2: "hibernate", 3: "shut down"}


def _winlogon() -> dict:
    """W177: `{'auto': '1'|'0'|'', 'user': str}` straight from the registry (winreg, no
    PowerShell — this runs on every heartbeat). Empty values when the key cannot be read."""
    out = {"auto": "", "user": ""}
    try:
        import winreg  # type: ignore[import-not-found]
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WINLOGON_KEY) as k:
            for field, name in (("auto", "AutoAdminLogon"), ("user", "DefaultUserName")):
                try:
                    out[field] = str(winreg.QueryValueEx(k, name)[0]).strip()
                except OSError:
                    pass
    except Exception:                                             # noqa: BLE001
        pass
    return out


def _win_task_present() -> bool:
    """W177: is the AtLogOn scheduled task registered? (exit 0 from schtasks /query)."""
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", _WIN_TASK], capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except Exception:                                             # noqa: BLE001
        return False


def _powercfg(sub: str, setting: str) -> tuple[int | None, int | None]:
    """W177: `(ac, dc)` of a power setting on the active scheme, parsed from
    `powercfg /query SCHEME_CURRENT <sub> <setting>` (`Current AC/DC Power Setting Index: 0x...`).
    None for a side powercfg does not report — a desktop has no LIDACTION at all."""
    ac = dc = None
    try:
        r = subprocess.run(["powercfg", "/query", "SCHEME_CURRENT", sub, setting],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            m = re.search(r"Current AC Power Setting Index:\s*0x([0-9a-fA-F]+)", r.stdout)
            if m:
                ac = int(m.group(1), 16)
            m = re.search(r"Current DC Power Setting Index:\s*0x([0-9a-fA-F]+)", r.stdout)
            if m:
                dc = int(m.group(1), 16)
    except Exception:                                             # noqa: BLE001
        pass
    return ac, dc


def _reboot_survival() -> dict:
    """W177 (T1046 / W173 / W175): will this laptop come back on its own after an unattended
    reboot, and stay awake under the agent? Reports — never changes — auto-logon, the AtLogOn
    agent task, sleep / hibernate timeouts (AC + DC) and the lid-close action, so the CRM shows
    whether `scripts/enable-autologon.ps1` + `scripts/set-agent-power.ps1` were actually applied
    (the owner ran them un-elevated on DELL/ASUS 2026-10-07 and nobody could tell)."""
    if platform.system() != "Windows":
        return _check(True, "n/a (not Windows)", optional=True)
    fix = "run scripts\\enable-autologon.ps1 + scripts\\set-agent-power.ps1 as Administrator"
    try:
        def _secs(v: int | None) -> str:
            return "n/a" if v is None else "never" if v == 0 else f"{v}s"

        w = _winlogon()
        auto_ok = w["auto"] == "1" and bool(w["user"])
        task_ok = _win_task_present()
        sl_ac, sl_dc = _powercfg("SUB_SLEEP", "STANDBYIDLE")
        hb_ac, hb_dc = _powercfg("SUB_SLEEP", "HIBERNATEIDLE")
        lid_ac, lid_dc = _powercfg("SUB_BUTTONS", "LIDACTION")
        # 0 = never; a side powercfg does not report (None) is not a timer that can fire.
        sleep_ok = not (sl_ac or sl_dc)
        hib_ok = not (hb_ac or hb_dc)
        lid_ok = not (lid_ac or lid_dc)                           # None/None = desktop without a lid -> ok

        parts = [f"auto-logon {'ON' if auto_ok else 'OFF'}",
                 f"task {'OK' if task_ok else 'MISSING'}",
                 f"sleep AC {_secs(sl_ac)}/DC {_secs(sl_dc)}"]
        if not hib_ok:
            parts.append(f"hibernate AC {_secs(hb_ac)}/DC {_secs(hb_dc)}")
        if lid_ac is None and lid_dc is None:
            parts.append("lid n/a")
        else:
            lid_v = max(lid_ac or 0, lid_dc or 0)
            parts.append(f"lid {_LID_TEXT.get(lid_v, str(lid_v))}")
        scripts: list[str] = []
        if not auto_ok:
            scripts.append("scripts\\enable-autologon.ps1")
        if not task_ok:
            scripts.append("scripts\\install-agent-autostart.ps1")
        if not (sleep_ok and hib_ok and lid_ok):
            scripts.append("scripts\\set-agent-power.ps1")
        ok = not scripts
        detail = " · ".join(parts)
        if not ok:
            detail += f" — run {' + '.join(scripts)} as Administrator"
        return _check(ok, detail, fix, optional=True)
    except Exception as e:                                        # noqa: BLE001
        return _check(False, f"reboot-survival check failed: {e}", fix, optional=True)


def _memory() -> dict:
    """W122: total/available RAM in MB — stdlib only, no psutil. Never raises; missing
    fields come back None so the CRM can show 'unknown' instead of a stale number."""
    out: dict[str, Any] = {"total_mb": None, "available_mb": None, "used_pct": None}
    try:
        sysname = platform.system()
        if sysname == "Darwin":
            total = int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True,
                                       text=True, timeout=5).stdout.strip())
            vm = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5).stdout
            page_size = 4096
            m = re.search(r"page size of (\d+) bytes", vm)
            if m:
                page_size = int(m.group(1))
            pages = {}
            for line in vm.splitlines():
                mm = re.match(r"Pages (\w[\w ]*):\s+(\d+)\.", line)
                if mm:
                    pages[mm.group(1)] = int(mm.group(2))
            free_pages = (pages.get("free", 0) + pages.get("inactive", 0)
                          + pages.get("speculative", 0))
            avail = free_pages * page_size
            out["total_mb"] = round(total / 1e6, 1)
            out["available_mb"] = round(avail / 1e6, 1)
            out["used_pct"] = round(100 * (1 - avail / total), 1) if total else None
        elif sysname == "Windows":
            import ctypes

            class _MEMSTAT(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]
            stat = _MEMSTAT()
            stat.dwLength = ctypes.sizeof(_MEMSTAT)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))  # type: ignore[attr-defined]
            out["total_mb"] = round(stat.ullTotalPhys / 1e6, 1)
            out["available_mb"] = round(stat.ullAvailPhys / 1e6, 1)
            out["used_pct"] = float(stat.dwMemoryLoad)
        else:  # Linux
            info = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    mm = re.match(r"\s*(\d+)", v)
                    if mm:
                        info[k.strip()] = int(mm.group(1))  # kB
            total = info.get("MemTotal")
            avail = info.get("MemAvailable")
            if total:
                out["total_mb"] = round(total / 1e3, 1)
            if avail:
                out["available_mb"] = round(avail / 1e3, 1)
            if total and avail:
                out["used_pct"] = round(100 * (1 - avail / total), 1)
    except Exception:                                             # noqa: BLE001
        pass
    return out


#: Matches Chrome/Chromium/Playwright's "Chrome for Testing" process names.
_CHROME_RE = re.compile(r"chrome|chromium|Chrome for Testing", re.IGNORECASE)


def _chrome() -> dict:
    """W122: how many Chrome-family processes are running and their combined RSS (MB) —
    the discovery/enrichment/WhatsApp lanes each open their own, so a runaway count is the
    first sign of a leak (T397 profile-eviction territory)."""
    out: dict[str, Any] = {"processes": None, "rss_mb": None}
    try:
        sysname = platform.system()
        if sysname == "Windows":
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/FO", "CSV"],
                               capture_output=True, text=True, timeout=10)
            lines = [ln for ln in r.stdout.splitlines() if ln.startswith('"chrome.exe"')]
            out["processes"] = len(lines)
            rss_kb = 0
            for ln in lines:
                cols = [c.strip('"') for c in ln.split('","')]
                if len(cols) >= 5:
                    try:
                        rss_kb += int(cols[4].replace(",", "").replace(" K", ""))
                    except ValueError:
                        pass
            out["rss_mb"] = round(rss_kb / 1e3, 1) if lines else 0.0
        else:  # macOS / Linux
            r = subprocess.run(["/bin/ps", "-axo", "rss=,comm="], capture_output=True, text=True, timeout=10)
            n, rss_kb = 0, 0
            for line in r.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                rss, comm = parts
                if _CHROME_RE.search(comm):
                    n += 1
                    try:
                        rss_kb += int(rss)
                    except ValueError:
                        pass
            out["processes"] = n
            out["rss_mb"] = round(rss_kb / 1e3, 1)
    except Exception:                                             # noqa: BLE001
        pass
    return out


def _load() -> dict:
    """W122 + W202 (CRM T1464): `cpu_pct` = REAL machine CPU % (0-100; Windows via CIM/typeperf,
    macOS/Linux via `ps` sum / cores) — before W202 it was the 1-min loadavg on the Mac and None
    on Windows. `load1` = the 1-min loadavg (None on Windows), `cores`. Never raises."""
    try:
        from webscraper import sysload
        return sysload.load()
    except Exception:                                              # noqa: BLE001
        return {"cpu_pct": None, "load1": None, "cores": os.cpu_count()}


def _processes() -> dict | None:
    """W202: top processes by CPU / RAM (agent-owned marked) + recent W202 kills. Never raises."""
    try:
        from webscraper import sysload
        return sysload.processes()
    except Exception:                                              # noqa: BLE001
        return None


def _git_rev() -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                           timeout=5, cwd=str(Path(__file__).resolve().parent.parent))
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _floating_button() -> dict:
    """W220 (CRM T1843): is the floating stop / start button on this machine's screen?"""
    from webscraper.floating import status
    try:
        ok, detail = status()
    except Exception as e:                                        # noqa: BLE001
        ok, detail = False, f"floating button check failed: {e}"
    return _check(ok, detail, "restart the agent on this machine", optional=True)


def run_checks() -> dict:
    """{'checks': {name: {ok, detail, fix, optional?}}, 'ok': all required pass, 'os', 'version', 'git'}."""
    checks = {
        "python": _python(),
        "crm_token": _crm_token(),
        "playwright": _module("playwright", "pip install -r requirements.txt"),
        "chromium": _playwright_browser(),
        "real_chrome": _real_chrome(),
        "curl_cffi": _module("curl_cffi", "pip install curl_cffi  (TLS-impersonation retry for WAF 403s)",
                             optional=True),
        "patchright": _module("patchright", "pip install patchright  (stealth browser fallback)",
                              optional=True),
        "wa_session": _wa_session(),
        "ai_keys": _ai_keys(),
        "disk": _disk(),
        "fd_limit": _fd_limit(),
        "autostart": _autostart(),
        "reboot_survival": _reboot_survival(),
        "floating_button": _floating_button(),
    }
    required_ok = all(c["ok"] for c in checks.values() if not c.get("optional"))
    return {
        "ok": required_ok,
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        # `version` is the VERSION this PROCESS started with; `version_disk` is what the
        # file says right now. They differ from the moment the checkout is pulled until
        # the agent is restarted, and the CRM needs both to say "already pulled —
        # restart" about the version rather than only about the commit. Re-reading it
        # here is what makes the CRM's Re-check button able to show a newer version at
        # all: AGENT_VERSION is a module constant, so before this a pulled-but-not-
        # restarted agent re-checked for ever and never reported the new number (T424).
        "version": AGENT_VERSION,
        "version_disk": _read_version(),
        "git": _git_rev(),
        "python": platform.python_version(),
        # Where this agent lives on disk (T210) — shown on the CRM device card so the
        # user knows which checkout a machine runs (own folder vs the mono repo).
        "root": str(ROOT),
        "checks": checks,
        # W122: capacity signals for the CRM's scheduling — top-level (not inside
        # `checks`) so the existing per-check UI rendering is untouched.
        "memory": _memory(),
        "chrome": _chrome(),
        "load": _load(),
        "processes": _processes(),
    }
