"""W218 (CRM T1816) — global Maps grid, ledger skips, empty-square pruning, keyword novelty, shards."""
from dataclasses import dataclass

from webscraper import grid
from webscraper.ledger import GridRun, KeywordNovelty, density_order

LAKELAND = (28.0395, -81.9498)
TAMPA = (27.9506, -82.4572)
OPTS = {"fresh_days": 30, "empty_prune": True, "novelty_window": 4, "novelty_min": 0.02,
        "stop_after": 3, "low_density": 5, "shard_min": 200, "shard_batch": 2, "lease_min": 30}


@dataclass
class Card:
    href: str
    lat: float | None = None
    lng: float | None = None
    name: str | None = None
    rating: float | None = None
    reviews_count: int | None = None


def test_same_square_has_same_id_in_every_job():
    a = set(grid.cells_covering(LAKELAND, 50, 0))
    b = set(grid.cells_covering(TAMPA, 50, 0))
    shared = a & b
    assert shared, "overlapping circles must share squares"
    pt = (28.0, -82.2)                                 # between the two towns
    cid = grid.cell_of(*pt, 0)
    assert cid in a and cid in b
    assert grid.contains(cid, *pt)
    assert grid.cell_of(*grid.center(cid), 0) == cid


def test_children_are_the_four_quarters():
    cid = grid.cell_of(-33.8688, 151.2093, 1)
    kids = grid.children(cid)
    assert len(kids) == 4
    for k in kids:
        assert grid.parent(k) == cid
        assert grid.cell_of(*grid.center(k), 1) == cid      # each child's centre lies in the parent
    assert len(set(grid.neighbours(cid))) == 8


def test_level_for_tile_and_keyword_norm():
    assert grid.level_for_tile(6.25) == 0                 # 50 km job -> ~14 km squares
    assert grid.level_for_tile(3.125) == 1                # 25 km job -> ~7 km squares
    assert grid.keyword_norm("  Tire-Shop ,  ") == grid.keyword_norm("tire shop")


def _run(call=None, unique_new=True, opts=None, **kw):
    return GridRun(ctr=LAKELAND, radius_km=50, tile_km=6.25, queries=["tire shop", "tire dealer", "brake shop"],
                   call=call, job_id=1 if call else None, device="T", unique_new=unique_new,
                   opts={**OPTS, **(opts or {})}, **kw)


def test_ledger_skips_fresh_searched_square_and_records():
    sent = []
    cid = grid.cells_covering(LAKELAND, 50, 0)[0]

    def call(op, **kw):
        if op == "status":
            return {"rows": [{"cell_id": cid, "keyword_norm": "tire dealer", "status": "done", "fresh": True,
                              "saturated": False, "found": 20}], "cells": {cid: 20}, "job": {}}
        if op == "record":
            sent.extend(kw["rows"])
            return {"ok": True}
        return None                                    # seed unavailable -> no shard
    g = _run(call)
    g.plan()
    c = grid.center(cid)
    assert g.skip("tire dealer", c, g.tk, 0)[0].startswith("searched within")
    assert g.skip("brake shop", c, g.tk, 0)[0] is None
    g.after_search("brake shop", c, [Card("a", *c)], [Card("a", *c)], False)
    g.close()
    assert sent and sent[0]["cell_id"] == cid and sent[0]["keyword_norm"] == "brake shop"
    # a non-unique job still searches (it wants the known places too)
    g2 = _run(call, unique_new=False)
    g2.plan()
    assert g2.skip("tire dealer", c, g2.tk, 0)[0] is None


def test_saturated_ledger_row_goes_to_children():
    cid = grid.cells_covering(LAKELAND, 50, 0)[0]

    def call(op, **kw):
        if op == "status":
            return {"rows": [{"cell_id": cid, "keyword_norm": "tire shop", "status": "done", "fresh": True,
                              "saturated": True}], "cells": {}, "job": {}}
        return None
    g = _run(call)
    g.plan()
    why, extra = g.skip("tire shop", grid.center(cid), g.tk, 0)
    assert "children" in why and len(extra) == 4 and all(st[0] == "tire shop" for st in extra)


def test_empty_square_prunes_other_keywords():
    g = _run()
    g.plan()
    c = grid.center(g.cells[0])
    far = Card("x", c[0] + 1.0, c[1])                  # outside the square
    g.after_search("tire shop", c, [far], [], False)
    assert g.skip("tire dealer", c, g.tk, 0)[0] == "empty square"
    assert g.skip("tire shop", c, g.tk, 1)[0] is None   # the lead keyword itself is never pruned


def test_keyword_novelty_drops_repeating_keyword():
    kn = KeywordNovelty(window=4, min_ratio=0.02, protect={"lead"})
    for _ in range(3):
        assert kn.add("dealer", 27, 0) is None
    assert kn.add("dealer", 27, 0)                     # 4th search: 0 new of 108 -> dropped
    for _ in range(6):
        kn.add("lead", 27, 0)
    assert "lead" not in kn.dropped
    for _ in range(4):
        kn.add("rural", 0, 0)                          # nothing found at all: left to empty pruning
    assert "rural" not in kn.dropped


def test_density_first_and_early_stop_defers():
    cells = grid.cells_covering(LAKELAND, 50, 0)
    dense, empty = cells[-1], cells[0]
    order = density_order(cells, LAKELAND, {dense: 80, empty: 0})
    assert order[0] == dense and order[-1] == empty
    recorded = []

    def call(op, **kw):
        if op == "status":
            return {"rows": [], "cells": {}, "job": {}}
        if op == "record":
            recorded.extend(kw["rows"])
            return {"ok": True}
        return None
    g = _run(call)
    centers = g.plan()
    steps = [(q, c, g.tk, 0) for c in centers for q in g.queries]
    stopped_at = None
    for i, c in enumerate(centers):
        for q in g.queries:
            g.after_search(q, c, [Card(f"{i}{q}", *c)], [], False)
        if g.cell_done(c, steps[(i + 1) * len(g.queries):]):
            stopped_at = i
            break
    assert stopped_at == 2                             # stop_after=3 squares with 0 new
    g.close()
    deferred = [r for r in recorded if r["status"] == "deferred"]
    assert len(deferred) == (len(centers) - 3) * len(g.queries)


def test_shard_claim_and_fallback():
    calls = []
    cid = grid.cells_covering(LAKELAND, 50, 0)[0]

    def call(op, **kw):
        calls.append(op)
        if op == "status":
            return {"rows": [], "cells": {}, "job": {}}
        if op == "seed":
            return {"ok": True}
        if op == "claim":
            return {"cells": [{"cell_id": cid}] if calls.count("claim") == 1 else [], "others_active": 0}
        return {"ok": True}
    g = _run(call, opts={"shard_min": 10})
    assert g.plan() == [] and g.shard
    steps: list = []
    assert g.refill_into(steps, [g.queries])
    assert [s[0] for s in steps] == g.queries and steps[0][1] == grid.center(cid)
    assert not g.refill_into(steps, [g.queries])      # queue empty, nobody else active -> done
    # no CRM (old Edge Function / tenant): the local plan, no shard, no skips
    g2 = _run(None)
    centers = g2.plan()
    assert centers and not g2.shard and not g2.ledger_ok
    assert not g2.refill_into([], [g2.queries])
    # RPC missing (call returns None) -> also local
    g3 = _run(lambda op, **kw: None)
    assert g3.plan() and not g3.shard
