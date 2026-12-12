"""T1816 (W218) — one fixed, global grid of Google Maps search squares.

Every job used to tile its own circle from its own centre, so two overlapping US town jobs
(Lakeland / Tampa / Orlando) searched the same ground twice and only threw the duplicates away
AFTER the search. Here the squares are fixed for the whole planet: the same square has the same
id in every job, on every machine, which is what lets the CRM ledger (`lead_gen_map_cells`)
remember "this square was searched for this keyword on this date".

Geometry (pure, no I/O):
  * level 0 = rows of BASE_DEG degrees of latitude (~14.2 km); every level halves it, down to
    MAX_LEVEL (~0.22 km). A level-L row index is floor(lat / lat_step(L)).
  * column width = lat_step / cos(lat of the cell's LEVEL-0 row) — the cosine is frozen per level-0
    band, so the four children of a cell are exactly its four quarters at every level (a real
    quadtree) and squares are near-square on the ground at any latitude.
  * id = "L<level>:<row>:<col>". Longitude wrap at +-180 is ignored (no jobs there).
"""
from __future__ import annotations

import math
import re

BASE_DEG = 0.128                 # level-0 cell height in degrees of latitude (~14.2 km)
MAX_LEVEL = 6                    # 0.002 deg ~ 0.22 km
KM_PER_DEG = 111.32
#: a search viewport for a square covers its half-diagonal (0.707) plus a small margin
VIEW_FACTOR = 0.75


def lat_step(level: int) -> float:
    return BASE_DEG / (2 ** level)


def side_km(level: int) -> float:
    return lat_step(level) * KM_PER_DEG


def _cos_for_row(row: int, level: int) -> float:
    row0 = row >> level if row >= 0 else -((-row - 1) >> level) - 1     # floor division by 2**level
    mid = (row0 + 0.5) * BASE_DEG
    return max(0.2, math.cos(math.radians(mid)))


def lng_step(row: int, level: int) -> float:
    return lat_step(level) / _cos_for_row(row, level)


def cell_rc(lat: float, lng: float, level: int) -> tuple[int, int]:
    row = math.floor(lat / lat_step(level))
    col = math.floor(lng / lng_step(row, level))
    return row, col


def cell_id(level: int, row: int, col: int) -> str:
    return f"L{level}:{row}:{col}"


def cell_of(lat: float, lng: float, level: int) -> str:
    r, c = cell_rc(lat, lng, level)
    return cell_id(level, r, c)


_ID_RE = re.compile(r"^L(\d+):(-?\d+):(-?\d+)$")


def parse(cid: str) -> tuple[int, int, int]:
    m = _ID_RE.match(cid)
    if not m:
        raise ValueError(f"not a grid cell id: {cid!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def bounds(cid: str) -> tuple[float, float, float, float]:
    """(south, west, north, east) in degrees."""
    lv, r, c = parse(cid)
    ls, gs = lat_step(lv), lng_step(r, lv)
    return r * ls, c * gs, (r + 1) * ls, (c + 1) * gs


def center(cid: str) -> tuple[float, float]:
    s, w, n, e = bounds(cid)
    return round((s + n) / 2, 6), round((w + e) / 2, 6)


def contains(cid: str, lat: float | None, lng: float | None) -> bool:
    """Point inside the square; an unknown point counts as inside (never prune on missing data)."""
    if lat is None or lng is None:
        return True
    s, w, n, e = bounds(cid)
    return s <= lat < n and w <= lng < e


def children(cid: str) -> list[str]:
    lv, r, c = parse(cid)
    if lv >= MAX_LEVEL:
        return []
    return [cell_id(lv + 1, 2 * r + dr, 2 * c + dc) for dr in (0, 1) for dc in (0, 1)]


def parent(cid: str) -> str | None:
    lv, r, c = parse(cid)
    return None if lv == 0 else cell_id(lv - 1, r >> 1, c >> 1)


def neighbours(cid: str) -> list[str]:
    """The 8 squares around one (same level), by stepping from the centre."""
    lv = parse(cid)[0]
    la, lo = center(cid)
    ls = lat_step(lv)
    out = []
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dx == 0 and dy == 0:
                continue
            r2 = math.floor((la + dy * ls) / ls)
            out.append(cell_of(la + dy * ls, lo + dx * lng_step(r2, lv), lv))
    return out


def _hav(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(a)))


def touches_circle(cid: str, ctr: tuple[float, float], radius_km: float) -> bool:
    s, w, n, e = bounds(cid)
    la = min(max(ctr[0], s), n)
    lo = min(max(ctr[1], w), e)
    return _hav(ctr[0], ctr[1], la, lo) <= radius_km


def level_for_tile(tile_km: float) -> int:
    """Grid level whose square best matches a viewport of radius `tile_km` (side ~ 2 x tile)."""
    target = max(0.1, 2.0 * float(tile_km))
    best, best_d = 0, 1e9
    for lv in range(MAX_LEVEL + 1):
        d = abs(math.log(side_km(lv) / target))
        if d < best_d - 1e-9:
            best, best_d = lv, d
    return best


def view_radius_km(level: int) -> float:
    return side_km(level) * VIEW_FACTOR


def cells_covering(ctr: tuple[float, float], radius_km: float, level: int, cap: int = 2000) -> list[str]:
    """Every square of `level` touching the circle, nearest-centre first."""
    ls = lat_step(level)
    dlat = radius_km / KM_PER_DEG
    r_lo, r_hi = math.floor((ctr[0] - dlat) / ls), math.floor((ctr[0] + dlat) / ls)
    out: list[tuple[float, str]] = []
    for r in range(r_lo, r_hi + 1):
        gs = lng_step(r, level)
        dlng = radius_km / (KM_PER_DEG * max(0.2, math.cos(math.radians(r * ls))))
        dlng = max(dlng, radius_km / (KM_PER_DEG * max(0.2, math.cos(math.radians((r + 1) * ls)))))
        for c in range(math.floor((ctr[1] - dlng) / gs), math.floor((ctr[1] + dlng) / gs) + 1):
            cid = cell_id(level, r, c)
            if touches_circle(cid, ctr, radius_km):
                la, lo = center(cid)
                out.append((_hav(ctr[0], ctr[1], la, lo), cid))
    out.sort()
    return [c for _, c in out[:cap]]


_KW_RE = re.compile(r"[^\w]+", re.U)


def keyword_norm(q: str) -> str:
    """Ledger key of a keyword: case, punctuation and spacing never make a second row."""
    return " ".join(_KW_RE.sub(" ", (q or "").lower()).split())
