"""Deterministic, explainable loop generator.

For each candidate bearing, two via-points are placed on an arc around home so that the
triangle home -> via1 -> via2 -> home is roughly the target distance (after a detour
factor), snapped to quiet (LTS<=2, degree>=3) intersections, and routed on the penalized
graph with a re-use penalty so the return leg differs from the outbound leg. A single
correction pass rescales the arc when a candidate's length misses the target.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .config import MILE_M
from .graph import Prefs, RoutingGraph
from .routing import Route, build_route, route_nodes

COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


@dataclass
class LoopRequest:
    distance_mi: float = 10.0
    hill_tolerance: float = 0.5
    stress_cap: int = 4
    mode: str = "loop"  # "loop" | "out_and_back"
    bearing: float | None = None  # preferred bearing (deg); None = all
    must_visit: list[tuple[float, float]] = field(default_factory=list)
    reuse_strength: float = 3.0  # 1 = no penalty for repeating roads
    n: int = 5

    @classmethod
    def from_dict(cls, d: dict) -> LoopRequest:
        return cls(
            distance_mi=float(d.get("distance_mi", 10)),
            hill_tolerance=float(d.get("hill_tolerance", 0.5)),
            stress_cap=int(d.get("stress_cap", 4)),
            mode=str(d.get("mode", "loop")),
            bearing=None if d.get("bearing") in (None, "") else float(d["bearing"]),
            must_visit=[(float(p[0]), float(p[1])) for p in d.get("must_visit", [])],
            reuse_strength=float(d.get("reuse_strength", 3.0)),
            n=int(d.get("n", 5)),
        )


def compass(bearing: float) -> str:
    return COMPASS[int(((bearing % 360) + 22.5) // 45) % 8]


def _bearings(req: LoopRequest, step: float) -> list[float]:
    if req.bearing is not None:
        b = req.bearing % 360
        return [b, (b - step) % 360, (b + step) % 360]
    return [float(x) for x in np.arange(0, 360, step)]


def score(route: Route, req: LoopRequest) -> tuple[float, list[str]]:
    """Lower is better. Returns (score, human reasons)."""
    d_mi = route.distance_mi
    target = req.distance_mi
    reasons: list[str] = []
    err = abs(d_mi - target) / target
    s_dist = 10.0 * err
    reasons.append(f"distance {d_mi:.1f} mi vs target {target:.0f} ({err * 100:+.0f}%)")
    m = route.miles_by_lts
    stress_mi = m.get(3, 0.0) * 1.5 + m.get(4, 0.0) * 4.0
    s_stress = 3.0 * stress_mi / max(d_mi, 0.1)
    if m.get(3, 0.0) + m.get(4, 0.0) > 0.05:
        reasons.append(f"{m.get(3, 0):.1f} mi LTS3 + {m.get(4, 0):.1f} mi LTS4")
    else:
        reasons.append("all on LTS 1-2 roads")
    s_ban = 50.0 * route.banned_miles
    if route.banned_miles > 0:
        reasons.append(f"VIOLATES bans for {route.banned_miles:.2f} mi")
    gain_ft_per_mi = (route.gain_m * 3.28084) / max(d_mi, 0.1)
    s_climb = (1.0 - req.hill_tolerance) * gain_ft_per_mi / 60.0
    reasons.append(f"{route.gain_m * 3.28084:.0f} ft gain ({gain_ft_per_mi:.0f} ft/mi)")
    s_repeat = 0.0
    if req.mode == "loop":
        s_repeat = 4.0 * route.repeated_fraction
        if route.repeated_fraction > 0.1:
            reasons.append(f"{route.repeated_fraction * 100:.0f}% of distance repeats roads")
    s_cross = 0.15 * route.crossings
    if route.crossings:
        reasons.append(f"{route.crossings} major-road crossing(s)")
    total = s_dist + s_stress + s_ban + s_climb + s_repeat + s_cross
    return total, reasons


def jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def _loop_candidate(
    rg: RoutingGraph,
    req: LoopRequest,
    prefs: Prefs,
    w0: np.ndarray,
    bearing: float,
    half_angle: float,
    radius_m: float,
    must_nodes: list[int],
) -> Route | None:
    v1 = rg.snap_good(*rg.offset_point(bearing - half_angle, radius_m))
    v2 = rg.snap_good(*rg.offset_point(bearing + half_angle, radius_m))
    chain = [rg.home, *must_nodes, v1, v2, rg.home]
    chain = [n for i, n in enumerate(chain) if i == 0 or n != chain[i - 1]]
    if len(chain) < 3:
        return None
    r = route_nodes(rg, chain, prefs, reuse_penalty=req.reuse_strength, base_weights=w0)
    if r is not None:
        r.extra["vias"] = [[float(rg.lat[v]), float(rg.lon[v])] for v in (v1, v2)]
    return r


def _out_and_back_candidate(
    rg: RoutingGraph,
    req: LoopRequest,
    prefs: Prefs,
    w0: np.ndarray,
    bearing: float,
    radius_m: float,
    must_nodes: list[int],
) -> Route | None:
    far = rg.snap_good(*rg.offset_point(bearing, radius_m))
    chain = [rg.home, *must_nodes, far]
    chain = [n for i, n in enumerate(chain) if i == 0 or n != chain[i - 1]]
    if len(chain) < 2:
        return None
    out = route_nodes(rg, chain, prefs, base_weights=w0)
    if out is None:
        return None
    back: list[int] = []
    for e in reversed(out.edges):
        rev = int(rg.reverse[e])
        if rev < 0:  # one-way: route the remainder home normally
            back = None
            break
        back.append(rev)
    if back is None:
        home_leg = route_nodes(rg, [far, rg.home], prefs, base_weights=w0)
        if home_leg is None:
            return None
        back = home_leg.edges
    r = build_route(rg, out.edges + back, prefs)
    r.legs = [len(out.edges), len(back)]
    r.extra["vias"] = [[float(rg.lat[far]), float(rg.lon[far])]]
    return r


def generate(rg: RoutingGraph, req: LoopRequest, prefs: Prefs | None = None) -> list[dict]:
    """Return the top-N ranked candidates as dicts (route stats + score + reasons)."""
    settings = rg.settings
    cfg = settings.loops
    step = float(cfg.get("bearing_step_deg", 30))
    detour = float(cfg.get("detour_factor", 1.3))
    jac = float(cfg.get("jaccard_dedupe", 0.6))
    prefs = prefs or Prefs(hill_tolerance=req.hill_tolerance, stress_cap=req.stress_cap)
    prefs.hill_tolerance = req.hill_tolerance
    prefs.stress_cap = req.stress_cap
    w0 = rg.weights(prefs)
    target_m = req.distance_mi * MILE_M
    must_nodes = [rg.snap(lat, lon) for lat, lon in req.must_visit]

    candidates: list[tuple[float, list[str], Route, dict]] = []

    def consider(route: Route | None, meta: dict) -> Route | None:
        if route is None or route.distance_m <= 0:
            return None
        s, reasons = score(route, req)
        candidates.append((s, reasons, route, meta))
        return route

    for bearing in _bearings(req, step):
        if req.mode == "out_and_back":
            radius = (target_m / 2.0) / detour
            r = consider(
                _out_and_back_candidate(rg, req, prefs, w0, bearing, radius, must_nodes),
                {"bearing": bearing},
            )
            if r is not None and abs(r.distance_m - target_m) / target_m > 0.08:
                radius2 = radius * target_m / r.distance_m
                consider(
                    _out_and_back_candidate(rg, req, prefs, w0, bearing, radius2, must_nodes),
                    {"bearing": bearing, "corrected": True},
                )
            continue
        for half in (30.0, 45.0):
            # perimeter of the isoceles triangle = 2r + 2r*sin(half) -> solve for r
            radius = target_m / (detour * (2.0 + 2.0 * math.sin(math.radians(half))))
            r = consider(
                _loop_candidate(rg, req, prefs, w0, bearing, half, radius, must_nodes),
                {"bearing": bearing, "half": half},
            )
            if r is not None and abs(r.distance_m - target_m) / target_m > 0.08:
                radius2 = radius * target_m / r.distance_m
                consider(
                    _loop_candidate(rg, req, prefs, w0, bearing, half, radius2, must_nodes),
                    {"bearing": bearing, "half": half, "corrected": True},
                )

    candidates.sort(key=lambda c: c[0])
    chosen: list[tuple[float, list[str], Route, dict]] = []
    for cand in candidates:
        eids = set(cand[2].extra.get("eids", []))
        if any(jaccard(eids, set(c[2].extra.get("eids", []))) > jac for c in chosen):
            continue
        chosen.append(cand)
        if len(chosen) >= req.n:
            break

    out = []
    for rank, (s, reasons, route, meta) in enumerate(chosen, start=1):
        route.name = _name_route(route, meta, req)
        d = route.to_dict()
        d.update(
            {
                "rank": rank,
                "score": round(s, 2),
                "reasons": reasons,
                "bearing": meta["bearing"],
                "mode": req.mode,
            }
        )
        out.append(d)
    return out


def _name_route(route: Route, meta: dict, req: LoopRequest) -> str:
    roads = [t for t in route.turns if t["type"] not in ("start", "finish") or t["name"]]
    best = max(roads, key=lambda t: t["distance_mi"], default=None)
    via = f" via {best['name'].split(' (')[0]}" if best else ""
    kind = "out-and-back" if req.mode == "out_and_back" else "loop"
    return f"{compass(meta['bearing'])} {route.distance_mi:.1f} mi {kind}{via}"
