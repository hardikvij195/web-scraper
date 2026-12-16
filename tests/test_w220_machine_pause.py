"""W220 (CRM T1843): the floating button's pause - on disk, obeyed by both Maps tabs and the websites lane
within seconds (browsers closed), kept over a restart, and resumed without losing a place or a tile."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import threading
import time
from pathlib import Path

import pytest

from webscraper import agent as A
from webscraper import browser_recovery as br
from webscraper import lanes as L
from webscraper import maps, pause
from webscraper.maps import Pacing
from webscraper.models import Place
from webscraper.store import now_iso
from test_w26_discovery import _card, _fake_playwright, _job, db  # noqa: F401


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in [k for k in os.environ if k.startswith("LANE_PAUSE")]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(A, "DEVICE_NAME", "4 - DELL")
    monkeypatch.setattr(L, "PAUSE_POLL_SEC", 0.01)
    br.OPEN_PROFILES.clear()
    yield
    br.OPEN_PROFILES.clear()


def test_file_pauses_every_lane_whatever_the_crm_value(monkeypatch):
    monkeypatch.setenv("LANE_PAUSE__4 - DELL", "whatsapp")
    assert L.paused_lanes() == {"whatsapp"}
    pause.set_paused("button", False)
    assert L.paused_lanes() == {"discovery", "enrichment", "whatsapp"}
    pause.PAUSE_FILE.write_text("garbage", encoding="utf-8")
    assert L.lane_paused("discovery"), "an unreadable file still means paused"
    pause.clear()
    assert L.paused_lanes() == {"whatsapp"}


def test_crm_pause_lands_on_disk_and_crm_start_clears_it():
    pause.apply_crm(True, time.time())
    assert pause.locally_paused() and pause.info()["by"] == "crm"
    pause.apply_crm(False, time.time() + 5)
    assert not pause.locally_paused()


def test_an_older_crm_answer_or_an_unsent_click_never_undoes_the_click():
    asked = time.time() - 5
    pause.set_paused("button", True)
    pause.apply_crm(False, asked)                                  # asked before the click
    assert pause.locally_paused()
    pause.set_paused("button", False)
    pause.apply_crm(False, time.time() + 5)                        # the CRM does not know yet
    assert pause.locally_paused()


def test_unsent_click_is_pushed_and_retried():
    class Cloud:
        fail, calls = True, 0

        def self_pause(self):
            self.calls += 1
            if self.fail:
                raise RuntimeError("offline")
    c = Cloud()
    pause.push_to_crm(c)
    assert c.calls == 0
    pause.set_paused("button", False)
    pause.push_to_crm(c)
    assert pause.info()["synced"] is False
    c.fail = False
    pause.push_to_crm(c)
    assert pause.info()["synced"] is True and c.calls == 2


@pytest.mark.parametrize("press_in", ["tile", "place"])
def test_maps_pause_closes_both_browsers_and_resume_loses_nothing(db, monkeypatch, tmp_path, press_in):  # noqa: F811
    _fake_playwright(monkeypatch, tmp_path)
    jid = _job(db)
    paused = threading.Event()
    pressed = {"done": False}
    work: list[str] = []
    tiles: list[str] = []

    def press(where):
        if where == press_in and not pressed["done"]:
            pressed["done"] = True
            paused.set()

    def fake_collect(page, want, on_progress=None):
        work.append("tile")
        if len(tiles) == 1:
            press("tile")
        on_progress(0)                                            # raises while paused
        i = len(tiles) + 1
        tiles.append(f"t{i}")
        return [_card(f"ChIJt{i}a"), _card(f"ChIJt{i}b")]

    def fake_scrape(page, href, job_id, country):
        work.append("place")
        press("place")
        return Place(job_id=job_id, place_key=href.split("!19s")[1], name="X", scraped_at=now_iso())

    monkeypatch.setattr(maps, "collect_place_links", fake_collect)
    monkeypatch.setattr(maps, "scrape_place", fake_scrape)
    s = db()
    out: dict = {}

    def run():
        st = db()
        out["saved"] = maps.run_scrape(
            st, jid, "cafe, bakery, dentist, gym", "Pune", 0, Pacing(delay_sec=0.001, pause_every=0), headless=True,
            country="IN", is_paused=paused.is_set,
            wait_if_paused=lambda: [time.sleep(0.01) for _ in iter(paused.is_set, False)])
        st.close()
    th = threading.Thread(target=run, daemon=True)
    th.start()
    end = time.monotonic() + 10
    while not (paused.is_set() and not br.OPEN_PROFILES):
        assert time.monotonic() < end, f"browsers still open: {br.OPEN_PROFILES}"
        time.sleep(0.02)
    time.sleep(0.2)
    n = len(work)
    time.sleep(1.5)
    assert len(work) == n, "work went on during the pause"
    assert not br.OPEN_PROFILES and th.is_alive()
    paused.clear()
    th.join(20)
    assert not th.is_alive()
    assert out["saved"] == 8 and s.count_places_detailed(jid) == 8 and len(tiles) == 4
    s.close()


def test_stop_while_paused_ends_the_run(db, monkeypatch, tmp_path):  # noqa: F811
    _fake_playwright(monkeypatch, tmp_path)
    jid = _job(db)
    monkeypatch.setattr(maps, "collect_place_links", lambda *a, **k: [_card("ChIJz")])
    stop = threading.Event()
    s = db()
    threading.Timer(0.5, stop.set).start()
    t0 = time.monotonic()
    maps.run_scrape(s, jid, "cafe", "Pune", 0, Pacing(delay_sec=0.001, pause_every=0), headless=True, country="IN",
                    is_paused=lambda: True, should_stop=stop.is_set, wait_if_paused=lambda: stop.wait(5))
    assert time.monotonic() - t0 < 6 and s.get_job(jid)["status"] == "stopped"
    s.close()


def test_websites_batch_is_cut_and_the_rest_stays_pending(monkeypatch):
    from webscraper import enrich
    monkeypatch.setattr(enrich, "STOP_GRACE_SEC", 0.2)
    stop = threading.Event()
    written = []

    class S:
        def update_enrichment(self, job, key, fields):
            written.append(key)

    async def slow(*a, **k):
        stop.set()
        await asyncio.sleep(30)
    monkeypatch.setattr(enrich, "crawl_site", slow)
    rows = [{"job_id": 1, "place_key": f"k{i}", "website": f"https://s{i}.example", "whatsapp_source": "maps_link"}
            for i in range(6)]
    t0 = time.monotonic()
    asyncio.run(enrich.enrich_places(S(), rows, 2, "IN", None, stop.is_set))
    assert time.monotonic() - t0 < 5 and written == []


def test_paused_machine_never_fails_its_waiting_jobs(monkeypatch):
    class Conn:
        def execute(self, *a):
            return self

        def fetchall(self):
            return [{"id": 1, "cloud_id": 9, "created_at": "2026-01-01T00:00:00+00:00"}]

    class S:
        conn = Conn()

        def update_job(self, *a, **k):
            raise AssertionError("a waiting job was failed")
    monkeypatch.setattr(A, "_UNSTARTED_HOLD", [0.0])
    pause.set_paused("button", True)
    A._fail_unstarted(None, S(), "crm", None)
    pause.clear()
    A._fail_unstarted(None, S(), "crm", None)                     # full grace after Start
    with pytest.raises(AssertionError):
        A._UNSTARTED_HOLD[0] = 0.0
        A._fail_unstarted(None, S(), "crm", None)


def _control(tmp_path, answers):
    p = Path(__file__).resolve().parents[1] / "scripts" / "floating-control" / "floating_mac.py"
    spec = importlib.util.spec_from_file_location("floating_mac", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "device_name").write_text("2 - MAC", encoding="utf-8")
    calls = []

    def post(_t, action):
        calls.append(action)
        r = answers[action]
        if isinstance(r, Exception):
            raise r
        return r
    return m, m.Control(tmp_path, post), calls


def _pump(c):
    end = time.monotonic() + 3
    while c.results.empty():
        assert time.monotonic() < end
        time.sleep(0.01)
    return c.pump()


def test_mac_button_shows_what_the_machine_really_does(tmp_path):
    ans = {"self_state": {"paused": False, "running_jobs": 2}, "self_pause": {"paused": True, "running_jobs": 2},
           "self_resume": {"paused": False, "running_jobs": 2}}
    m, c, calls = _control(tmp_path, ans)

    def agent(working):
        c.state_file.write_text(json.dumps({"ts": time.time(), "working": working}), encoding="utf-8")
    c.poll()
    _pump(c)
    assert c.state == m.UNKNOWN, "no agent running: never green"
    agent(4)
    c.evaluate()
    assert c.state == m.RUNNING
    c.click_stop()
    assert c.state == m.STOPPING and c.unsynced()
    _pump(c)
    assert c.pause_file.exists() and not c.unsynced()
    agent(0)
    c.evaluate()
    assert c.state == m.STOPPED
    c.click_start()
    _pump(c)
    assert not c.pause_file.exists() and c.state == m.RUNNING
    assert calls == ["self_state", "self_pause", "self_resume"]


def test_mac_button_offline_stop_still_stops_and_is_sent_later(tmp_path):
    ans = {"self_pause": RuntimeError("no internet"), "self_resume": RuntimeError("no internet")}
    m, c, calls = _control(tmp_path, ans)
    c.click_stop()
    assert "Stopped on this machine" in _pump(c) and c.state == m.STOPPED and c.unsynced()
    c.click_start()
    assert "Nothing was changed" in _pump(c) and c.pause_file.exists()
    ans["self_pause"] = {"paused": True, "running_jobs": 0}
    c.poll()
    _pump(c)
    assert calls[-1] == "self_pause" and not c.unsynced()
