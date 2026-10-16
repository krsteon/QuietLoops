"""Array-based routing graph on top of the networkx graph.

Edge cost = length * mult(LTS) * mult(bans) * mult(user prefs) * mult(hills) * mult(stress cap).
Dijkstra runs on a scipy CSR matrix so a 10-mile loop search stays well under 10 s.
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

from .config import MILE_M, Settings


@dataclass
class Prefs:
    """Per-request user preferences (the UI sliders + persisted road prefs)."""

    hill_tolerance: float = 0.5  # 0 = avoid climbs, 1 = climbs are free
    stress_cap: int = 4  # LTS above this gets an extra heavy penalty
    avoid_unpaved: bool = False
    morning_commute: bool = False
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
            banned_eids=set(up.get("banned", [])) | set(d.get("banned_eids", [])),
            preferred_eids=set(up.get("preferred", [])) | set(d.get("preferred_eids", [])),
        )


class RoutingGraph:
    def __init__(self, G: nx.MultiDiGraph, settings: Settings, rules: dict):
        self.G = G
        self.settings = settings
        self.rules = rules
        self.home_node = G.graph["home_node"]
        self._build_nodes()
        self._build_edges()
        self._build_lookups()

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
        unp = float(self.rules["multipliers"].get("unpaved", 1.5))
        self.base = self.length * self.lts_mult * self.ban_mult * np.where(self.unpaved, unp, 1.0)
        self.n_edges = n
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
        # "good" via-point candidates: degree >= 2 over LTS<=2 non-banned edges
        deg: dict[int, int] = {}
        for i in range(self.n_edges):
            if self.lts[i] <= 2 and not self.banned[i]:
                deg[int(self.eu[i])] = deg.get(int(self.eu[i]), 0) + 1
                deg[int(self.ev[i])] = deg.get(int(self.ev[i]), 0) + 1
        good = np.array(sorted(n for n, c in deg.items() if c >= 3), dtype=np.int64)
        if len(good) < 10:
            good = routable_idx
        self.good_idx = good
        self.good_tree = cKDTree(np.c_[self.xm[good], self.ym[good]])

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
        mults = self.rules["multipliers"]
        if prefs.banned_eids:
            mask = np.isin(self.eid, list(prefs.banned_eids))
            w *= np.where(mask, float(mults.get("user_ban", 1000.0)), 1.0)
        if prefs.preferred_eids:
            mask = np.isin(self.eid, list(prefs.preferred_eids))
            w *= np.where(mask, float(mults.get("user_prefer", 0.6)), 1.0)
        if reuse is not None:
            w *= reuse
        return np.maximum(w, 0.01)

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
        """Nearest routable node index to a WGS84 point."""
        to_m = Transformer.from_crs(
            "EPSG:4326", f"EPSG:{self.settings.metric_epsg}", always_xy=True
        )
        x, y = to_m.transform(lon, lat)
        _d, i = self.tree.query([x, y])
        return int(self.routable_idx[i])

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
