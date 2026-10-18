"""Ordered map-matching of an imported track onto the routing graph -> a full Route.

gpx.TrackMatcher (used by the fixture tests) returns the *set* of edges near a track, which is
enough for miles-by-LTS but has no order, so no turn list, profile or mile markers. This
matcher keeps the order:

  1. Resample each track line every densify_m (EPSG:32618) and find the nearest routable
     edge of every point with the graph's densified edge KD-tree (gpx._densify, the same
     tree RoutingGraph.snap uses). Points within match_radius_m are "on the network".
  2. Consecutive on-network points form runs; runs separated by an off-network gap of at most
     bridge_max_m are routed through as one piece, longer gaps (the track leaves the graph
     radius, or uses a path that is not in the map) split the track into pieces.
  3. Anchors = the intersections the track passes within node_snap_m of (an end of the
     point's own nearest edge, so a parallel side street never becomes an anchor). Adjacent
     anchors take the edge between them; otherwise Dijkstra with length weights where roads
     the track does not follow cost off_corridor_penalty times more.
  4. Each piece becomes a Route via routing.build_route (the same stats as generated loops);
     pieces are combined with continuous mile markers and a "gap" entry in the turn list.

Match quality = share of the track length within match_radius_m of the matched roads.
One-way streets are honoured, so a stretch ridden against a one-way shows up as a detour or
a lower match quality rather than as a wrong-way edge.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree

from .config import MILE_M
from .gpx import _densify
from .graph import Prefs, RoutingGraph
from .routing import Route, build_route


@dataclass
class MatchResult:
    route: Route | None
    quality: float = 0.0  # share of track length within match_radius_m of the matched roads
    on_network: float = 0.0  # share within match_radius_m of any routable road
    track_m: float = 0.0
    outside_radius_m: float = 0.0  # track length beyond the graph radius from home
    gaps: list[dict] = field(default_factory=list)  # {"at_m", "length_m", "outside", "where"}
    pieces: int = 0

    def to_dict(self) -> dict:
        return {
            "quality": round(self.quality, 3),
            "on_network": round(self.on_network, 3),
            "track_mi": round(self.track_m / MILE_M, 2),
            "matched_mi": round(self.route.distance_mi, 2) if self.route else 0.0,
            "outside_radius_mi": round(self.outside_radius_m / MILE_M, 2),
            "gaps": [
                {
                    **g,
                    "at_mi": round(g["at_m"] / MILE_M, 2),
                    "length_mi": round(g["length_m"] / MILE_M, 2),
                }
                for g in self.gaps
            ],
            "pieces": self.pieces,
        }


@dataclass
class _Line:
    xy: np.ndarray  # densified points (n, 2), metres
    cum: np.ndarray  # distance along the line at each point
    w: np.ndarray  # track length each point stands for (half the neighbouring steps)
    edge: np.ndarray  # nearest routable edge per point
    near: np.ndarray  # within match_radius_m of that edge


def match_track(
    rg: RoutingGraph,
    lines: list[list[tuple[float, float]]] | list[list[list[float]]],
    prefs: Prefs | None = None,
    cfg: dict | None = None,
) -> MatchResult:
    """Match (lon, lat) track lines onto the graph; see the module docstring."""
    prefs = prefs or Prefs()
    mc = (cfg or {}).get("match", cfg or {})
    step = float(mc.get("densify_m", 10))
    radius = float(mc.get("match_radius_m", 25))
    snap_m = float(mc.get("node_snap_m", 20))
    penalty = float(mc.get("off_corridor_penalty", 25))
    corridor_m = float(mc.get("corridor_m", 30))
    min_run = float(mc.get("min_run_m", 60))
    bridge = float(mc.get("bridge_max_m", 400))
    loop_m = float(mc.get("loop_prune_m", 150))
    detour = float(mc.get("detour_factor", 2.0))
    slack = float(mc.get("detour_slack_m", 150))
    if rg._edge_tree is None:
        return MatchResult(None)

    tl: list[_Line] = []
    for line in lines:
        a = np.asarray(line, dtype=float)
        if len(a) < 2:
            continue
        x, y = rg._to_m.transform(a[:, 0], a[:, 1])
        x, y = _densify(np.asarray(x), np.asarray(y), step)
        xy = np.c_[x, y]
        seg = np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1]))
        cum = np.r_[0.0, np.cumsum(seg)]
        w = np.r_[seg, 0.0] / 2 + np.r_[0.0, seg] / 2
        d, i = rg._edge_tree.query(xy)
        tl.append(_Line(xy, cum, w, rg._edge_owner[i], d <= radius))
    if not tl:
        return MatchResult(None)
    allxy = np.vstack([t.xy for t in tl])
    allw = np.concatenate([t.w for t in tl])
    track_m = float(allw.sum())
    on_network = (
        float(allw[np.concatenate([t.near for t in tl])].sum() / track_m) if track_m else 0.0
    )
    hx, hy = rg.xm[rg.home], rg.ym[rg.home]
    graph_r = float(rg.G.graph.get("radius_miles", rg.settings.radius_miles)) * MILE_M
    beyond = np.hypot(allxy[:, 0] - hx, allxy[:, 1] - hy) > graph_r
    outside_m = float(allw[beyond].sum())

    # 2. runs of on-network points, grouped into pieces across short gaps
    runs: list[tuple[int, int, int]] = []  # (line, first, last) point indices
    for li, t in enumerate(tl):
        idx = np.nonzero(t.near)[0]
        if not len(idx):
            continue
        breaks = np.nonzero(np.diff(idx) > 1)[0]
        for s, e in zip(np.r_[0, breaks + 1], np.r_[breaks, len(idx) - 1], strict=True):
            a, b = int(idx[s]), int(idx[e])
            if t.cum[b] - t.cum[a] >= min_run:
                runs.append((li, a, b))
    gaps: list[dict] = []

    def gap_info(prev: tuple[int, int, int] | None, nxt: tuple[int, int, int] | None) -> dict:
        """Unmatched track between two runs (or before the first / after the last)."""
        parts = []  # (line, from, to) point ranges of the unmatched track
        if prev is None:
            for li in range(nxt[0]):
                parts.append((li, 0, len(tl[li].cum) - 1))
            parts.append((nxt[0], 0, nxt[1]))
        elif nxt is None:
            parts.append((prev[0], prev[2], len(tl[prev[0]].cum) - 1))
            for li in range(prev[0] + 1, len(tl)):
                parts.append((li, 0, len(tl[li].cum) - 1))
        elif prev[0] == nxt[0]:
            parts.append((prev[0], prev[2], nxt[1]))
        else:
            parts.append((prev[0], prev[2], len(tl[prev[0]].cum) - 1))
            for li in range(prev[0] + 1, nxt[0]):
                parts.append((li, 0, len(tl[li].cum) - 1))
            parts.append((nxt[0], 0, nxt[1]))
        recorded = sum(float(tl[li].cum[b] - tl[li].cum[a]) for li, a, b in parts)
        # separate track lines (segments, or a GPS dropout that split_jumps cut) have no
        # points between them; the straight hop from one to the next is the best estimate
        between = sum(
            float(math.hypot(*(tl[l2].xy[a2] - tl[l1].xy[b1])))
            for (l1, _a1, b1), (l2, a2, _b2) in zip(parts, parts[1:], strict=False)
        )
        length = recorded + between
        out = any(
            np.any(np.hypot(tl[li].xy[a : b + 1, 0] - hx, tl[li].xy[a : b + 1, 1] - hy) > graph_r)
            for li, a, b in parts
        )
        if prev is None or nxt is None:
            jump = 0.0
        else:
            p, q = tl[prev[0]].xy[prev[2]], tl[nxt[0]].xy[nxt[1]]
            jump = float(math.hypot(q[0] - p[0], q[1] - p[1]))
        return {
            "length_m": max(length, jump),
            "jump_m": jump,
            "outside": bool(out),
            # (almost) nothing recorded in between: a recording gap, not a ride off the map
            "dropout": bool(between > 0 and recorded < min_run),
        }

    pieces: list[list[tuple[int, int, int]]] = []
    piece_gaps: list[dict | None] = []  # gap before each piece (None = bridged / first)
    lead = gap_info(None, runs[0]) if runs else None
    for r in runs:
        if pieces:
            g = gap_info(pieces[-1][-1], r)
            if g["length_m"] <= bridge and g["jump_m"] <= bridge:
                pieces[-1].append(r)
                continue
            piece_gaps.append(g)
        else:
            piece_gaps.append(None)
        pieces.append([r])
    tail = gap_info(runs[-1], None) if runs else None

    # 3. corridor weights, anchors, edge sequences
    hits = rg._edge_tree.query_ball_point(allxy, r=corridor_m)
    owners = {int(rg._edge_owner[j]) for lst in hits for j in lst}
    near_eids = {str(rg.eid[e]) for e in owners}
    corridor = np.isin(rg.eid, list(near_eids)) if near_eids else np.zeros(rg.n_edges, bool)
    w = np.maximum(rg.length * np.where(corridor, 1.0, penalty), 0.01)
    M = rg.csr(w)

    line_off = np.r_[0.0, np.cumsum([t.cum[-1] for t in tl])]

    def anchors_of(piece: list[tuple[int, int, int]]) -> list[tuple[int, float]]:
        """(node, position along the track) for the intersections the piece passes."""
        nodes: list[tuple[int, float]] = []
        for li, a, b in piece:
            t = tl[li]
            xy, edge = t.xy[a : b + 1], t.edge[a : b + 1]
            pos = line_off[li] + t.cum[a : b + 1]
            u, v = rg.eu[edge], rg.ev[edge]
            du = np.hypot(rg.xm[u] - xy[:, 0], rg.ym[u] - xy[:, 1])
            dv = np.hypot(rg.xm[v] - xy[:, 0], rg.ym[v] - xy[:, 1])
            cand = np.where(du <= dv, u, v)
            ok = np.minimum(du, dv) <= snap_m
            seq = [(int(c), float(q)) for c, q, k in zip(cand, pos, ok, strict=True) if k]
            # start / end the run at the nearer end of its first / last edge
            first = rg._nearer_endpoint(int(edge[0]), float(xy[0, 0]), float(xy[0, 1]))
            last = rg._nearer_endpoint(int(edge[-1]), float(xy[-1, 0]), float(xy[-1, 1]))
            for n, q in [(first, float(pos[0])), *seq, (last, float(pos[-1]))]:
                if not nodes or nodes[-1][0] != n:
                    nodes.append((n, q))
        return nodes

    def route_between(a: int, b: int) -> list[int] | None:
        e = rg.pair_index.get((a, b))
        if e is not None:
            return [e]
        straight = math.hypot(rg.xm[b] - rg.xm[a], rg.ym[b] - rg.ym[a])
        limit = max(800.0, 4.0 * straight + 300.0) * penalty
        _dist, pred = dijkstra(M, directed=True, indices=a, return_predecessors=True, limit=limit)
        return rg.path_from_pred(pred, a, b)

    def prune(edges: list[int]) -> list[int]:
        """Cut small loops and stubs: when the path comes back to a node it left less than
        loop_m ago, everything in between is GPS noise (anchors jittering between the two
        ends of a short edge), not riding."""
        out: list[int] = []
        seen: dict[int, tuple[int, float]] = {}  # node -> (len(out), distance) when reached
        dist = 0.0
        if edges:
            seen[int(rg.eu[edges[0]])] = (0, 0.0)
        for e in edges:
            out.append(e)
            dist += float(rg.length[e])
            node = int(rg.ev[e])
            back = seen.get(node)
            if back is not None and dist - back[1] < loop_m:
                for dropped in out[back[0] :]:
                    seen.pop(int(rg.ev[dropped]), None)
                del out[back[0] :]
                dist = back[1]
            seen[node] = (len(out), dist)
        return out

    edge_pieces: list[list[int]] = []
    piece_gap_out: list[dict | None] = []
    for piece, g in zip(pieces, piece_gaps, strict=True):
        nodes = anchors_of(piece)
        cur: list[int] = []
        pending = g
        ci = 0  # the anchor the path has reached
        for j in range(1, len(nodes)):
            (a, pa), (b, pb) = nodes[ci], nodes[j]
            if a == b:
                ci = j
                continue
            track_d = pb - pa
            path = route_between(a, b)
            plen = float(rg.length[path].sum()) if path else math.inf
            if plen <= detour * track_d + slack:
                cur.extend(path)
                ci = j
                continue
            # unreachable, or only by a long way round: GPS noise put this anchor behind the
            # rider (or across a one-way); skip it and try the next one
            if track_d <= bridge:
                continue
            # nothing connects over a long stretch: close this piece and restart from b
            if cur:
                edge_pieces.append(prune(cur))
                piece_gap_out.append(pending)
                pending = {"length_m": track_d, "jump_m": track_d, "outside": False}
            cur = []
            ci = j
        if cur:
            edge_pieces.append(prune(cur))
            piece_gap_out.append(pending)

    result = MatchResult(None, on_network=on_network, track_m=track_m, outside_radius_m=outside_m)
    # a piece that prune() emptied (a short out-and-back or GPS stub, e.g. a driveway roll-out
    # before the ride) goes, and the gap before it joins the gap before the next kept piece,
    # so pieces and their gaps stay paired; a leftover gap at either end joins lead / tail
    kept: list[tuple[list[int], dict | None]] = []
    carry: dict | None = None
    for p, g in zip(edge_pieces, piece_gap_out, strict=True):
        if not p:
            carry = _join_gaps(carry, g)
            continue
        kept.append((p, _join_gaps(carry, g)))
        carry = None
    if kept and kept[0][1] is not None:
        lead = _join_gaps(lead, kept[0][1])
        kept[0] = (kept[0][0], None)
    tail = _join_gaps(tail, carry) if kept else tail
    edge_pieces = [p for p, _g in kept]
    piece_gap_out = [g for _p, g in kept]
    if not edge_pieces:
        if lead:
            result.gaps.append({**lead, "at_m": 0.0, "where": "all"})
        return result
    routes = [build_route(rg, p, prefs) for p in edge_pieces]
    route = routes[0] if len(routes) == 1 else _combine(rg, routes, piece_gap_out, prefs)
    # gaps with their position along the matched route
    offset = 0.0
    if lead and lead["length_m"] >= min_run:
        gaps.append({**lead, "at_m": 0.0, "where": "start"})
    for r, g in zip(routes, piece_gap_out, strict=True):
        if g is not None:
            gaps.append({**g, "at_m": offset, "where": "middle"})
        offset += r.distance_m
    if tail and tail["length_m"] >= min_run:
        gaps.append({**tail, "at_m": offset, "where": "end"})
    for g in gaps:
        g["at_m"] = round(g["at_m"], 1)
        g["length_m"] = round(g["length_m"], 1)
        g.pop("jump_m", None)

    # 4. quality: share of the track within radius of the matched roads
    chunks = []
    for e in route.edges:
        c = np.asarray(rg.edge_data(e)["geom_m"].coords, dtype=float)[:, :2]
        x, y = _densify(c[:, 0], c[:, 1], 5.0)
        chunks.append(np.c_[x, y])
    d, _ = cKDTree(np.vstack(chunks)).query(allxy)
    result.quality = float(allw[d <= radius].sum() / track_m) if track_m else 0.0
    result.route = route
    result.gaps = gaps
    result.pieces = len(routes)
    return result


def _join_gaps(a: dict | None, b: dict | None) -> dict | None:
    """Two consecutive unmatched stretches (around a dropped piece) as one gap."""
    if a is None or b is None:
        return a if b is None else b
    return {
        "length_m": a["length_m"] + b["length_m"],
        "jump_m": a.get("jump_m", 0.0) + b.get("jump_m", 0.0),
        "outside": bool(a.get("outside") or b.get("outside")),
        "dropout": bool(a.get("dropout") or b.get("dropout")),
    }


def _combine(rg: RoutingGraph, routes: list[Route], gaps: list[dict | None], prefs: Prefs) -> Route:
    """One Route from pieces: totals over all edges, drawing / profile / turns per piece."""
    all_edges = [e for r in routes for e in r.edges]
    out = build_route(rg, all_edges, prefs)
    geom, prof, segs, turns = [], [], [], []
    offset = 0.0
    breaks = []  # geometry indices where a new piece starts (GPX: a new <trkseg>)
    for i, (r, g) in enumerate(zip(routes, gaps, strict=True)):
        if i:
            breaks.append(len(geom))
        geom += r.geometry
        prof += [[round(d + offset, 1), z] for d, z in r.profile]
        segs += r.segments
        for t in r.turns:
            t = {**t, "at_mi": round(t["at_mi"] + offset / MILE_M, 2)}
            if t["type"] == "finish" and i < len(routes) - 1:
                continue
            if t["type"] == "start" and i > 0:
                gap_mi = (g or {}).get("length_m", 0.0) / MILE_M
                if (g or {}).get("dropout"):
                    where = "with no GPS points"
                elif (g or {}).get("outside"):
                    where = "outside the map area"
                else:
                    where = "off the mapped roads"
                t = {**t, "type": "gap", "name": f"{t['name']} (after {gap_mi:.1f} mi {where})"}
            turns.append(t)
        offset += r.distance_m
    out.geometry, out.profile, out.segments, out.turns = geom, prof, segs, turns
    # a crossing is never counted at the seam between two pieces
    out.crossings = sum(r.crossings for r in routes)
    # edge positions where a new piece starts (explain never groups or crosses across them)
    out.extra["piece_starts"] = [
        sum(len(x.edges) for x in routes[:i]) for i in range(1, len(routes))
    ]
    # the drawing never jumps across a gap: GPX export starts a new track segment here
    out.extra["geometry_breaks"] = breaks
    return out
