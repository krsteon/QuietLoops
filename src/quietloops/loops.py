"""Deterministic, explainable loop generator.

For each candidate bearing, two via-points are placed on an arc around home so that the
triangle home -> via1 -> via2 -> home is roughly the target distance (after a detour
factor), snapped to quiet (LTS<=2, degree>=3) intersections, and routed on the penalized
graph with a re-use penalty so the return leg differs from the outbound leg. A single
correction pass rescales the arc when a candidate's length misses the target.

With a car-free preference (Prefs.carfree > 0) a trail-anchor pass also routes loops
home -> trail entry -> trail exit -> home through the car-free networks within reach, and the
score rewards car-free miles (config/carfree.yaml "loops").
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field

import numpy as np

from .config import MILE_M
from .graph import Prefs, RoutingGraph
from .routing import Route, build_route, route_nodes

log = logging.getLogger(__name__)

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


def score(
    route: Route, req: LoopRequest, carfree: float = 0.0, cf_cfg: dict | None = None
) -> tuple[float, list[str]]:
    """Lower is better. Returns (score, human reasons). carfree = the car-free preference:
    car-free miles (weighted by class credit) lower the score by rank_bonus per mile/mile."""
    d_mi = route.distance_mi
    target = req.distance_mi
    reasons: list[str] = []
    signed = (d_mi - target) / target
    err = abs(signed)
    # free inside +-5 %, then quadratic-ish: 10 % off = 2.5, 20 % off = 10
    s_dist = 25.0 * max(err - 0.05, 0.0) * (1.0 + 2.0 * err)
    reasons.append(f"distance {d_mi:.1f} mi vs target {target:.0f} ({signed * 100:+.0f}%)")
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
    else:  # out-and-back: the return should retrace the outbound (fraction ~0.5)
        s_repeat = 8.0 * max(0.5 - route.repeated_fraction, 0.0)
        if route.repeated_fraction < 0.4:
            reasons.append("return leg differs from outbound (one-way roads)")
    s_cross = 0.15 * route.crossings
    if route.crossings:
        reasons.append(f"{route.crossings} major-road crossing(s)")
    # woods trails (singletrack, hiking trails): routable but not an everyday ride
    woods = float(route.extra.get("excluded_trail_miles") or 0.0)
    s_excl = 10.0 * woods
    if woods >= 0.05:
        reasons.append(f"{woods:.1f} mi on woods trails")
    s_cf = 0.0
    cf_mi = float(route.extra.get("carfree_miles") or 0.0)
    if cf_mi >= 0.1:
        runs = route.extra.get("trails") or []
        main = max(runs, key=lambda t: t["miles"], default=None)
        where = f" on {main['name']} ({main['label']})" if main and main.get("name") else ""
        distinct = float(route.extra.get("carfree_distinct_miles") or cf_mi)
        twice = f", {distinct:.1f} mi of path out and back" if distinct < cf_mi - 0.05 else ""
        reasons.append(f"{cf_mi:.1f} mi car-free{where}{twice}")
    if carfree > 0 and cf_cfg:
        bonus = float((cf_cfg.get("loops") or {}).get("rank_bonus", 4.0))
        credit = float(route.extra.get("carfree_credit_mi") or 0.0)
        s_cf = -carfree * bonus * credit / max(d_mi, 0.1)
    total = s_dist + s_stress + s_ban + s_climb + s_repeat + s_cross + s_excl + s_cf
    return total, reasons


def _by_pref(v, cf_pref: float) -> float:
    """A config value that may differ between Prefer and Seek out ({prefer: x, seek: y})."""
    if isinstance(v, dict):
        return float(v.get("seek" if cf_pref >= 1.0 else "prefer", 0.0))
    return float(v)


def bearing_off(a: float, b: float) -> float:
    """Smallest angle between two bearings (degrees)."""
    return abs(((a - b + 180.0) % 360.0) - 180.0)


def _leg_limit(req: LoopRequest) -> float:
    """Dijkstra cut-off in penalized meters. Loose on purpose: a leg up Main Street
    (LTS 4, x6, uphill) legitimately costs ~15x its length; the cap only bounds runaway
    searches on the far side of the graph."""
    return req.distance_mi * MILE_M * 15.0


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
    r = route_nodes(
        rg,
        chain,
        prefs,
        reuse_penalty=req.reuse_strength,
        base_weights=w0,
        limit=_leg_limit(req),
        prune=True,
    )
    if r is not None:
        r.extra["vias"] = [[float(rg.lat[v]), float(rg.lon[v])] for v in (v1, v2)]
        r.extra["via_nodes"] = [v1, v2]
    return r


def _single_via_candidate(
    rg: RoutingGraph,
    req: LoopRequest,
    prefs: Prefs,
    w0: np.ndarray,
    bearing: float,
    radius_m: float,
    must_nodes: list[int],
    via: int | None = None,
) -> Route | None:
    """home -> one via -> home with the re-use penalty forcing a different way back.

    One moving point gives much finer distance control than a triangle, which matters
    for short loops where quiet intersections near home are sparse."""
    via = rg.snap_good(*rg.offset_point(bearing, radius_m)) if via is None else via
    chain = [rg.home, *must_nodes, via, rg.home]
    chain = [n for i, n in enumerate(chain) if i == 0 or n != chain[i - 1]]
    if len(chain) < 3:
        return None
    r = route_nodes(
        rg,
        chain,
        prefs,
        reuse_penalty=req.reuse_strength,
        base_weights=w0,
        limit=_leg_limit(req),
        prune=True,
    )
    if r is not None:
        r.extra["vias"] = [[float(rg.lat[via]), float(rg.lon[via])]]
        r.extra["via_nodes"] = [via]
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
    # one-way roads cannot be ridden back, so discourage them on the way out
    w_out = w0 * np.where(rg.reverse < 0, 4.0, 1.0)
    out = route_nodes(rg, chain, prefs, base_weights=w_out, limit=_leg_limit(req))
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
        home_leg = route_nodes(rg, [far, rg.home], prefs, base_weights=w0, limit=_leg_limit(req))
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
    cf_pref = min(max(float(prefs.carfree), 0.0), 1.0)
    lc = rg.cf_cfg.get("loops") or {}
    ac = lc.get("anchors") or {}

    candidates: list[tuple[float, list[str], Route, dict]] = []

    def lts34(route: Route) -> float:
        return route.miles_by_lts.get(3, 0.0) + route.miles_by_lts.get(4, 0.0)

    def lts4(route: Route) -> float:
        return route.miles_by_lts.get(4, 0.0)

    def best_plain(fn) -> float | None:
        """fn (LTS 3-4 or LTS 4 miles) of the quietest non-trail candidate (inside +-10 %
        when any is)."""
        plain = [c for c in candidates if c[3].get("shape") != "trail"]
        inside = [c for c in plain if abs(c[2].distance_m - target_m) / target_m <= 0.10]
        pool = inside or plain
        return min(fn(c[2]) for c in pool) if pool else None

    def stress_ok(route: Route) -> bool:
        """A car-free path is not worth much more busy road than the quietest plain loop
        rides: LTS 3-4 together and LTS 4 (40-45 mph county roads) on its own."""
        for fn, key, dflt in ((lts34, "max_extra_lts34_mi", 1.5), (lts4, "max_extra_lts4_mi", 9.9)):
            best = best_plain(fn)
            if best is not None and fn(route) > best + _by_pref(ac.get(key, dflt), cf_pref):
                return False
        return True

    def trail_ok(route: Route) -> bool:
        e = route.extra
        return (
            float(e.get("excluded_trail_miles") or 0.0) <= float(ac.get("max_woods_mi", 0.05))
            and float(e.get("closed_miles") or 0.0) <= 0.0
            and int(e.get("carfree_max_passes") or 0) <= int(ac.get("max_trail_passes", 2))
            and stress_ok(route)
        )

    def consider(route: Route | None, meta: dict) -> Route | None:
        if route is None or route.distance_m <= 0:
            return None
        if route.distance_m > 2.5 * target_m:  # via snapped into a far pocket; useless
            return None
        if meta.get("shape") == "trail" and not trail_ok(route):
            # no woods trails, no third pass over the same path, not much more busy road
            return None
        s, reasons = score(route, req, cf_pref, rg.cf_cfg)
        candidates.append((s, reasons, route, meta))
        return route

    def search(make, radius: float, meta: dict, passes: int = 3) -> None:
        """Route once, then rescale the arc up to `passes` times while the length is off.

        Via-points snap to quiet intersections, so a small radius change can land on the
        same nodes; when that happens the step is pushed harder in the needed direction.
        """
        tried: set[tuple] = set()
        r = consider(make(radius), dict(meta))
        if r is not None:
            tried.add(tuple(map(tuple, r.extra.get("vias", []))))
        nudge = 1.0
        for i in range(passes):
            if r is None or abs(r.distance_m - target_m) / target_m <= 0.06:
                return
            # road distance does not scale linearly with the arc; damp the correction
            factor = (target_m / r.distance_m) ** 0.8
            factor = factor * nudge if factor < 1 else factor / nudge
            radius = radius * factor
            r2 = make(radius)
            key = tuple(map(tuple, r2.extra.get("vias", []))) if r2 is not None else None
            if key is not None and key in tried:
                nudge *= 0.8  # same snapped vias: push further next time
                r2 = None
            if key is not None:
                tried.add(key)
            r = consider(r2, {**meta, "corrected": i + 1}) if r2 is not None else r

    for bearing in _bearings(req, step):
        if req.mode == "out_and_back":
            search(
                lambda rad, b=bearing: _out_and_back_candidate(
                    rg, req, prefs, w0, b, rad, must_nodes
                ),
                (target_m / 2.0) / detour,
                {"bearing": bearing},
            )
            continue
        # lollipop: one via at half the target (straight line, detour-corrected)
        search(
            lambda rad, b=bearing: _single_via_candidate(rg, req, prefs, w0, b, rad, must_nodes),
            (target_m / 2.0) / detour,
            {"bearing": bearing, "shape": "lollipop"},
        )
        for half in (30.0, 45.0, 60.0):
            # perimeter of the isoceles triangle = 2r + 2r*sin(half) -> solve for r
            radius = target_m / (detour * (2.0 + 2.0 * math.sin(math.radians(half))))
            search(
                lambda rad, b=bearing, h=half: _loop_candidate(
                    rg, req, prefs, w0, b, h, rad, must_nodes
                ),
                radius,
                {"bearing": bearing, "half": half},
            )

    def in_window() -> int:
        """Candidates inside +-10 % of the target that are distinct at the dedupe threshold."""
        kept: list[set[str]] = []
        for c in candidates:
            if abs(c[2].distance_m - target_m) / target_m > 0.10:
                continue
            eids = set(c[2].extra.get("eids", []))
            if any(jaccard(eids, k) > jac for k in kept):
                continue
            kept.append(eids)
        return len(kept)

    def chain_route(nodes: list[int], reuse: float, base: np.ndarray | None = None) -> Route | None:
        chain = [rg.home, *must_nodes, *nodes, rg.home]
        chain = [n for i, n in enumerate(chain) if i == 0 or n != chain[i - 1]]
        r = route_nodes(
            rg,
            chain,
            prefs,
            reuse_penalty=reuse,
            base_weights=w0 if base is None else base,
            limit=_leg_limit(req),
            prune=True,
        )
        if r is not None:
            r.extra["vias"] = [[float(rg.lat[v]), float(rg.lon[v])] for v in nodes]
            r.extra["via_nodes"] = list(nodes)
        return r

    # trail anchors: loops home -> trail entry -> trail exit -> home through the car-free
    # networks within reach (before the refinement and stretch passes, so they count)
    # trail loops keep off woods trails altogether (the x10 weight alone let the stretch legs
    # cut through Norvin Green hiking trails)
    w_trail = w0 * np.where(rg.cf_cls == -1, float(ac.get("woods_mult", 1e6)), 1.0)
    if req.mode != "out_and_back" and cf_pref > 0:
        _trail_anchor_pass(
            rg, req, target_m, detour, lambda n, r: chain_route(n, r, w_trail), consider
        )

    # short loops snap onto few quiet intersections, so the rescaling above can stall;
    # refine with lollipops through the k nearest quiet intersections over a finer radius
    # sweep until enough candidates sit inside +-10 % (2 Dijkstras each; the time caps
    # are safety limits only, so results do not depend on machine load)
    t_start = time.time()
    if req.mode != "out_and_back":
        tried_vias: set[int] = set()
        for scale in (0.85, 1.15, 0.7, 1.3, 0.55, 1.45, 1.6, 0.45):
            if in_window() >= req.n or time.time() - t_start > 12.0:
                break
            for bearing in _bearings(req, step):
                xm, ym = rg.offset_point(bearing, scale * (target_m / 2.0) / detour)
                for via in rg.snap_good_k(xm, ym, 5):
                    if via in tried_vias:
                        continue
                    tried_vias.add(via)
                    consider(
                        _single_via_candidate(
                            rg, req, prefs, w0, bearing, 0.0, must_nodes, via=via
                        ),
                        {"bearing": bearing, "shape": "lollipop", "scale": scale},
                    )

    # shape diversity pass: asymmetric triangles and different re-use penalties give
    # loops through other streets when the symmetric shapes all collapse onto one road
    if req.mode != "out_and_back" and in_window() < req.n:
        half = 45.0
        radius = target_m / (detour * (2.0 + 2.0 * math.sin(math.radians(half))))
        for bearing in _bearings(req, step):
            if in_window() >= req.n or time.time() - t_start > 15.0:
                break
            for ra, rb in ((0.65, 1.35), (1.35, 0.65)):
                v1 = rg.snap_good(*rg.offset_point(bearing - half, ra * radius))
                v2 = rg.snap_good(*rg.offset_point(bearing + half, rb * radius))
                if v1 != v2:
                    consider(
                        chain_route([v1, v2], req.reuse_strength),
                        {"bearing": bearing, "shape": "asymmetric"},
                    )
            via = rg.snap_good(*rg.offset_point(bearing, (target_m / 2.0) / detour))
            for reuse in (1.5, 8.0):
                consider(
                    chain_route([via], reuse),
                    {"bearing": bearing, "shape": f"lollipop-reuse{reuse}"},
                )

    # stretch pass: loops that came out short get a second via offset from their far
    # point by the missing distance; slightly long lollipops get a softer re-use penalty
    if req.mode != "out_and_back" and in_window() < req.n:
        snapshot = list(candidates)
        short = [c for c in snapshot if 0.6 * target_m <= c[2].distance_m < 0.92 * target_m]
        short.sort(key=lambda c: -c[2].distance_m)
        log.debug("stretch pass: %d candidates so far, %d short", len(snapshot), len(short))
        seen_pairs: set[tuple] = set()
        for _s, _reasons, route, meta in short[:12]:
            if in_window() >= req.n or time.time() - t_start > 15.0:
                break
            nodes = route.extra.get("via_nodes") or []
            if not nodes:
                continue
            far = nodes[-1]
            off = (target_m - route.distance_m) / 2.0 / detour
            for ang in (0.0, 90.0, -90.0, 45.0, -45.0, 135.0, -135.0, 180.0):
                b = math.radians(meta["bearing"] + ang)
                via2 = rg.snap_good(rg.xm[far] + off * math.sin(b), rg.ym[far] + off * math.cos(b))
                if meta.get("shape") == "trail":
                    # a trail loop stays a trail loop: keep its whole chain, its guard and
                    # its woods-free weights (stretching only the last via dropped the trail
                    # and let the new leg cut through hiking trails)
                    chain = (*nodes, via2)
                    if via2 in nodes or chain in seen_pairs:
                        continue
                    seen_pairs.add(chain)
                    consider(
                        chain_route(list(chain), req.reuse_strength, w_trail),
                        {**meta, "stretched": True},
                    )
                    continue
                for pair in ((far, via2), (via2, far)):
                    if via2 == far or pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    r2 = consider(
                        chain_route(list(pair), req.reuse_strength),
                        {"bearing": meta["bearing"], "shape": "stretched"},
                    )
                    log.debug(
                        "stretch %s -> %s", pair, None if r2 is None else round(r2.distance_mi, 2)
                    )
        longish = [
            c
            for c in snapshot
            if 1.05 * target_m < c[2].distance_m <= 1.35 * target_m
            and len(c[2].extra.get("via_nodes") or []) == 1
        ]
        longish.sort(key=lambda c: c[2].distance_m)
        for _s, _reasons, route, meta in longish[:6]:
            if in_window() >= req.n or time.time() - t_start > 15.0:
                break
            consider(
                chain_route(route.extra["via_nodes"], 1.6),
                {"bearing": meta["bearing"], "shape": "lollipop-soft"},
            )

    log.debug("%d candidates considered, %d inside +-10%%", len(candidates), in_window())
    # rank: candidates inside +-10 % of the target first, then by score
    candidates.sort(key=lambda c: (abs(c[2].distance_m - target_m) / target_m > 0.10, c[0]))

    def select(threshold: float) -> list[tuple[float, list[str], Route, dict]]:
        chosen: list[tuple[float, list[str], Route, dict]] = []
        for cand in candidates:
            eids = set(cand[2].extra.get("eids", []))
            if any(jaccard(eids, set(c[2].extra.get("eids", []))) > threshold for c in chosen):
                continue
            chosen.append(cand)
            if len(chosen) >= req.n:
                break
        return chosen

    def n_in_window(chosen) -> int:
        return sum(1 for c in chosen if abs(c[2].distance_m - target_m) / target_m <= 0.10)

    chosen = select(jac)
    # near home the quiet network is thin, so right-length loops often share their first
    # and last mile; accept more overlap rather than pad the list with wrong-length loops
    if n_in_window(chosen) < min(req.n, 3):
        looser = select(min(jac + 0.2, 0.9))
        if n_in_window(looser) > n_in_window(chosen):
            chosen = looser
    max_off = float(ac.get("max_bearing_off_deg", 60))

    def slot_ok(c) -> bool:
        e = c[2].extra
        return (
            float(e.get("excluded_trail_miles") or 0.0) <= 0.0
            and float(e.get("closed_miles") or 0.0) <= 0.0
            and stress_ok(c[2])
            and (req.bearing is None or bearing_off(c[3]["bearing"], req.bearing) <= max_off)
        )

    chosen = _reserve_carfree_slot(chosen, candidates, target_m, cf_pref, lc, slot_ok)

    from .carfree import trail_options
    from .explain import explain_route, load_explain_config

    ecfg = load_explain_config(settings.root)
    inside = [c for c in candidates if abs(c[2].distance_m - target_m) / target_m <= 0.10]
    quiet34 = min((lts34(c[2]) for c in inside), default=None)
    out = []
    for rank, (s, reasons, route, meta) in enumerate(chosen, start=1):
        route.name = _name_route(route, meta, req)
        reasons = list(reasons)
        cf_mi = float(route.extra.get("carfree_miles") or 0.0)
        if cf_mi >= 0.1 and quiet34 is not None and lts34(route) > quiet34 + 0.05:
            reasons.append(f"+{lts34(route) - quiet34:.1f} mi busy road to reach it")
        opts = trail_options(rg, route, prefs, protect_nodes=set(must_nodes))
        d = route.to_dict()
        d.update(
            {
                "rank": rank,
                "score": round(s, 2),
                "reasons": reasons,
                "bearing": meta["bearing"],
                "mode": req.mode,
                "trail_options": opts,
                "explain": explain_route(rg, route, prefs, ecfg, options=opts["options"]),
            }
        )
        if meta.get("trail"):
            d["trail"] = meta["trail"]
        out.append(d)
    return out


def carfree_hint(rg: RoutingGraph, cands: list[dict]) -> dict | None:
    """The nearest car-free path from home (network distance) when no candidate rides one
    and none has a tap-in option; None otherwise."""
    from .carfree import nearest_carfree

    lc = rg.cf_cfg.get("loops") or {}
    min_mi = float(lc.get("hint_min_carfree_mi", 0.1))
    for c in cands:
        if float(c.get("carfree_miles") or 0.0) >= min_mi:
            return None
        if ((c.get("trail_options") or {}).get("options")) or []:
            return None
    return nearest_carfree(rg, [rg.home])


def _reserve_carfree_slot(chosen, candidates, target_m, cf_pref, lc, ok=None):
    """Seek out: when no chosen loop rides at least min_carfree_mi verified car-free (each
    path counted once) but a candidate inside +-10 % does, it takes the last slot. ok() is
    the generator's guard (no woods or closed miles, the trail stress guard, the direction):
    better an empty slot than a woods-trail loop."""
    rs = lc.get("reserve_slot") or {}
    if cf_pref < float(rs.get("min_pref", 1.0)) or not chosen:
        return chosen
    need = float(rs.get("min_carfree_mi", 0.25))

    def verified(route: Route) -> float:
        e = route.extra
        if "carfree_distinct_verified_miles" in e:
            return float(e["carfree_distinct_verified_miles"] or 0.0)
        return float(e.get("carfree_miles") or 0.0) - float(
            e.get("carfree_unverified_miles") or 0.0
        )

    if any(verified(c[2]) >= need for c in chosen):
        return chosen
    pool = [
        c
        for c in candidates
        if abs(c[2].distance_m - target_m) / target_m <= 0.10
        and verified(c[2]) >= need
        and (ok is None or ok(c))
    ]
    if not pool:
        return chosen
    best = min(pool, key=lambda c: c[0])
    return [*chosen[:-1], best] if len(chosen) > 1 else [best]


def _anchor_info(rg: RoutingGraph) -> dict[int, tuple[int, float]]:
    """component id -> (entry access node, quiet-route length from home in metres), for the
    indexed car-free networks; home is fixed, so this is computed once per RoutingGraph."""
    cached = getattr(rg, "_cf_anchor_info", None)
    if cached is not None:
        return cached
    from scipy.sparse.csgraph import dijkstra

    dist, pred = dijkstra(
        rg.csr(rg.weights(Prefs())), directed=True, indices=rg.home, return_predecessors=True
    )
    info: dict[int, tuple[int, float]] = {}
    for c in rg.cf_components:
        if not c.indexed:
            continue
        acc = [n for n in c.access if np.isfinite(dist[n])]
        if not acc:
            continue
        a = min(acc, key=lambda n: dist[n])
        path = rg.path_from_pred(pred, rg.home, a)
        info[c.id] = (a, float(rg.length[path].sum()) if path else 0.0)
    rg._cf_anchor_info = info
    return info


def _trail_anchor_pass(rg, req, target_m, detour, chain_route, consider) -> None:
    from scipy.sparse.csgraph import dijkstra

    lc = rg.cf_cfg.get("loops") or {}
    ac = lc.get("anchors") or {}
    credit = {int(k): float(v) for k, v in (lc.get("credit") or {}).items()}
    reach = float(ac.get("reach_factor", 1.1))
    cap = float(ac.get("time_cap_s", 4.0))
    reuse = float(ac.get("reuse", 1.5))
    lo, hi = (float(x) for x in ac.get("stretch_window", [0.6, 0.92]))
    max_off = float(ac.get("max_bearing_off_deg", 60))
    t0 = time.time()
    info = _anchor_info(rg)

    def entry_bearing(a: int) -> float:
        dx, dy = rg.xm[a] - rg.xm[rg.home], rg.ym[a] - rg.ym[rg.home]
        return math.degrees(math.atan2(dx, dy)) % 360

    comps = [
        rg.cf_components[cid]
        for cid, (a, m) in info.items()
        if 2 * m <= reach * target_m
        # a chosen direction wins: no NE trail loop for a rider who asked for W
        and (req.bearing is None or bearing_off(entry_bearing(a), req.bearing) <= max_off)
    ]
    comps.sort(key=lambda c: -c.length_m * credit.get(c.cls, 0.0))
    for c in comps[: int(ac.get("max_components", 12))]:
        if time.time() - t0 > cap:
            break
        a = info[c.id][0]
        td = dijkstra(rg.cf_csr, directed=False, indices=a)
        acc = [n for n in c.access if n != a and np.isfinite(td[n])]
        if not acc:
            continue
        far = max(td[n] for n in acc)
        exits: list[int] = []
        for f in ac.get("exits", [0.33, 0.66, 1.0]):
            b = min(acc, key=lambda n, f=f: abs(td[n] - float(f) * far))
            if b not in exits:
                exits.append(b)
        meta = {"bearing": entry_bearing(a), "shape": "trail", "trail": c.name or None}
        for b in exits:
            # through the trail either way, and out and back along it (a linear rail-trail
            # is mostly ridden that way: home -> b -> a -> b -> home rides it twice)
            for order in ([a, b], [b, a], [b, a, b], [a, b, a]):
                if time.time() - t0 > cap:
                    return
                r = consider(chain_route(order, reuse), dict(meta))
                if r is None or not lo * target_m <= r.distance_m < hi * target_m:
                    continue
                # one stretch via off the last trail point of the chain (the exit b, or a
                # for an out-and-back that comes back to a), at 8 angles, until one fits;
                # off b after coming back to a would send the rider along the trail again
                end = order[-1]
                off = (target_m - r.distance_m) / 2.0 / detour
                for ang in (0.0, 90.0, -90.0, 45.0, -45.0, 135.0, -135.0, 180.0):
                    rad = math.radians(meta["bearing"] + ang)
                    via = rg.snap_good(
                        rg.xm[end] + off * math.sin(rad), rg.ym[end] + off * math.cos(rad)
                    )
                    if via in order:
                        continue
                    chain = [*order, via]
                    r2 = consider(chain_route(chain, reuse), {**meta, "stretched": True})
                    if r2 is not None and abs(r2.distance_m - target_m) / target_m <= 0.10:
                        break


def _name_route(route: Route, meta: dict, req: LoopRequest) -> str:
    roads = [t for t in route.turns if t["name"] and not t["name"].startswith("unnamed")]
    best = max(roads, key=lambda t: t["distance_mi"], default=None)
    via = f" via {best['name'].split(' (')[0]}" if best else ""
    if meta.get("shape") == "trail" and meta.get("trail"):
        via = f" via {meta['trail']}"
    kind = "out-and-back" if req.mode == "out_and_back" else "loop"
    return f"{compass(meta['bearing'])} {route.distance_mi:.1f} mi {kind}{via}"
