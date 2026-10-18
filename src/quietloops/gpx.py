"""GPX 1.1 export (track with elevation + turn waypoints) and GPX track map-matching."""

from __future__ import annotations

import re
from pathlib import Path

import gpxpy
import gpxpy.gpx
import numpy as np
from pyproj import Transformer
from scipy.spatial import cKDTree

from .config import MILE_M
from .graph import RoutingGraph


def route_to_gpx(route: dict, name: str | None = None) -> str:
    """Serialize a route dict (Route.to_dict()) to a GPX 1.1 string."""
    name = name or route.get("name") or "QuietLoops route"
    g = gpxpy.gpx.GPX()
    g.creator = "QuietLoops"
    g.name = name
    g.description = (
        f"{route.get('distance_mi', 0):.1f} mi, {route.get('gain_ft', 0)} ft gain; "
        f"miles by LTS {route.get('miles_by_lts', {})}"
    )
    track = gpxpy.gpx.GPXTrack(name=name)
    geometry = route.get("geometry", [])
    profile = route.get("profile", [])
    # an imported track matched in pieces (gaps off the map) gets one <trkseg> per piece,
    # so a device never draws or follows a straight line across the gap
    breaks = {int(b) for b in route.get("geometry_breaks") or []}
    seg = gpxpy.gpx.GPXTrackSegment()
    for i, (lon, lat) in enumerate(geometry):
        if i in breaks and seg.points:
            track.segments.append(seg)
            seg = gpxpy.gpx.GPXTrackSegment()
        elev = profile[i][1] if i < len(profile) else None
        seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=elev))
    track.segments.append(seg)
    g.tracks.append(track)
    for t in route.get("turns", []):
        if t["type"] in ("start", "finish"):
            label = "Start" if t["type"] == "start" else "Finish"
        else:
            label = f"{t['type'].title()} onto {t['name']}"
        g.waypoints.append(
            gpxpy.gpx.GPXWaypoint(
                latitude=t["lat"],
                longitude=t["lon"],
                name=label,
                description=f"at {t['at_mi']:.2f} mi",
                symbol="Flag",
            )
        )
    return g.to_xml()


def safe_filename(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    return (s or "route")[:80] + ".gpx"


def write_gpx(route: dict, out_dir: Path, name: str | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / safe_filename(name or route.get("name", "route"))
    path.write_text(route_to_gpx(route, name), encoding="utf-8")
    return path


def read_gpx_points(path: Path) -> list[tuple[float, float]]:
    """All track (or route) points as (lat, lon)."""
    with open(path, encoding="utf-8") as f:
        g = gpxpy.parse(f)
    pts: list[tuple[float, float]] = []
    for trk in g.tracks:
        for seg in trk.segments:
            pts.extend((p.latitude, p.longitude) for p in seg.points)
    if not pts:
        for rte in g.routes:
            pts.extend((p.latitude, p.longitude) for p in rte.points)
    return pts


def parse_gpx(data: bytes | str) -> dict:
    """GPX -> {"name", "time", "timed", "lines": [[(lon, lat), ...], ...]}.

    Every track segment is its own line (a multi-track or paused file is never joined with
    straight jumps); routes (<rte>) are used only when there are no tracks. "time" is the
    first point time (ISO) and "timed" says whether the points carry timestamps (a ride
    that happened rather than a planned route). Raises ValueError on unparseable XML.
    """
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    try:
        g = gpxpy.parse(text.lstrip("﻿ \t\r\n"))
    except Exception as e:  # noqa: BLE001 - gpxpy raises its own exception types
        raise ValueError(f"not a readable GPX file: {e}") from e
    lines: list[list[tuple[float, float]]] = []
    first_time = None
    timed = False
    for trk in g.tracks:
        for seg in trk.segments:
            pts = [(p.longitude, p.latitude) for p in seg.points if p.latitude is not None]
            if pts:
                lines.append(pts)
            for p in seg.points:
                if p.time is not None:
                    timed = True
                    first_time = first_time or p.time
                    break
    if not lines:
        for rte in g.routes:
            pts = [(p.longitude, p.latitude) for p in rte.points if p.latitude is not None]
            if pts:
                lines.append(pts)
    name = g.name or next((t.name for t in g.tracks if t.name), None)
    name = name or next((r.name for r in g.routes if r.name), None)
    when = first_time or g.time
    return {
        "name": name,
        "time": when.isoformat() if when else None,
        "timed": timed,
        "lines": lines,
    }


def _densify(x: np.ndarray, y: np.ndarray, step_m: float) -> tuple[np.ndarray, np.ndarray]:
    """Insert points every step_m along a polyline given in projected metres."""
    if len(x) < 2:
        return x, y
    xs, ys = [x[0]], [y[0]]
    for i in range(1, len(x)):
        dx, dy = x[i] - x[i - 1], y[i] - y[i - 1]
        seg = (dx * dx + dy * dy) ** 0.5
        k = int(seg // step_m)
        for j in range(1, k + 1):
            f = j * step_m / seg
            xs.append(x[i - 1] + dx * f)
            ys.append(y[i - 1] + dy * f)
        xs.append(x[i])
        ys.append(y[i])
    return np.array(xs), np.array(ys)


class TrackMatcher:
    """Nearest-vertex map matching of a GPX track onto routable edges."""

    def __init__(self, rg: RoutingGraph, step_m: float = 15.0):
        self.rg = rg
        to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{rg.settings.metric_epsg}", always_xy=True)
        self.to_m = to_m
        xs, ys, owner = [], [], []
        for e in range(rg.n_edges):
            pm = list(rg.edge_data(e)["geom_m"].coords)
            for i in range(len(pm)):
                xs.append(pm[i][0])
                ys.append(pm[i][1])
                owner.append(e)
                if i + 1 < len(pm):  # densify long segments
                    dx, dy = pm[i + 1][0] - pm[i][0], pm[i + 1][1] - pm[i][1]
                    seg = (dx * dx + dy * dy) ** 0.5
                    k = int(seg // step_m)
                    for j in range(1, k + 1):
                        f = j * step_m / seg
                        xs.append(pm[i][0] + dx * f)
                        ys.append(pm[i][1] + dy * f)
                        owner.append(e)
        self.tree = cKDTree(np.c_[xs, ys])
        self.owner = np.array(owner)

    def match(self, points: list[tuple[float, float]], max_dist_m: float = 30.0) -> dict:
        lats = np.array([p[0] for p in points])
        lons = np.array([p[1] for p in points])
        x, y = self.to_m.transform(lons, lats)
        x, y = _densify(np.asarray(x), np.asarray(y), 10.0)
        d, i = self.tree.query(np.c_[x, y])
        ok = d <= max_dist_m
        edges = self.owner[i[ok]]
        n_pts = len(points)
        hits: dict[str, int] = {}
        first: dict[str, int] = {}
        for e in edges:
            key = str(self.rg.eid[e])
            hits[key] = hits.get(key, 0) + 1
            first.setdefault(key, int(e))
        # points near an intersection also touch the cross street; with the track densified
        # to 10 m, a ridden edge collects many hits while a touched cross street gets 1-2
        unique = {k: e for k, e in first.items() if hits[k] >= 3 or self.rg.length[e] < 40}
        eidx = np.array(list(unique.values()), dtype=np.int64)
        length = self.rg.length[eidx] if len(eidx) else np.zeros(0)
        banned = self.rg.banned[eidx] if len(eidx) else np.zeros(0, dtype=bool)
        return {
            "points": n_pts,
            "matched_points": int(ok.sum()),
            "matched_fraction": float(ok.mean()) if len(ok) else 0.0,
            "edges": [int(e) for e in eidx],
            "matched_miles": float(length.sum()) / MILE_M,
            "banned_miles": float(length[banned].sum()) / MILE_M,
            "banned_roads": sorted(
                {str(self.rg.edge_data(int(e)).get("name")) for e in eidx[banned]}
            ),
            "miles_by_lts": {
                c: float(length[self.rg.lts[eidx] == c].sum()) / MILE_M for c in (1, 2, 3, 4)
            },
        }
