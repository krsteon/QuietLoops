"""Point-to-point quiet routing with ordered via-points, route stats and turn lists."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .config import MILE_M
from .graph import Prefs, RoutingGraph

MIN_TURN_STUB_M = 30.0


@dataclass
class Route:
    edges: list[int]
    nodes: list[int]
    distance_m: float = 0.0
    gain_m: float = 0.0
    loss_m: float = 0.0
    max_grade: float = 0.0
    miles_by_lts: dict[int, float] = field(default_factory=dict)
    banned_miles: float = 0.0
    violations: list[dict] = field(default_factory=list)
    unpaved_miles: float = 0.0
    crossings: int = 0
    repeated_fraction: float = 0.0
    geometry: list[list[float]] = field(default_factory=list)  # [[lon, lat], ...]
    profile: list[list[float]] = field(default_factory=list)  # [[dist_m, elev_m], ...]
    segments: list[dict] = field(default_factory=list)  # [{lts, banned, coords}] runs
    turns: list[dict] = field(default_factory=list)
    name: str = "route"
    legs: list[int] = field(default_factory=list)  # edge count per leg
    extra: dict = field(default_factory=dict)

    @property
    def distance_mi(self) -> float:
        return self.distance_m / MILE_M

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "distance_mi": round(self.distance_mi, 2),
            "distance_m": round(self.distance_m, 1),
            "gain_ft": round(self.gain_m * 3.28084),
            "gain_m": round(self.gain_m, 1),
            "loss_ft": round(self.loss_m * 3.28084),
            "max_grade_pct": round(self.max_grade * 100, 1),
            "miles_by_lts": {str(k): round(v, 2) for k, v in sorted(self.miles_by_lts.items())},
            "banned_miles": round(self.banned_miles, 3),
            "violations": self.violations,
            "unpaved_miles": round(self.unpaved_miles, 2),
            "crossings": self.crossings,
            "repeated_fraction": round(self.repeated_fraction, 3),
            "turn_count": len([t for t in self.turns if t["type"] in ("left", "right", "u-turn")]),
            "turns": self.turns,
            "geometry": self.geometry,
            "segments": self.segments,
            "profile": self.profile,
            "eids": sorted({str(e) for e in self.extra.get("eids", [])}),
            **{k: v for k, v in self.extra.items() if k != "eids"},
        }


def snap_points(rg: RoutingGraph, points: list[tuple[float, float]]) -> list[int]:
    return [rg.snap(lat, lon) for lat, lon in points]


def route_nodes(
    rg: RoutingGraph,
    nodes: list[int],
    prefs: Prefs,
    reuse_penalty: float = 1.0,
    base_weights: np.ndarray | None = None,
    avoid_edges: list[int] | None = None,
    limit: float = float("inf"),
    prune: bool = False,
) -> Route | None:
    """Route through an ordered list of node indices. reuse_penalty > 1 discourages
    later legs from re-using edges of earlier legs (loops instead of out-and-backs)."""
    w0 = base_weights if base_weights is not None else rg.weights(prefs)
    reuse = np.ones(rg.n_edges)
    if avoid_edges:
        for e in avoid_edges:
            reuse[e] = reuse_penalty
            if rg.reverse[e] >= 0:
                reuse[rg.reverse[e]] = reuse_penalty
    all_edges: list[int] = []
    legs: list[int] = []
    for a, b in zip(nodes[:-1], nodes[1:], strict=True):
        if a == b:
            legs.append(0)
            continue
        w = w0 * reuse
        path = rg.shortest_path(w, a, b, limit=limit)
        if path is None:
            return None
        all_edges.extend(path)
        legs.append(len(path))
        if reuse_penalty != 1.0:
            for e in path:
                reuse[e] = reuse_penalty
                if rg.reverse[e] >= 0:
                    reuse[rg.reverse[e]] = reuse_penalty
    if prune:
        all_edges = prune_spurs(rg, all_edges, protect=set(nodes[1:-1]))
    route = build_route(rg, all_edges, prefs, start_node=nodes[0])
    route.legs = legs
    return route


def prune_spurs(rg: RoutingGraph, edges: list[int], protect: set[int] | None = None) -> list[int]:
    """Remove out-and-back stubs (an edge immediately followed by its reverse), which appear
    when a via-point snaps onto a dead end or a side street; the loop stays connected.
    Stubs that reach a protected node (a must-visit point, the turnaround of a car-free
    out-and-back) are kept."""
    protect = protect or set()
    out: list[int] = []
    for e in edges:
        if out and rg.reverse[out[-1]] == e and int(rg.ev[out[-1]]) not in protect:
            out.pop()
        else:
            out.append(e)
    return out


def route_points(
    rg: RoutingGraph, points: list[tuple[float, float]], prefs: Prefs, **kw
) -> Route | None:
    nodes = snap_points(rg, points)
    r = route_nodes(rg, nodes, prefs, **kw)
    if r is not None:
        r.extra["snapped"] = [[rg.lat[n], rg.lon[n]] for n in nodes]
    return r


def build_route(
    rg: RoutingGraph,
    edges: list[int],
    prefs: Prefs,
    start_node: int | None = None,
    protect: list[int] | set[int] | None = None,
) -> Route:
    """Compute every stat the UI shows from an edge sequence. protect = node indices the
    route must keep (manual vias, must-visit points); returned as OSM ids in "protect"."""
    from .carfree import route_stats

    nodes: list[int] = []
    if edges:
        nodes = [int(rg.eu[edges[0]])] + [int(rg.ev[e]) for e in edges]
    elif start_node is not None:
        nodes = [start_node]
    r = Route(edges=list(edges), nodes=nodes)
    if not edges:
        lon, lat = rg.lonlat(start_node) if start_node is not None else (0.0, 0.0)
        r.geometry = [[lon, lat]]
        r.profile = [[0.0, float(rg.node_elev[start_node]) if start_node is not None else 0.0]]
        r.miles_by_lts = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
        r.extra.update(route_stats(rg, []))
        r.extra["path"] = [int(rg.node_ids[n]) for n in nodes]
        return r
    ea = np.array(edges)
    lengths = rg.length[ea]
    r.distance_m = float(lengths.sum())
    r.gain_m = float(rg.gain[ea].sum())
    r.loss_m = float(rg.loss[ea].sum())
    r.max_grade = float(rg.max_grade[ea].max())
    r.miles_by_lts = {c: float(lengths[rg.lts[ea] == c].sum()) / MILE_M for c in (1, 2, 3, 4)}
    r.unpaved_miles = float(lengths[rg.unpaved[ea]].sum()) / MILE_M
    user_banned = rg.user_banned_mask(prefs)[ea]
    banned = rg.banned[ea] | user_banned
    r.banned_miles = float(lengths[banned].sum()) / MILE_M
    r.violations = _violations(rg, ea, banned)
    # repeated edges (either direction)
    seen: set[str] = set()
    repeated = 0.0
    for e in edges:
        key = str(rg.eid[e])
        if key in seen:
            repeated += rg.length[e]
        seen.add(key)
    r.repeated_fraction = repeated / r.distance_m if r.distance_m else 0.0
    r.crossings = _count_crossings(rg, edges)
    r.geometry, r.profile = _geometry_and_profile(rg, edges)
    r.segments = _segments(rg, edges, banned)
    r.turns = turn_list(rg, edges)
    r.extra["eids"] = [str(rg.eid[e]) for e in edges]
    # car-free / closed / woods-trail miles and the car-free runs (carfree.py)
    r.extra.update(route_stats(rg, edges))
    r.extra["path"] = [int(rg.node_ids[n]) for n in nodes]
    if protect is not None:
        r.extra["protect"] = [int(rg.node_ids[n]) for n in protect]
    return r


def _violations(rg: RoutingGraph, ea: np.ndarray, banned: np.ndarray) -> list[dict]:
    groups: dict[str, dict] = {}
    for e, b in zip(ea, banned, strict=True):
        if not b:
            continue
        d = rg.edge_data(int(e))
        name = _name(d)
        if rg.closed[e]:  # a trail closed to bikes (agency data or access=permit)
            reason = str(rg.closed_reason[e] or "closed to bikes")
            key = f"no_bikes|{name}|{reason}"
            g = groups.setdefault(
                key, {"ban": "no_bikes", "reason": reason, "road": name, "miles": 0.0}
            )
            g["miles"] += float(rg.length[e]) / MILE_M
            continue
        ids = list(d.get("ban_ids") or []) or ["user"]
        for bid in ids:
            key = f"{bid}|{name}"
            g = groups.setdefault(key, {"ban": bid, "road": name, "miles": 0.0})
            g["miles"] += float(rg.length[e]) / MILE_M
    out = sorted(groups.values(), key=lambda g: -g["miles"])
    for g in out:
        g["miles"] = round(g["miles"], 2)
    return out


def _count_crossings(rg: RoutingGraph, edges: list[int]) -> int:
    """Nodes along the route that are also on a trunk/primary road, excluding nodes
    where the route itself rides a major road (that is "along", not a crossing)."""
    n = 0
    for i in range(1, len(edges)):
        node = int(rg.ev[edges[i - 1]])
        if node in rg.major_nodes and not (rg.major[edges[i - 1]] or rg.major[edges[i]]):
            n += 1
    return n


def _name(d: dict) -> str:
    name = d.get("name")
    ref = d.get("ref")
    if isinstance(name, list):
        name = name[0]
    if isinstance(ref, list):
        ref = ref[0]
    if name and ref:
        return f"{name} ({ref})"
    return str(name or ref or f"unnamed {d.get('highway')}")


def _segments(rg: RoutingGraph, edges: list[int], banned: np.ndarray) -> list[dict]:
    """Consecutive edges with the same LTS class and ban status, merged into one
    coordinate run each, so the UI can colour the drawn route by stress class."""
    runs: list[dict] = []
    for e, b in zip(edges, banned, strict=True):
        lts = int(rg.lts[e])
        pts = [[round(x, 6), round(y, 6)] for x, y in rg.edge_data(e)["geometry"].coords]
        if runs and runs[-1]["lts"] == lts and runs[-1]["banned"] == bool(b):
            runs[-1]["coords"].extend(pts[1:])
        else:
            runs.append({"lts": lts, "banned": bool(b), "coords": pts})
    return runs


def _geometry_and_profile(rg: RoutingGraph, edges: list[int]) -> tuple[list, list]:
    coords: list[list[float]] = []
    profile: list[list[float]] = []
    dist = 0.0
    for e in edges:
        d = rg.edge_data(e)
        pts = list(d["geometry"].coords)
        pm = list(d["geom_m"].coords)
        elev = d.get("elev") or [0.0] * len(pts)
        u, v, _k = rg.edge_keys[e]
        # geometry is stored u->v for the directed edge; nothing to flip
        start = 1 if coords else 0
        for i in range(start, len(pts)):
            if i > 0:
                dist += math.hypot(pm[i][0] - pm[i - 1][0], pm[i][1] - pm[i - 1][1])
            coords.append([round(pts[i][0], 6), round(pts[i][1], 6)])
            profile.append([round(dist, 1), round(float(elev[i]), 1)])
    return coords, profile


def _turn_type(delta: float) -> str:
    if abs(delta) < 35:
        return "straight"
    if abs(delta) > 150:
        return "u-turn"
    if delta > 0:
        return "right" if delta > 50 else "slight right"
    return "left" if delta < -50 else "slight left"


def turn_list(rg: RoutingGraph, edges: list[int]) -> list[dict]:
    """Merge consecutive edges with the same name; drop sub-30 m stubs.
    An edge that is the reverse of the previous one (the turnaround of an out-and-back)
    always starts a new group and is reported as a u-turn, even on the same road."""
    if not edges:
        return []
    groups: list[dict] = []
    for e in edges:
        d = rg.edge_data(e)
        name = _name(d)
        length = float(rg.length[e])
        prev = groups[-1]["edges"][-1] if groups else -1
        uturn = bool(groups) and int(rg.reverse[prev]) == e
        if groups and groups[-1]["name"] == name and not uturn:
            g = groups[-1]
            g["length_m"] += length
            g["bearing_end"] = d["bearing_end"]
            g["edges"].append(e)
        else:
            groups.append(
                {
                    "name": name,
                    "length_m": length,
                    "bearing_start": d["bearing_start"],
                    "bearing_end": d["bearing_end"],
                    "edges": [e],
                    "node": int(rg.eu[e]),
                    "uturn": uturn,
                }
            )
    # merge stubs into the previous group; a u-turn at a dead end can be short, so keep it
    merged: list[dict] = []
    for g in groups:
        if merged and g["length_m"] < MIN_TURN_STUB_M and not g["uturn"]:
            merged[-1]["length_m"] += g["length_m"]
            merged[-1]["bearing_end"] = g["bearing_end"]
            merged[-1]["edges"].extend(g["edges"])
        else:
            merged.append(g)
    turns: list[dict] = []
    at = 0.0
    for i, g in enumerate(merged):
        lon, lat = rg.lonlat(g["node"])
        if i == 0:
            t = "start"
        elif g["uturn"]:
            t = "u-turn"
        else:
            delta = (g["bearing_start"] - merged[i - 1]["bearing_end"] + 540) % 360 - 180
            t = _turn_type(delta)
        turns.append(
            {
                "type": t,
                "name": g["name"],
                "distance_mi": round(g["length_m"] / MILE_M, 2),
                "at_mi": round(at / MILE_M, 2),
                "lat": round(lat, 6),
                "lon": round(lon, 6),
            }
        )
        at += g["length_m"]
    end = int(rg.ev[edges[-1]])
    lon, lat = rg.lonlat(end)
    turns.append(
        {
            "type": "finish",
            "name": "",
            "distance_mi": 0.0,
            "at_mi": round(at / MILE_M, 2),
            "lat": round(lat, 6),
            "lon": round(lon, 6),
        }
    )
    return turns
