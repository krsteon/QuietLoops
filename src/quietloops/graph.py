"""Array-based routing graph on top of the networkx graph.

Edge cost = length * mult(LTS) * mult(bans) * mult(user prefs) * mult(hills) * mult(stress cap)
* mult(car-free class: trails closed to bikes x1000, woods trails x10, car-free paths discounted
by the car-free preference). Dijkstra runs on a scipy CSR matrix so a 10-mile loop search stays
well under 10 s.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import networkx as nx
import numpy as np
from pyproj import Transformer
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree

from . import carfree as cfmod
from .config import MILE_M, Settings


@dataclass
class Prefs:
    """Per-request user preferences (the UI sliders + persisted road prefs)."""

    hill_tolerance: float = 0.5  # 0 = avoid climbs, 1 = climbs are free
    stress_cap: int = 4  # LTS above this gets an extra heavy penalty
    avoid_unpaved: bool = False
    morning_commute: bool = False
    # 0 = car-free paths get no discount (matching, internal default), 0.5 = Prefer (the UI
    # default), 1 = Seek out; woods / closed trails are penalised whatever this is
    carfree: float = 0.0
    banned_eids: set[str] = field(default_factory=set)
    preferred_eids: set[str] = field(default_factory=set)

    @classmethod
    def from_dict(cls, d: dict | None, user_prefs: dict | None = None) -> Prefs:
        d = d or {}
        up = user_prefs or {}
        return cls(
            hill_tolerance=float(d.get("hill_tolerance", 0.5)),
            stress_cap=int(d.get("stress_cap", 4)),
            avoid_unpaved=bool(d.get("avoid_unpaved", False)),
            morning_commute=bool(d.get("morning_commute", False)),
            carfree=float(d.get("carfree", 0.0)),
            banned_eids=set(up.get("banned", [])) | set(d.get("banned_eids", [])),
            preferred_eids=set(up.get("preferred", [])) | set(d.get("preferred_eids", [])),
        )


class RoutingGraph:
    def __init__(
        self,
        G: nx.MultiDiGraph,
        settings: Settings,
        rules: dict,
        carfree_cfg: dict | None = None,
        layers_path=None,
    ):
        """carfree_cfg defaults to config/carfree.yaml; layers_path (layers.geojson) adds the
        agency trail data to the car-free classification (synthetic graphs work without)."""
        self.G = G
        self.settings = settings
        self.rules = rules
        self.cf_cfg = (
            carfree_cfg if carfree_cfg is not None else cfmod.load_carfree_config(settings.root)
        )
        self.layers_path = layers_path
        self.home_node = G.graph["home_node"]
        self._build_nodes()
        self._build_edges()
        self._build_lookups()
        cfmod.build_components(self)
        # home uses the same edge-based snapping as every other input point
        self.home = self.snap(settings.home_lat, settings.home_lon)
        self.home_node = int(self.node_ids[self.home])

    # ---- construction -------------------------------------------------
    def _build_nodes(self) -> None:
        G = self.G
        self.node_ids = np.array(list(G.nodes), dtype=np.int64)
        self.node_index = {int(n): i for i, n in enumerate(self.node_ids)}
        self.lon = np.array([G.nodes[n]["x"] for n in self.node_ids])
        self.lat = np.array([G.nodes[n]["y"] for n in self.node_ids])
        self.node_elev = np.array([G.nodes[n].get("elev", 0.0) for n in self.node_ids])
        self.node_routable = np.array(
            [bool(G.nodes[n].get("routable", True)) for n in self.node_ids]
        )
        to_m = Transformer.from_crs(
            "EPSG:4326", f"EPSG:{self.settings.metric_epsg}", always_xy=True
        )
        x, y = to_m.transform(self.lon, self.lat)
        self.xm = np.asarray(x)
        self.ym = np.asarray(y)
        self.home = self.node_index[self.home_node]

    def _build_edges(self) -> None:
        G = self.G
        rows = []
        for u, v, k, d in G.edges(keys=True, data=True):
            if not d.get("routable"):
                continue
            rows.append((u, v, k, d))
        n = len(rows)
        self.edge_keys = [(u, v, k) for u, v, k, _ in rows]
        self.eu = np.array([self.node_index[u] for u, _, _, _ in rows], dtype=np.int64)
        self.ev = np.array([self.node_index[v] for _, v, _, _ in rows], dtype=np.int64)
        self.length = np.array([d["length_m"] for *_, d in rows])
        self.lts = np.array([d["lts"] for *_, d in rows], dtype=np.int64)
        self.lts_mult = np.array([d["lts_mult"] for *_, d in rows])
        self.ban_mult = np.array([d["ban_mult"] for *_, d in rows])
        self.banned = self.ban_mult > 1.0
        self.gain = np.array([d.get("gain_m", 0.0) for *_, d in rows])
        self.loss = np.array([d.get("loss_m", 0.0) for *_, d in rows])
        self.max_grade = np.array([d.get("max_grade", 0.0) for *_, d in rows])
        self.unpaved = np.array([bool(d.get("unpaved")) for *_, d in rows])
        self.major = np.array([bool(d.get("major")) for *_, d in rows])
        self.eid = np.array([d["eid"] for *_, d in rows], dtype=object)
        self.highway = np.array([str(d.get("highway")) for *_, d in rows], dtype=object)
        self.n_edges = n
        # car-free classes (cached in data/derived/carfree.json); closed trails act as bans
        cf = cfmod.classify_cached(self.G, self.settings, self.cf_cfg, self.layers_path)
        cfmod.edge_arrays(self, cf)
        rc = self.cf_cfg.get("routing") or {}
        self.closed = self.cf_cls == -2
        self.banned = self.banned | self.closed
        unp = float(self.rules["multipliers"].get("unpaved", 1.5))
        self.base = (
            self.length
            * self.lts_mult
            * self.ban_mult
            * np.where(self.unpaved, unp, 1.0)
            * np.where(self.closed, float(rc.get("closed_mult", 1000.0)), 1.0)
        )
        # a packed (gravel / stone dust) car-free path costs like LTS 1 pavement when the rider
        # does not avoid unpaved surfaces and wants car-free paths (weights())
        self.cf_base = self.length * float(
            self.rules["multipliers"]["lts"].get(1, self.rules["multipliers"]["lts"].get("1", 1.0))
        )
        # agency-only surface data (OSM has none) still marks gravel as unpaved, after the base
        # weight so the default routing is unchanged; avoid-unpaved and the stats see it
        self.unpaved = self.unpaved | self.cf_agency_packed
        # reverse-edge lookup: index of the (v,u) edge for each (u,v), -1 if none
        pair_index: dict[tuple[int, int], int] = {}
        for i in range(n):
            key = (int(self.eu[i]), int(self.ev[i]))
            if key not in pair_index or self.base[i] < self.base[pair_index[key]]:
                pair_index[key] = i
        self.pair_index = pair_index
        self.reverse = np.array(
            [pair_index.get((int(self.ev[i]), int(self.eu[i])), -1) for i in range(n)],
            dtype=np.int64,
        )
        # parallel edges between the same pair are rare; pick the cheapest by base weight once
        # so building the CSR matrix per query is a pure numpy operation
        self._best = pair_index
        self._keep = np.zeros(n, dtype=bool)
        self._keep[list(pair_index.values())] = True
        self.eid_to_edges: dict[str, list[int]] = {}
        for i, e in enumerate(self.eid):
            self.eid_to_edges.setdefault(str(e), []).append(i)

    def _build_lookups(self) -> None:
        # nodes that touch a major road (trunk/primary) in the full graph -> crossing detection
        major_nodes = set()
        for u, v, _k, d in self.G.edges(keys=True, data=True):
            if d.get("major"):
                major_nodes.add(self.node_index[u])
                major_nodes.add(self.node_index[v])
        self.major_nodes = major_nodes
        routable_idx = np.where(self.node_routable)[0]
        self.routable_idx = routable_idx
        self.tree = cKDTree(np.c_[self.xm[routable_idx], self.ym[routable_idx]])
        self._to_m = Transformer.from_crs(
            "EPSG:4326", f"EPSG:{self.settings.metric_epsg}", always_xy=True
        )
        self._from_m = Transformer.from_crs(
            f"EPSG:{self.settings.metric_epsg}", "EPSG:4326", always_xy=True
        )
        self._build_edge_tree()
        # "good" via-point candidates: degree >= 3 over LTS<=2 non-banned edges that are not
        # closed or woods trails (a via-point there pulls loops onto hiking trails)
        deg: dict[int, int] = {}
        for i in range(self.n_edges):
            if self.lts[i] <= 2 and not self.banned[i] and self.cf_cls[i] >= 0:
                deg[int(self.eu[i])] = deg.get(int(self.eu[i]), 0) + 1
                deg[int(self.ev[i])] = deg.get(int(self.ev[i]), 0) + 1
        good = np.array(sorted(n for n, c in deg.items() if c >= 3), dtype=np.int64)
        if len(good) < 10:
            good = routable_idx
        self.good_idx = good
        self.good_tree = cKDTree(np.c_[self.xm[good], self.ym[good]])

    def _build_edge_tree(self, step_m: float = 15.0) -> None:
        """Densified vertex KD-tree over routable edges, each point tagged with its edge index.

        Geometry is shared by both directions of an eid, so only one direction is densified.
        Every geometry vertex is kept and a point is added every ~step_m along long segments
        (same idea as gpx.TrackMatcher, vectorised).
        """
        reps = [idx[0] for idx in self.eid_to_edges.values()]
        chunks, owners = [], []
        for e in reps:
            c = np.asarray(self.edge_data(e)["geom_m"].coords, dtype=float)[:, :2]
            chunks.append(c)
            owners.append(np.full(len(c), e, dtype=np.int64))
        if not chunks:
            self._edge_pts = np.zeros((0, 2))
            self._edge_owner = np.zeros(0, dtype=np.int64)
            self._edge_tree = None
            return
        pts = np.concatenate(chunks)
        owner = np.concatenate(owners)
        # segments = consecutive vertices of the same edge
        same = owner[:-1] == owner[1:]
        a, b, seg_owner = pts[:-1][same], pts[1:][same], owner[:-1][same]
        seg = np.hypot(b[:, 0] - a[:, 0], b[:, 1] - a[:, 1])
        k = np.floor_divide(seg, step_m).astype(np.int64)  # extra points per segment
        rep = np.repeat(np.arange(len(seg)), k)
        j = np.arange(len(rep)) - np.repeat(np.cumsum(k) - k, k) + 1
        f = (j * step_m / seg[rep])[:, None]
        extra = a[rep] + (b[rep] - a[rep]) * f
        self._edge_pts = np.vstack([pts, extra])
        self._edge_owner = np.concatenate([owner, seg_owner[rep]])
        self._edge_tree = cKDTree(self._edge_pts)

    # ---- weights --------------------------------------------------------
    def weights(self, prefs: Prefs, reuse: np.ndarray | None = None) -> np.ndarray:
        w = self.base.copy()
        tol = min(max(prefs.hill_tolerance, 0.0), 1.0)
        if tol < 1.0:
            with np.errstate(divide="ignore", invalid="ignore"):
                up_grade = np.where(self.length > 0, self.gain / self.length, 0.0)
            w *= 1.0 + (1.0 - tol) * np.minimum(up_grade * 10.0, 2.0)
        cap = int(prefs.stress_cap)
        if cap < 4:
            over = np.clip(self.lts - cap, 0, 3)
            w *= np.where(over > 0, 1.0 + 3.0 * over, 1.0)
        if prefs.avoid_unpaved:
            w *= np.where(self.unpaved, 4.0, 1.0)
        if prefs.morning_commute:
            w *= np.where(self.lts >= 3, 1.6, 1.0)
        # woods trails (not everyday) always cost x10; closed trails carry x1000 in base
        rc = self.cf_cfg.get("routing") or {}
        w *= np.where(self.cf_cls == -1, float(rc.get("excluded_mult", 10.0)), 1.0)
        disc = self.carfree_discount(prefs)
        if disc is not None:
            if not prefs.avoid_unpaved:
                # packed car-free paths: no unpaved surcharge or +1 LTS bump
                pk = (disc < 1.0) & self.cf_packed
                w[pk] *= self.cf_base[pk] / self.base[pk]
            w *= disc
        mults = self.rules["multipliers"]
        if prefs.banned_eids:
            mask = np.isin(self.eid, list(prefs.banned_eids))
            w *= np.where(mask, float(mults.get("user_ban", 1000.0)), 1.0)
        if prefs.preferred_eids:
            mask = np.isin(self.eid, list(prefs.preferred_eids))
            fac = float(mults.get("user_prefer", 0.6))
            if disc is None:
                w *= np.where(mask, fac, 1.0)
            else:  # preferred and car-free: the stronger of the two, not the product
                w *= np.where(mask, np.minimum(fac, disc) / disc, 1.0)
        if reuse is not None:
            w *= reuse
        return np.maximum(w, 0.01)

    def carfree_discount(self, prefs: Prefs) -> np.ndarray | None:
        """Per-edge multiplier from the car-free preference (None when it is 0): verified
        car-free paths that are not banned, closed or banned by the rider get
        max(min_discount, 1 - carfree * (1 - discount[class]))."""
        pref = min(max(float(prefs.carfree), 0.0), 1.0)
        if pref <= 0:
            return None
        rc = self.cf_cfg.get("routing") or {}
        table = {int(k): float(v) for k, v in (rc.get("discount") or {}).items()}
        floor = float(rc.get("min_discount", 0.5))
        ok = (self.cf_cls >= 1) & ~self.banned & ~self.cf_unverified
        if prefs.banned_eids:
            ok &= ~self.user_banned_mask(prefs)
        f = np.ones(self.n_edges)
        for c, d in table.items():
            f[ok & (self.cf_cls == c)] = max(floor, 1.0 - pref * (1.0 - d))
        return f

    def user_banned_mask(self, prefs: Prefs) -> np.ndarray:
        if not prefs.banned_eids:
            return np.zeros(self.n_edges, dtype=bool)
        return np.isin(self.eid, list(prefs.banned_eids))

    def csr(self, w: np.ndarray) -> csr_matrix:
        # only one edge per (u, v) pair so COO->CSR never sums parallel edges
        keep = self._keep
        n = len(self.node_ids)
        return csr_matrix((w[keep], (self.eu[keep], self.ev[keep])), shape=(n, n))

    # ---- queries --------------------------------------------------------
    def snap(self, lat: float, lon: float) -> int:
        """Node index at the nearer end of the routable edge closest to a WGS84 point."""
        x, y = self._to_m.transform(lon, lat)
        e, _px, _py, _d = self._nearest_edge(x, y)
        if e < 0:
            return self._snap_node(x, y)
        return self._nearer_endpoint(e, x, y)

    def snap_point(self, lat: float, lon: float) -> tuple[int, float, float, float]:
        """(node index, lon, lat, distance_m) of the closest point on the nearest routable edge.

        The node is the end of that edge nearer to the query; lon/lat is the foot of the
        perpendicular onto the edge geometry (WGS84); distance_m is query -> that point.
        """
        x, y = self._to_m.transform(lon, lat)
        e, px, py, d = self._nearest_edge(x, y)
        if e < 0:
            node = self._snap_node(x, y)
            px, py = float(self.xm[node]), float(self.ym[node])
            d = math.hypot(px - x, py - y)
        else:
            node = self._nearer_endpoint(e, x, y)
        plon, plat = self._from_m.transform(px, py)
        return node, float(plon), float(plat), float(d)

    def _snap_node(self, x: float, y: float) -> int:
        """Nearest routable node in projected coordinates (fallback when there are no edges)."""
        _d, i = self.tree.query([x, y])
        return int(self.routable_idx[i])

    def _nearest_edge(self, x: float, y: float, k: int = 8) -> tuple[int, float, float, float]:
        """(edge, px, py, dist_m): the routable edge whose geometry is closest to (x, y).

        The k nearest densified vertices give candidate edges; the exact perpendicular
        distance to each candidate's polyline picks the winner. (-1, x, y, inf) if no edges.
        """
        if self._edge_tree is None:
            return -1, x, y, math.inf
        _d, idx = self._edge_tree.query([x, y], k=min(k, len(self._edge_owner)))
        best = (-1, x, y, math.inf)
        for e in {int(self._edge_owner[i]) for i in np.atleast_1d(idx)}:
            px, py, d = self._nearest_on_edge(e, x, y)
            if d < best[3]:
                best = (e, px, py, d)
        return best

    def _nearest_on_edge(self, e: int, x: float, y: float) -> tuple[float, float, float]:
        """Closest point on edge e's projected polyline to (x, y) and its distance."""
        c = np.asarray(self.edge_data(e)["geom_m"].coords, dtype=float)[:, :2]
        if len(c) < 2:
            return float(c[0, 0]), float(c[0, 1]), math.hypot(c[0, 0] - x, c[0, 1] - y)
        a, ab = c[:-1], c[1:] - c[:-1]
        denom = (ab * ab).sum(axis=1)
        safe = np.where(denom > 0, denom, 1.0)
        t = np.clip(((np.array([x, y]) - a) * ab).sum(axis=1) / safe, 0.0, 1.0)
        proj = a + ab * np.where(denom > 0, t, 0.0)[:, None]
        d = np.hypot(proj[:, 0] - x, proj[:, 1] - y)
        i = int(np.argmin(d))
        return float(proj[i, 0]), float(proj[i, 1]), float(d[i])

    def _nearer_endpoint(self, e: int, x: float, y: float) -> int:
        u, v = int(self.eu[e]), int(self.ev[e])
        du = (self.xm[u] - x) ** 2 + (self.ym[u] - y) ** 2
        dv = (self.xm[v] - x) ** 2 + (self.ym[v] - y) ** 2
        return u if du <= dv else v

    def snap_good(self, xm: float, ym: float) -> int:
        _d, i = self.good_tree.query([xm, ym])
        return int(self.good_idx[i])

    def snap_good_k(self, xm: float, ym: float, k: int) -> list[int]:
        """k nearest quiet intersections (distinct), nearest first."""
        _d, idx = self.good_tree.query([xm, ym], k=k)
        return [int(self.good_idx[i]) for i in np.atleast_1d(idx)]

    def shortest_path(
        self, w: np.ndarray, src: int, dst: int, limit: float = np.inf
    ) -> list[int] | None:
        """Edge-index path src->dst for weights w, or None if unreachable."""
        M = self.csr(w)
        dist, pred = dijkstra(M, directed=True, indices=src, return_predecessors=True, limit=limit)
        if not np.isfinite(dist[dst]):
            return None
        path = []
        node = dst
        while node != src:
            p = pred[node]
            if p < 0:
                return None
            path.append(self._best[(int(p), int(node))])
            node = p
        path.reverse()
        return path

    def multi_target(
        self, w: np.ndarray, src: int, limit: float = np.inf
    ) -> tuple[np.ndarray, np.ndarray]:
        M = self.csr(w)
        return dijkstra(M, directed=True, indices=src, return_predecessors=True, limit=limit)

    def path_from_pred(self, pred: np.ndarray, src: int, dst: int) -> list[int] | None:
        path = []
        node = dst
        while node != src:
            p = pred[node]
            if p < 0:
                return None
            path.append(self._best[(int(p), int(node))])
            node = p
        path.reverse()
        return path

    def lonlat(self, node: int) -> tuple[float, float]:
        return float(self.lon[node]), float(self.lat[node])

    def edge_data(self, e: int) -> dict:
        u, v, k = self.edge_keys[e]
        return self.G.edges[u, v, k]

    def edge_coords(self, e: int) -> list[tuple[float, float]]:
        return list(self.edge_data(e)["geometry"].coords)

    def stats_by_lts(self) -> dict[int, float]:
        """Miles per LTS class over undirected routable edges."""
        seen: set[str] = set()
        out = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
        for i in range(self.n_edges):
            e = str(self.eid[i])
            if e in seen:
                continue
            seen.add(e)
            out[int(self.lts[i])] += self.length[i] / MILE_M
        return out

    def offset_point(self, bearing_deg: float, dist_m: float) -> tuple[float, float]:
        """Projected point dist_m from home along a compass bearing."""
        b = math.radians(bearing_deg)
        return self.xm[self.home] + dist_m * math.sin(b), self.ym[self.home] + dist_m * math.cos(b)
