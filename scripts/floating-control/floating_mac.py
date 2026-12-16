"""The floating stop / start button on the Mac (CRM T1843): the twin of FloatingControl.cs, same look and
behaviour. A 48 pt round always-on-top draggable button on every Space and over full-screen apps.
  GREEN = jobs run on this machine, AMBER = stopping, RED = stopped, GREY = CRM / agent not reachable.
Started by the agent (webscraper/floating.py), so it comes back at every login with the launchd job.
PyObjC only (free, in requirements.txt). `Control` holds all the logic and has no AppKit in it, so the tests
run it anywhere; the AppKit part below only draws and passes clicks on."""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

VERSION = "2.0.0"
UNKNOWN, RUNNING, STOPPING, STOPPED = "UNKNOWN", "RUNNING", "STOPPING", "PAUSED"
POLL_SEC = 30.0
AGENT_DEAD_SEC = 90.0


def read_env(path: Path) -> dict[str, str]:
    """Same rules as scripts/start-agent.sh / FloatingControl.cs."""
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        t = line.strip().removeprefix("export ").strip()
        if not t or t.startswith("#") or "=" not in t:
            continue
        k, v = (x.strip() for x in t.split("=", 1))
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k] = v
    return out


class Control:
    """State + CRM calls. One network call at a time on a worker thread; `pump()` (UI thread) applies the
    answers. `post(target, action) -> dict` can be replaced by a test."""

    def __init__(self, root: Path, post=None) -> None:
        self.root = root
        self.data = root / "data"
        self.pause_file = self.data / "agent.paused"
        self.state_file = self.data / "agent.state.json"
        self.status_file = self.data / "floating-control.status.json"
        self.log_file = self.data / "floating-control.log"
        self.post = post or self._post
        self.state, self.detail = UNKNOWN, "checking..."
        self.crm_known = self.crm_paused = False
        self.crm_err = ""
        self.jobs = 0
        self.busy = False
        self.queued: str | None = None
        self.results: queue.Queue = queue.Queue()
        self.last_logged = ""
        self.device = self.target()["device"]

    # -- files ------------------------------------------------------------------
    def target(self) -> dict[str, str]:
        env = read_env(self.root / ".env")

        def val(name: str) -> str:
            return os.getenv(name) or env.get(name, "")
        base = val("CRM_FUNCTIONS_URL")
        if not base:
            supa = val("VITE_SUPABASE_URL")
            base = (supa.rstrip("/") if supa else "https://fyfhkjxewzbyxdwspkuc.supabase.co") + "/functions/v1"
        try:
            device = (self.data / "device_name").read_text(encoding="utf-8").strip()
        except OSError:
            device = ""
        return {"token": val("CRM_AGENT_TOKEN") or val("AGENT_TOKEN"), "url": base.rstrip("/") + "/lead-finder-agent",
                "device": device or val("LEAD_FINDER_DEVICE") or os.uname().nodename}

    def log(self, line: str) -> None:
        try:
            if self.log_file.exists() and self.log_file.stat().st_size > 200_000:
                self.log_file.write_text("", encoding="utf-8")
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
        except OSError:
            pass

    def _json(self, path: Path) -> dict:
        try:
            d = json.loads(path.read_text(encoding="utf-8-sig"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def write_pause(self, synced: bool) -> None:
        self.data.mkdir(exist_ok=True)
        self.pause_file.write_text(json.dumps({"by": "button", "synced": synced,
                                               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
                                   encoding="utf-8")

    def unsynced(self) -> bool:
        return self.pause_file.exists() and self._json(self.pause_file).get("synced") is False

    def write_status(self, visible: bool, x: float, y: float) -> None:
        try:
            self.status_file.write_text(json.dumps({"ts": int(time.time()), "version": VERSION, "visible": visible,
                                                    "x": int(x), "y": int(y), "state": self.state}), encoding="utf-8")
        except OSError:
            pass

    # -- CRM ---------------------------------------------------------------------
    @staticmethod
    def _post(t: dict[str, str], action: str) -> dict:
        import httpx
        if not t["token"]:
            raise RuntimeError("no CRM_AGENT_TOKEN in .env")
        r = httpx.post(t["url"], json={"action": action, "device": t["device"]}, timeout=20.0,
                       headers={"X-Agent-Token": t["token"], "User-Agent": f"hvt-floating-control-mac/{VERSION}"})
        try:
            d = r.json()
        except ValueError:
            d = {}
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {d.get('error', '') if isinstance(d, dict) else ''}")
        if not isinstance(d, dict) or "paused" not in d:
            raise RuntimeError("unexpected answer from the CRM")
        return d

    def poll(self) -> None:
        # a stop the CRM has not heard about yet (clicked while offline) is sent again instead of asking
        self.call("self_pause" if self.unsynced() else "self_state", False)

    def call(self, action: str, clicked: bool) -> None:
        if self.busy:
            if clicked:
                self.queued = action
            return
        self.busy = True
        t = self.target()

        def _run() -> None:
            try:
                self.results.put((action, clicked, t, self.post(t, action), ""))
            except Exception as e:                                # noqa: BLE001 - shown to the user
                self.results.put((action, clicked, t, None, str(e) or type(e).__name__))
        threading.Thread(target=_run, daemon=True).start()

    def pump(self) -> str | None:
        """Apply one finished call. Returns a message for the user, if there is one to show."""
        try:
            action, clicked, t, r, err = self.results.get_nowait()
        except queue.Empty:
            return None
        self.busy = False
        nxt, self.queued = self.queued, None                      # a click made while this call ran
        if r is not None and action == "self_pause" and self.pause_file.exists():
            self.write_pause(True)
        if r is not None and action == "self_resume" and nxt != "self_pause":
            self.pause_file.unlink(missing_ok=True)
        self.device = t["device"]
        self.crm_known, self.crm_err = r is not None, err
        if r is not None:
            self.crm_paused = bool(r["paused"])
            self.jobs = int(r.get("running_jobs") or 0)
        self.evaluate(action)
        if nxt:
            self.call(nxt, True)
            return None
        if err and clicked:
            if action == "self_pause":
                return (f"Stopped on this machine.\n\nThe CRM could not be reached ({err}). "
                        "It is told as soon as it answers again.")
            return f"Could not reach the CRM:\n{err}\n\nNothing was changed. Try again."
        return None

    def click_stop(self) -> None:
        try:
            self.write_pause(False)
        except OSError as e:
            self.log(f"could not write agent.paused: {e}")
        self.evaluate("click stop")
        self.call("self_pause", True)

    def click_start(self) -> None:
        self.log("click start")
        self.call("self_resume", True)

    def evaluate(self, action: str = "local") -> bool:
        """What this machine really does: the pause file, the agent's own report, then the CRM.
        True when the state (= the colour) changed."""
        was = self.state
        paused = self.pause_file.exists() or (self.crm_known and self.crm_paused)
        a = self._json(self.state_file)
        try:
            alive, working = time.time() - float(a["ts"]) < AGENT_DEAD_SEC, int(a["working"])
        except (KeyError, TypeError, ValueError):
            alive, working = False, 0
        jobs = f"{self.jobs} job{'' if self.jobs == 1 else 's'}"
        if paused and alive and working > 0:
            self.state, self.detail = STOPPING, "STOPPING - finishing the lead in hand, closing the browsers"
        elif paused:
            self.state = STOPPED
            self.detail = f"STOPPED - {jobs} waiting on this machine" + (" (CRM not told yet)" if self.unsynced() else "")
        elif not alive:
            self.state = UNKNOWN
            self.detail = "the Lead Finder agent is not running on this machine (or is restarting)"
        elif not self.crm_known:
            self.state = UNKNOWN
            self.detail = f"CRM not reachable ({self.crm_err})" if self.crm_err else "checking..."
        else:
            self.state, self.detail = RUNNING, f"RUNNING - {jobs} in progress"
        key = ("" if action in ("local", "self_state") else action) + self.state + self.detail
        if key != self.last_logged:
            self.last_logged = key
            self.log(f"{action} -> {self.device}: {self.detail}" + (f" [{self.crm_err}]" if self.crm_err else ""))
        return was != self.state


def main() -> int:
    import fcntl

    import objc
    from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication, NSApplicationActivationPolicyAccessory,
                        NSBackingStoreBuffered, NSBezierPath, NSColor, NSEvent, NSFont, NSFontAttributeName,
                        NSForegroundColorAttributeName, NSMenu, NSMenuItem, NSPanel, NSScreen, NSStatusWindowLevel,
                        NSView, NSWindowCollectionBehaviorCanJoinAllSpaces,
                        NSWindowCollectionBehaviorFullScreenAuxiliary, NSWindowCollectionBehaviorStationary)
    from Foundation import NSMakePoint, NSMakeRect, NSObject, NSRunLoop, NSRunLoopCommonModes, NSString, NSTimer

    root = Path(sys.argv[sys.argv.index("--root") + 1]) if "--root" in sys.argv else Path(__file__).resolve().parents[2]
    ctl = Control(root)
    lock = open(ctl.data / "floating-control.lock", "w")          # noqa: SIM115 - held for the process' life
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0                                                  # one button per machine
    pos_file = ctl.data / "floating-control.json"
    size = 48.0
    borderless_nonactivating = 1 << 7
    colours = {RUNNING: (34, 160, 72), STOPPING: (217, 119, 6), STOPPED: (214, 48, 49), UNKNOWN: (128, 128, 128)}

    def start_point():
        wa = NSScreen.mainScreen().visibleFrame()
        x, y = wa.origin.x + wa.size.width - size - 24, wa.origin.y + 120
        try:
            d = json.loads(pos_file.read_text(encoding="utf-8"))
            for s in NSScreen.screens():                          # only if it is still on a screen
                f = s.visibleFrame()
                if (f.origin.x <= d["x"] <= f.origin.x + f.size.width - size
                        and f.origin.y <= d["y"] <= f.origin.y + f.size.height - size):
                    x, y = d["x"], d["y"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return x, y

    class DotView(NSView):
        def acceptsFirstMouse_(self, _event):
            return True

        def drawRect_(self, _rect):
            red, green, blue = colours[ctl.state]
            NSColor.colorWithCalibratedWhite_alpha_(0, 0.27).set()
            NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(0.5, 0.5, size - 1, size - 1)).fill()
            ring = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(3, 3, size - 6, size - 6))
            NSColor.colorWithSRGBRed_green_blue_alpha_(red / 255, green / 255, blue / 255, 1).set()
            ring.fill()
            NSColor.colorWithCalibratedWhite_alpha_(1, 0.92).set()
            ring.setLineWidth_(2)
            ring.stroke()
            NSColor.whiteColor().set()
            c, u = size / 2, size / 6
            if ctl.state == RUNNING:                              # play triangle
                p = NSBezierPath.bezierPath()
                p.moveToPoint_(NSMakePoint(c - u * 0.7, c - u))
                p.lineToPoint_(NSMakePoint(c - u * 0.7, c + u))
                p.lineToPoint_(NSMakePoint(c + u * 1.1, c))
                p.closePath()
                p.fill()
            elif ctl.state in (STOPPED, STOPPING):                # stop square
                NSBezierPath.fillRect_(NSMakeRect(c - u * 0.85, c - u * 0.85, u * 1.7, u * 1.7))
            else:
                attrs = {NSFontAttributeName: NSFont.boldSystemFontOfSize_(size / 2.6),
                         NSForegroundColorAttributeName: NSColor.whiteColor()}
                q = NSString.stringWithString_("?")
                s = q.sizeWithAttributes_(attrs)
                q.drawAtPoint_withAttributes_(NSMakePoint(c - s.width / 2, c - s.height / 2), attrs)

        def mouseDown_(self, _event):
            self.grab = NSEvent.mouseLocation()
            self.origin = self.window().frame().origin
            self.dragged = False

        def mouseDragged_(self, _event):
            m = NSEvent.mouseLocation()
            dx, dy = m.x - self.grab.x, m.y - self.grab.y
            if not self.dragged and abs(dx) < 5 and abs(dy) < 5:
                return
            self.dragged = True
            self.window().setFrameOrigin_(NSMakePoint(self.origin.x + dx, self.origin.y + dy))

        def mouseUp_(self, _event):
            if getattr(self, "dragged", False):
                o = self.window().frame().origin
                try:
                    pos_file.write_text(json.dumps({"x": int(o.x), "y": int(o.y)}), encoding="utf-8")
                except OSError:
                    pass
                return
            ui.showMenu()

        def rightMouseDown_(self, _event):
            ui.showMenu()

    class UI(NSObject):
        def setUp(self):
            x, y = start_point()
            self.panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(x, y, size, size), borderless_nonactivating, NSBackingStoreBuffered, False)
            self.panel.setOpaque_(False)
            self.panel.setBackgroundColor_(NSColor.clearColor())
            self.panel.setHasShadow_(False)
            self.panel.setHidesOnDeactivate_(False)
            self.panel.setReleasedWhenClosed_(False)
            self.panel.setLevel_(NSStatusWindowLevel)
            self.panel.setCollectionBehavior_(NSWindowCollectionBehaviorCanJoinAllSpaces
                                              | NSWindowCollectionBehaviorStationary
                                              | NSWindowCollectionBehaviorFullScreenAuxiliary)
            self.panel.setAllowsToolTipsWhenApplicationIsInactive_(True)
            self.view = DotView.alloc().initWithFrame_(NSMakeRect(0, 0, size, size))
            self.panel.setContentView_(self.view)
            self.panel.orderFrontRegardless()
            self.next_poll = 0.0
            self.ticks = 0
            self.hidden = False
            self.tick_(None)
            timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(1.0, self, "tick:", None, True)
            NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)

        def tick_(self, _timer):
            message = ctl.pump()
            if time.monotonic() >= self.next_poll and not self.hidden:
                self.next_poll = time.monotonic() + POLL_SEC
                ctl.poll()
            ctl.evaluate()
            self.refresh()
            if self.ticks % 15 == 0:
                self.report()
            self.ticks += 1
            if message:
                self.ask(message, ["OK"])

        @objc.python_method
        def refresh(self):
            if getattr(self, "drawn", None) != ctl.state:
                self.drawn = ctl.state
                self.view.setNeedsDisplay_(True)
                self.report()
            text = f"Lead Finder - {ctl.device}\n{ctl.detail}\nClick: stop / start all jobs"
            if getattr(self, "tip", None) != text:
                self.tip = text
                self.view.setToolTip_(text)

        @objc.python_method
        def report(self):
            o = self.panel.frame().origin
            # occlusionState bit 2 = macOS is really drawing the window (not covered, screen not asleep)
            ctl.write_status(bool(self.panel.isVisible()) and bool(self.panel.occlusionState() & 2), o.x, o.y)

        @objc.python_method
        def ask(self, text, buttons) -> bool:
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            a = NSAlert.alloc().init()
            a.setMessageText_(f"Lead Finder - {ctl.device}")
            a.setInformativeText_(text)
            for b in buttons:
                a.addButtonWithTitle_(b)
            a.window().setLevel_(NSStatusWindowLevel + 1)
            return a.runModal() == NSAlertFirstButtonReturn

        @objc.python_method
        def showMenu(self):
            m = NSMenu.alloc().init()
            m.setAutoenablesItems_(False)

            def add(title, sel, enabled=True):
                it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, "")
                it.setTarget_(self)
                it.setEnabled_(enabled)
                m.addItem_(it)
            add(f"{ctl.device}: {ctl.detail}", None, False)
            m.addItem_(NSMenuItem.separatorItem())
            add(f"Stop all jobs on {ctl.device}", "stopJobs:", ctl.state not in (STOPPED, STOPPING))
            add(f"Start all jobs on {ctl.device}", "startJobs:", ctl.state != RUNNING)
            add("Refresh now", "refreshNow:")
            m.addItem_(NSMenuItem.separatorItem())
            add("Hide until next login", "hideDot:")
            add("Exit", "quitDot:")
            m.popUpMenuPositioningItem_atLocation_inView_(None, NSEvent.mouseLocation(), None)

        def stopJobs_(self, _s):
            if self.ask(f"Stop all Lead Finder jobs on {ctl.device}?\n\nThe jobs stay on this machine and continue "
                        "when you start them again.", ["Stop", "Cancel"]):
                ctl.click_stop()
                self.refresh()

        def startJobs_(self, _s):
            if self.ask(f"Start all Lead Finder jobs on {ctl.device} again?", ["Start", "Cancel"]):
                ctl.click_start()

        def refreshNow_(self, _s):
            self.next_poll = 0.0

        def hideDot_(self, _s):
            self.hidden = True
            self.panel.orderOut_(None)
            self.report()
            ctl.log("hidden until next login")

        def quitDot_(self, _s):
            ctl.log("exit")
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)     # no Dock icon
    ui = UI.alloc().init()
    ui.setUp()
    ctl.log(f"floating button v{VERSION} started (pid {os.getpid()})")
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
