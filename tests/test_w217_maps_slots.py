"""W217 (CRM T1814, owner 2026-12-12): Maps 24x7 — a machine with spare RAM + CPU runs more than one Maps
(discovery) job at once, each on its own Chrome profiles; without headroom it stays at one Maps job.

  * `lanes.maps_slots()`: `MAPS_SLOTS__<DEVICE>` > `MAPS_SLOTS` > 2, clamp 1..4.
  * `server.maps_headroom`: RAM (>= 3 GB free or < 75 % used) AND CPU < 75 %; unknown = no.
  * `Worker.capacity()`: `maps_free` / `discovery_free` / `lane_slots.discovery.cap` follow the headroom.
  * `Worker._tick`: two discovery jobs start together with headroom, one without; distinct profile slots.
  * `maps.collector_profile_dir` / `opener_profile_dir`: slot 1 = the old dirs, slot N = `-N` dirs.
"""
from __future__ import annotations

import threading

from webscraper import lanes as L
from webscraper import maps as maps_mod
from webscraper import server as server_mod
from webscraper.config import settings
from webscraper.store import Store


# ── setting + clamp ──────────────────────────────────────────────────────────────────
def test_maps_slots_setting_and_clamp(monkeypatch):
    monkeypatch.setattr(L, "_device_env", lambda name: None)
    assert L.maps_slots() == 2                                  # default
    monkeypatch.setenv("MAPS_SLOTS", "3")
    assert L.maps_slots() == 3
    monkeypatch.setenv("MAPS_SLOTS", "9")
    assert L.maps_slots() == 4                                  # clamp high
    monkeypatch.setenv("MAPS_SLOTS", "0")
    assert L.maps_slots() == 1                                  # clamp low
    monkeypatch.setenv("MAPS_SLOTS", "junk")
    assert L.maps_slots() == 2
    monkeypatch.setattr(L, "_device_env", lambda name: "1" if name == "MAPS_SLOTS" else None)
    monkeypatch.setenv("MAPS_SLOTS", "4")
    assert L.maps_slots() == 1                                  # the CRM per-device setting wins


# ── headroom ─────────────────────────────────────────────────────────────────────────
def test_headroom_thresholds():
    h = server_mod.maps_headroom
    assert h({"available_mb": 4000, "used_pct": 80}, 50) is True      # >= 3 GB free
    assert h({"available_mb": 2000, "used_pct": 70}, 50) is True      # < 75 % used
    assert h({"available_mb": 2000, "used_pct": 82}, 44) is False     # MAC today: 82 %, little free
    assert h({"available_mb": 8000, "used_pct": 47}, 80) is False     # CPU too busy
    assert h({"available_mb": 8000, "used_pct": 47}, None) is False   # CPU unknown
    assert h(None, 10) is False                                       # RAM unknown


def test_cap_now_follows_headroom(monkeypatch):
    monkeypatch.setattr(L, "maps_slots", lambda: 3)
    monkeypatch.setattr(server_mod, "last_memory", lambda: {"available_mb": 9000, "used_pct": 40})
    monkeypatch.setattr(server_mod, "_cpu_now", lambda: 30.0)
    assert server_mod.maps_cap_now(1) == 3
    monkeypatch.setattr(server_mod, "_cpu_now", lambda: 90.0)
    assert server_mod.maps_cap_now(1) == 1
    monkeypatch.setattr(L, "maps_slots", lambda: 1)
    monkeypatch.setattr(server_mod, "_cpu_now", lambda: 30.0)
    assert server_mod.maps_cap_now(0) == 1


# ── profiles ─────────────────────────────────────────────────────────────────────────
def test_profiles_distinct_per_slot():
    assert maps_mod.collector_profile_dir(1) == settings.profile_dir
    assert maps_mod.opener_profile_dir(1) == settings.profile_dir.parent / "browser-profile-open"
    assert maps_mod.collector_profile_dir(2).name == "browser-profile-2"
    assert maps_mod.opener_profile_dir(2).name == "browser-profile-open-2"
    dirs = maps_mod.maps_profile_dirs(4)
    assert len(dirs) == len(set(dirs)) == 8


def test_profiles_map_to_maps_lane_for_sysload():
    from webscraper import sysload
    prof = sysload._lane_profiles()
    for d in maps_mod.maps_profile_dirs(3):
        assert sysload.lane_of_cmd(f'chrome.exe --user-data-dir="{d}" --x', prof) == "maps"


# ── capacity + scheduling ────────────────────────────────────────────────────────────
def _setup(tmp_path, monkeypatch, *, headroom: bool):
    db_path = tmp_path / "w217.db"
    monkeypatch.setattr(server_mod, "Store", lambda *a, **kw: Store(db_path))
    monkeypatch.setattr(server_mod, "max_inflight_jobs", lambda: 6)
    monkeypatch.setattr(server_mod, "memory_blocked", lambda: False)
    monkeypatch.setattr(server_mod, "_paused_lanes_safe", lambda: set())
    monkeypatch.setattr(L, "maps_slots", lambda: 2)
    monkeypatch.setattr(server_mod, "last_memory", lambda: {"available_mb": 6000, "used_pct": 55})
    monkeypatch.setattr(server_mod, "_cpu_now", lambda: 30.0 if headroom else 92.0)
    return db_path


def _two_jobs(db_path):
    s = Store(db_path)
    ids = [s.create_job(query=q, location="x", max_places=5, delay_sec=0, phase="queued") for q in ("a", "b")]
    s.close()
    return ids


def test_capacity_offers_second_maps_job_with_headroom(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, headroom=True)
    w = server_mod.Worker()
    w._inflight[1] = None
    w._disc_jobs[1] = 1
    cap = w.capacity()
    assert cap["maps_free"] is True and cap["discovery_free"] is True
    assert cap["lane_slots"]["discovery"] == {"busy": 1, "cap": 2, "max": 2}
    w._inflight[2] = None
    w._disc_jobs[2] = 2
    cap = w.capacity()
    assert cap["maps_free"] is False and cap["discovery_free"] is False


def test_capacity_one_maps_job_without_headroom(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, headroom=False)
    w = server_mod.Worker()
    w._inflight[1] = None
    w._disc_jobs[1] = 1
    cap = w.capacity()
    assert cap["maps_free"] is False and cap["discovery_free"] is False
    assert cap["lane_slots"]["discovery"]["cap"] == 1


def _run_ticks(w, monkeypatch, n=3):
    started: list[int] = []
    release = threading.Event()

    def fake_run(job):
        started.append(int(job["id"]))
        release.wait(5)
    monkeypatch.setattr(w, "_run_job", fake_run)
    monkeypatch.setattr(w.wake, "wait", lambda timeout=None: True)
    for _ in range(n):
        w._tick()
    return started, release


def test_two_maps_jobs_run_together_with_headroom(tmp_path, monkeypatch):
    db_path = _setup(tmp_path, monkeypatch, headroom=True)
    a, b = _two_jobs(db_path)
    w = server_mod.Worker()
    started, release = _run_ticks(w, monkeypatch)
    try:
        assert set(w._disc_jobs) == {a, b}
        assert sorted(w._disc_jobs.values()) == [1, 2]              # distinct Chrome profile slots
        assert w.maps_slot_of(a) != w.maps_slot_of(b)
    finally:
        release.set()


def test_one_maps_job_without_headroom(tmp_path, monkeypatch):
    db_path = _setup(tmp_path, monkeypatch, headroom=False)
    a, b = _two_jobs(db_path)
    w = server_mod.Worker()
    started, release = _run_ticks(w, monkeypatch)
    try:
        assert list(w._disc_jobs) == [a] and w._disc_jobs[a] == 1
    finally:
        release.set()


def test_freed_slot_is_reused(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, headroom=True)
    w = server_mod.Worker()
    w._disc_jobs = {7: 1, 8: 2}
    del w._disc_jobs[7]
    assert w._free_maps_slot() == 1
    assert w._disc_job == 8                                         # pre-W217 compat view
