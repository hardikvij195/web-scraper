"""T1816 (W218) — Maps search ledger, waste pruning and multi-machine squares for ONE collection run.

`GridRun` is handed to `maps._collect_links` for a big circle (radius > COARSE_FIRST_MAX_KM). It owns:

  A. the global ledger (CRM `lead_gen_map_cells`, via the Edge Function action `map_cells`):
     (square, keyword) searched within `MAP_CELL_FRESH_DAYS` and not saturated = covered -> skipped
     (only on `unique_new` jobs, which do not want known places anyway; `force_recheck` on the job
     turns it off). A fresh SATURATED record skips straight to the four child squares. Every finished
     search is recorded (batched).
  B. pruning inside the job: empty squares (the job's lead keyword found nothing inside the square ->
     the other keywords skip it), keyword novelty (a keyword whose last K searches added < MIN % new
     places is dropped), density-first order (squares with known business density first, known-empty
     last), early stop (the last M squares added nothing new and every square left is low-density ->
     the rest is recorded `deferred` in the ledger, never lost).
  C. shards (CRM `lead_gen_job_cells`): the job's squares are claimed a few at a time with a lease, so
     helper machines can search other squares of the same job; their cards come back to the owner.

Every cloud call is best-effort: `call(op, **kw)` returning None (old Edge Function / no CRM / error)
switches that feature off and the run behaves exactly like before (local plan, no skips).
All logic here is pure Python (tested in tests/test_w218_map_grid.py); Playwright stays in maps.py.
"""
from __future__ import annotations

import logging
import os
import time
from collections import deque
from typing import Callable

from webscraper import grid

log = logging.getLogger(__name__)

Call = Callable[..., "dict | None"]

#: Set by agent.py to `CrmCloud.map_cells` (W218). None = no CRM: the grid still snaps + prunes in the job.
CLOUD_CALL: "Call | None" = None


def _env_num(name: str, default: float) -> float:
    try:
        v = os.getenv(name)
        return float(v) if v not in (None, "") else default
    except ValueError:
        return default


def _env_on(name: str, default: bool) -> bool:
    v = (os.getenv(name) or "").strip().lower()
    return default if not v else v not in ("0", "false", "off", "no")


def settings_snapshot() -> dict:
    """Knobs (CRM `lead_gen_settings` -> env, upper-cased by agent.py)."""
    return {
        "grid": _env_on("MAP_GRID", True),
        "fresh_days": _env_num("MAP_CELL_FRESH_DAYS", 30),
        "empty_prune": _env_on("MAP_EMPTY_PRUNE", True),
        "novelty_window": int(_env_num("MAP_KW_NOVELTY_WINDOW", 8)),
        "novelty_min": _env_num("MAP_KW_NOVELTY_MIN_PCT", 2) / 100.0,
        "stop_after": int(_env_num("MAP_STOP_AFTER_EMPTY_CELLS", 12)),
        "low_density": _env_num("MAP_LOW_DENSITY_FOUND", 5),
        "shard_min": int(_env_num("MAP_SHARD_MIN_SEARCHES", 200)),
        "shard_batch": int(_env_num("MAP_SHARD_BATCH", 3)),
        "lease_min": int(_env_num("MAP_SHARD_LEASE_MIN", 30)),
    }


class KeywordNovelty:
    """Drops a keyword whose last `window` searches returned >= `window` cards in total but fewer than
    `min_ratio` of them were new to the job (it keeps returning the same shops). Protected keywords
    (the lead keyword, which drives empty-square pruning) are never dropped."""

    def __init__(self, window: int = 8, min_ratio: float = 0.02, protect: set[str] | None = None):
        self.window = max(1, int(window))
        self.min_ratio = float(min_ratio)
        self.protect = set(protect or ())
        self.hist: dict[str, deque] = {}
        self.dropped: dict[str, str] = {}

    def add(self, q: str, found: int, new: int) -> str | None:
        """Record one search; returns the drop reason when this search made `q` drop."""
        if q in self.dropped:
            return None
        h = self.hist.setdefault(q, deque(maxlen=self.window))
        h.append((int(found), int(new)))
        if q in self.protect or len(h) < self.window or self.min_ratio <= 0:
            return None
        f = sum(x[0] for x in h)
        n = sum(x[1] for x in h)
        if f >= self.window and n / f < self.min_ratio:
            why = f"last {self.window} searches: {n} new of {f} found ({100.0 * n / f:.1f}% < {100 * self.min_ratio:.0f}%)"
            self.dropped[q] = why
            return why
        return None


def density_order(cells: list[str], ctr: tuple[float, float], max_found: dict[str, int]) -> list[str]:
    """Squares with known business density first (own ledger max + 1/4 of the neighbours'), then
    unknown squares centre-out, known-empty squares (searched, never found anything) last."""
    def score(c: str) -> float:
        own = max_found.get(c)
        nb = sum(max_found.get(n, 0) for n in grid.neighbours(c))
        return (own or 0) + 0.25 * nb

    def key(c: str):
        la, lo = grid.center(c)
        known_empty = max_found.get(c) == 0 and score(c) == 0
        return (1 if known_empty else 0, -score(c), grid._hav(ctr[0], ctr[1], la, lo))
    return sorted(cells, key=key)


class GridRun:
    def __init__(self, *, ctr: tuple[float, float], radius_km: float, tile_km: float, queries: list[str],
                 call: Call | None, job_id: int | None, device: str, unique_new: bool,
                 emit: Callable[[str, dict], None] | None = None, helper: bool = False,
                 opts: dict | None = None, cells: list[str] | None = None):
        self.o = {**settings_snapshot(), **(opts or {})}
        self.ctr, self.radius_km = ctr, float(radius_km)
        self.level = grid.level_for_tile(tile_km)
        self.tk = grid.view_radius_km(self.level)
        self.queries = [q for q in queries if q] or [""]
        self.lead = self.queries[0]
        self.call = call if job_id is not None else None
        self.job_id, self.device = job_id, device
        self.unique_new = unique_new
        self.emit = emit or (lambda k, d: None)
        self.helper = helper
        self.cells = cells if cells is not None else grid.cells_covering(ctr, self.radius_km, self.level)
        self.cid_at: dict[tuple[float, float], str] = {grid.center(c): c for c in self.cells}
        self.rows: dict[tuple[str, str], dict] = {}       # (cell, keyword_norm) -> ledger row
        self.max_found: dict[str, int] = {}
        self.ledger_ok = self.call is not None
        self.force = False
        self.shard_flag: bool | None = None
        self.shard = False
        self.empty: set[str] = set()
        self.novelty = KeywordNovelty(self.o["novelty_window"], self.o["novelty_min"], {self.lead})
        self.cell_new: dict[str, int] = {}
        self.zero_streak = 0
        self.pending: list[dict] = []
        self.helper_cards: dict[str, list[dict]] = {}
        self.claimed: list[str] = []
        self.done_cells: set[str] = set()
        self.stats = {"ledger_skips": 0, "empty_skips": 0, "novelty_skips": 0, "searches": 0,
                      "recorded": 0, "deferred": 0, "split_from_ledger": 0}

    # ---- cloud --------------------------------------------------------------------------
    def _call(self, op: str, **kw) -> dict | None:
        if self.call is None:
            return None
        try:
            r = self.call(op, job_id=self.job_id, **kw)
            return r if isinstance(r, dict) and not r.get("error") else None
        except Exception:                                          # noqa: BLE001 - best-effort
            log.debug("map_cells %s failed", op, exc_info=True)
            return None

    def load(self) -> None:
        """One status read for the job's squares (chunks of 500) + the job's force/shard flags."""
        if not self.ledger_ok:
            return
        kws = sorted({grid.keyword_norm(q) for q in self.queries})
        for i in range(0, len(self.cells), 500):
            r = self._call("status", cell_ids=self.cells[i:i + 500], keywords=kws,
                           max_age_days=self.o["fresh_days"])
            if r is None:
                self.ledger_ok = False
                return
            for row in r.get("rows") or []:
                self.rows[(row["cell_id"], row["keyword_norm"])] = row
            for cid, mf in (r.get("cells") or {}).items():
                self.max_found[cid] = int(mf or 0)
            job = r.get("job") or {}
            self.force = bool(job.get("map_force_recheck"))
            self.shard_flag = job.get("map_shard")

    def plan(self) -> list[tuple[float, float]]:
        """Load the ledger, order squares density-first, decide shard mode; returns centres to search
        (empty when shard mode feeds the steps through `refill_into`)."""
        self.load()
        self.cells = density_order(self.cells, self.ctr, self.max_found)
        est = len(self.cells) * len(self.queries)
        want_shard = self.shard_flag if self.shard_flag is not None else est > self.o["shard_min"]
        if want_shard and self.ledger_ok and not self.helper:
            seed = [{"cell_id": c, "level": self.level, "lat": grid.center(c)[0], "lng": grid.center(c)[1],
                     "prio": len(self.cells) - i} for i, c in enumerate(self.cells)]
            ok = True
            for i in range(0, len(seed), 500):
                if self._call("seed", rows=seed[i:i + 500]) is None:
                    ok = False
                    break
            self.shard = ok
        if self.helper:
            self.shard = True
        self.emit("grid_plan", {"level": self.level, "cell_km": round(grid.side_km(self.level), 2),
                                "cells": len(self.cells), "keywords": len(self.queries), "ledger": self.ledger_ok,
                                "shard": self.shard, "known_cells": len(self.max_found)})
        return [] if self.shard else [grid.center(c) for c in self.cells]

    # ---- per step -----------------------------------------------------------------------
    def cid(self, c) -> str | None:
        if c is None:
            return None
        cid = self.cid_at.get((round(c[0], 6), round(c[1], 6))) or self.cid_at.get(c)
        return cid

    def skip(self, qy: str, c, tk: float, band: int) -> tuple[str | None, list[tuple]]:
        """(reason to skip this search or None, extra steps to queue instead)."""
        cid = self.cid(c)
        if cid is None:
            return None, []
        if cid in self.empty and qy != self.lead:
            self.stats["empty_skips"] += 1
            return "empty square", []
        if qy in self.novelty.dropped:
            self.stats["novelty_skips"] += 1
            return "keyword dropped (no new places)", []
        if not (self.ledger_ok and self.unique_new and not self.force):
            return None, []
        row = self.rows.get((cid, grid.keyword_norm(qy)))
        lead_row = self.rows.get((cid, grid.keyword_norm(self.lead)))
        if (self.o["empty_prune"] and lead_row and lead_row.get("fresh") and lead_row.get("status") == "empty"):
            self.empty.add(cid)
            self.stats["ledger_skips"] += 1
            return "empty square (ledger)", []
        if not row or not row.get("fresh") or row.get("status") not in ("done", "empty"):
            return None, []
        self.stats["ledger_skips"] += 1
        if row.get("saturated"):
            self.stats["split_from_ledger"] += 1
            return "searched, saturated (ledger) -> children", self.kids(c, tk, band, [qy])
        return "searched within %sd (ledger)" % int(self.o["fresh_days"]), []

    def kids(self, c, tk: float, band: int, sat: list[str]) -> list[tuple]:
        cid = self.cid(c)
        if cid is None:
            return []
        out = []
        for k in grid.children(cid):
            if not grid.touches_circle(k, self.ctr, self.radius_km):
                continue
            kc = grid.center(k)
            self.cid_at[kc] = k
            out.extend((q, kc, tk / 2.0, band) for q in sat)
        return out

    def after_search(self, qy: str, c, cards: list, fresh: list, saturated: bool) -> None:
        cid = self.cid(c)
        if cid is None:
            return
        self.stats["searches"] += 1
        inside = sum(1 for cd in cards if grid.contains(cid, getattr(cd, "lat", None), getattr(cd, "lng", None)))
        empty = qy == self.lead and inside == 0 and self.o["empty_prune"]
        if empty:
            self.empty.add(cid)
        self.cell_new[cid] = self.cell_new.get(cid, 0) + len(fresh)
        why = self.novelty.add(qy, len(cards), len(fresh))
        if why:
            self.emit("keyword_dropped", {"keyword": qy, "why": why})
        if self.helper and fresh:
            self.helper_cards.setdefault(cid, []).extend(
                {"href": f.href, "name": f.name, "rating": f.rating, "reviews": f.reviews_count,
                 "lat": f.lat, "lng": f.lng} for f in fresh)
        self._record(cid, qy, "empty" if empty else "done", len(cards), inside, len(fresh), saturated)

    def _record(self, cid: str, qy: str, status: str, found: int = 0, inside: int | None = None,
                new: int = 0, saturated: bool = False) -> None:
        if not self.ledger_ok:
            return
        la, lo = grid.center(cid)
        self.pending.append({"cell_id": cid, "keyword_norm": grid.keyword_norm(qy), "level": grid.parse(cid)[0],
                             "lat": la, "lng": lo, "status": status, "found": found, "in_cell": inside,
                             "new": new, "saturated": bool(saturated), "device": self.device})
        if len(self.pending) >= 25:
            self.flush()

    def flush(self) -> None:
        while self.pending and self.ledger_ok:
            part, self.pending = self.pending[:200], self.pending[200:]
            if self._call("record", rows=part) is None:
                log.debug("ledger record failed — %d rows dropped", len(part))
                return
            self.stats["recorded"] += len(part)

    # ---- per square ---------------------------------------------------------------------
    def low_density(self, cid: str) -> bool:
        return (self.max_found.get(cid) or 0) < self.o["low_density"]

    def cell_done(self, c, rest: list[tuple]) -> bool:
        """The square's last keyword ran. Returns True when the run should stop early (rest deferred)."""
        cid = self.cid(c)
        if cid is None or cid in self.done_cells:
            return False
        self.done_cells.add(cid)
        if self.shard:
            cards = self.helper_cards.pop(cid, [])
            self._call("complete", rows=[{"cell_id": cid, "status": "done", "cards": cards}])
        if cid in self.cell_new:                                  # only squares actually searched count
            self.zero_streak = 0 if self.cell_new[cid] else self.zero_streak + 1
        m = self.o["stop_after"]
        if m <= 0 or self.zero_streak < m or self.helper:
            return False
        left = {self.cid(st[1]) for st in rest} - {None} - self.done_cells
        if self.shard:
            return False          # shard runs stop when the queue is empty; claims are already density-ordered
        if left and all(self.low_density(x) for x in left):
            self.defer(rest)
            self.emit("grid_early_stop", {"zero_cells": self.zero_streak, "deferred_cells": len(left)})
            return True
        return False

    def defer(self, rest: list[tuple]) -> None:
        seen = set()
        for qy, c, _tk, _b in rest:
            cid = self.cid(c)
            if cid is None or (cid, qy) in seen or cid in self.done_cells:
                continue
            seen.add((cid, qy))
            self._record(cid, qy, "deferred")
            self.stats["deferred"] += 1
        self.flush()

    # ---- shards -------------------------------------------------------------------------
    def refill_into(self, steps: list, bands: list[list[str]], on_cards: Callable[[list[dict]], None] | None = None,
                    stop: Callable[[], bool] | None = None, wait_sec: float = 20.0, max_wait_sec: float | None = None) -> bool:
        """Shard mode: claim the next squares (lease) and append their searches to `steps`. When the
        queue is empty, wait while another machine still holds a live claim, taking its cards."""
        if not self.shard:
            return False
        stop = stop or (lambda: False)
        band_of = {q: b for b, band in enumerate(bands) for q in band}
        deadline = time.monotonic() + (max_wait_sec if max_wait_sec is not None else self.o["lease_min"] * 60 + 120)
        while not stop():
            if on_cards is not None and not self.helper:
                t = self._call("take_cards")
                if t and t.get("cards"):
                    on_cards(t["cards"])
            r = self._call("claim", n=self.o["shard_batch"], lease_min=self.o["lease_min"])
            if r is None:
                self.shard = False                                  # RPC gone mid-run: stop sharding
                return False
            got = r.get("cells") or []
            if got:
                for row in got:
                    cid = row["cell_id"]
                    kc = grid.center(cid)
                    self.cid_at[kc] = cid
                    lv = grid.parse(cid)[0]
                    tk = grid.view_radius_km(lv)
                    kws = row.get("keywords") or self.queries
                    kws = [self.lead] + [q for q in kws if q != self.lead] if self.lead in kws else kws
                    steps.extend((q, kc, tk, band_of.get(q, 0)) for q in kws)
                    self.claimed.append(cid)
                return True
            if self.helper or not int(r.get("others_active") or 0) or time.monotonic() > deadline:
                return False
            time.sleep(wait_sec)
        return False

    def close(self) -> None:
        self.flush()
        self.emit("grid_done", {**self.stats, "empty_cells": len(self.empty),
                                "dropped_keywords": dict(self.novelty.dropped)})


def run_shard_helper(*, call: Call, device: str, store_path, profile_dir, headless: bool = True,
                     known_keys_fetcher=None, stop_ev=None, emit=None) -> dict:
    """W218 (C): an idle machine searches squares of ANOTHER machine's big job. Asks the CRM for a job
    with queued squares (`map_cells` op `help`), claims squares with a lease, searches them with the same
    collector as a normal job (own Store file + own Chrome profile, so it never touches the owner's or
    this machine's own jobs) and ships each square's new cards back with `complete`; the owner pulls
    them with `take_cards` into its job. Returns a summary dict ({} when there was nothing to help)."""
    import threading
    from pathlib import Path
    from webscraper import maps
    from webscraper.store import Store
    try:
        r = call("help")
    except Exception:                                          # noqa: BLE001
        return {}
    job = (r or {}).get("job") if isinstance(r, dict) else None
    if not job:
        return {}
    jid = int(job["job_id"])
    queries = [q.strip() for q in str(job.get("query") or "").split(",") if q.strip()]
    ctr = (float(job["lat"]), float(job["lng"]))
    radius = float(job["radius_km"])
    unique_new = bool(job.get("unique_new"))
    known = None
    if unique_new and known_keys_fetcher is not None:
        try:
            known = set(known_keys_fetcher(job.get("country")))
        except Exception:                                      # noqa: BLE001
            known = set()
    emit = emit or (lambda k, d: log.info("shard helper #%s %s %s", jid, k, d))
    st = Store(Path(store_path))
    local = st.create_job(query=job.get("query") or "", location=None, max_places=0, delay_sec=0,
                          phase="shard_helper", country=job.get("country"), radius_km=radius,
                          center_lat=ctr[0], center_lng=ctr[1], unique_new=unique_new)
    st.close()
    gr = GridRun(ctr=ctr, radius_km=radius, tile_km=max(2.0, radius / 8.0), queries=queries,
                 call=lambda op, **kw: call(op, **{**kw, "job_id": jid}), job_id=jid, device=device,
                 unique_new=unique_new, emit=emit, helper=True, cells=[])
    result: dict = {"error": None}
    maps._collect_links(store_path=Path(store_path), job_id=local, queries=queries, location=None,
                        limit=10**9, unlimited=True, max_places=0, headless=headless,
                        country=job.get("country") or "", emit=emit, radius_km=radius, center=ctr,
                        known_keys=known, collect_until=None, collect_target=None,
                        stop_ev=stop_ev or threading.Event(), pause_ev=threading.Event(), result=result,
                        grid_run=gr, profile_dir=Path(profile_dir))
    return {"job_id": jid, "cells": len(gr.claimed), "searches": gr.stats["searches"],
            "error": str(result.get("error") or "") or None}
