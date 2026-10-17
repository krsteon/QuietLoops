"""FastAPI app: static web UI + JSON endpoints for stress map, routing, loops, GPX, prefs."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, conlist, field_validator

from .config import load_bans, load_settings, load_user_prefs, save_user_prefs
from .graph import Prefs, RoutingGraph

log = logging.getLogger(__name__)

app = FastAPI(title="QuietLoops", version="0.1.0")
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def no_cache_for_ui(request, call_next):
    """The UI is a single page served from disk; never let the browser cache a stale
    app.js/index.html after a code change (the API responses are not cached anyway)."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


_lock = threading.Lock()
_rg: RoutingGraph | None = None


def get_graph() -> RoutingGraph:
    global _rg
    with _lock:
        if _rg is None:
            from .cli import routing_graph

            _rg = routing_graph()
        return _rg


# a single [lat, lon] pair; range-checked by _check_points below
LatLon = conlist(float, min_length=2, max_length=2)


def _check_points(points: list[list[float]]) -> list[list[float]]:
    for i, (lat, lon) in enumerate(points):
        if not -90 <= lat <= 90:
            raise ValueError(f"point {i}: latitude {lat} out of range [-90, 90]")
        if not -180 <= lon <= 180:
            raise ValueError(f"point {i}: longitude {lon} out of range [-180, 180]")
    return points


class PrefsIn(BaseModel):
    hill_tolerance: float = Field(0.5, ge=0, le=1)
    stress_cap: int = Field(4, ge=1, le=4)
    avoid_unpaved: bool = False
    morning_commute: bool = False
    banned_eids: list[str] = Field(default_factory=list)
    preferred_eids: list[str] = Field(default_factory=list)


class RouteIn(BaseModel):
    points: list[LatLon] = Field(min_length=1)  # [[lat, lon], ...] ordered, first is start
    prefs: PrefsIn = Field(default_factory=PrefsIn)
    close_loop: bool = False  # append home at the end

    _check_points = field_validator("points")(_check_points)


class LoopsIn(BaseModel):
    distance_mi: float = Field(10, ge=1, le=60)
    hill_tolerance: float = Field(0.5, ge=0, le=1)
    stress_cap: int = Field(4, ge=1, le=4)
    mode: Literal["loop", "out_and_back"] = "loop"
    bearing: float | None = None
    must_visit: list[LatLon] = Field(default_factory=list)
    reuse_strength: float = Field(3.0, ge=1, le=20)
    n: int = Field(5, ge=1, le=10)
    prefs: PrefsIn = Field(default_factory=PrefsIn)

    _check_must_visit = field_validator("must_visit")(_check_points)


class GpxIn(BaseModel):
    route: dict[str, Any]
    name: str | None = None


class UserPrefsIn(BaseModel):
    banned: list[str] = Field(default_factory=list)
    preferred: list[str] = Field(default_factory=list)


class PrefToggleIn(BaseModel):
    eid: str
    action: str  # "ban" | "prefer" | "clear"


def _prefs(p: PrefsIn) -> Prefs:
    return Prefs.from_dict(p.model_dump(), load_user_prefs())


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_web_dir() / "index.html")


@app.get("/api/config")
def api_config() -> dict:
    s = load_settings()
    rg = get_graph()
    return {
        "home": {"lat": s.home_lat, "lon": s.home_lon, "name": s.home_name},
        "radius_miles": rg.G.graph.get("radius_miles", s.radius_miles),
        "edges": rg.n_edges,
        "elevation_source": rg.G.graph.get("elevation_source"),
        "ban_counts": rg.G.graph.get("ban_counts"),
        "user_prefs": load_user_prefs(),
    }


@app.get("/stress.geojson")
def stress_geojson() -> FileResponse:
    s = load_settings()
    if not s.stress_geojson_path.exists():
        raise HTTPException(404, "run `quietloops build` first")
    return FileResponse(s.stress_geojson_path, media_type="application/geo+json")


@app.get("/bans")
def bans() -> dict:
    data = load_bans()
    rg = get_graph()
    # add the matched edge geometry so the UI can hatch the real road, not the rough polyline
    for feat in data["features"]:
        bid = feat["properties"]["id"]
        lines = []
        seen: set[str] = set()
        for _u, _v, _k, d in rg.G.edges(keys=True, data=True):
            if bid in (d.get("ban_ids") or []) and d["eid"] not in seen:
                seen.add(d["eid"])
                lines.append([[round(x, 6), round(y, 6)] for x, y in d["geometry"].coords])
        feat["properties"]["matched_edges"] = len(lines)
        feat["matched_geometry"] = {"type": "MultiLineString", "coordinates": lines}
    return data


@app.post("/route")
def route(body: RouteIn) -> dict:
    from .routing import route_points

    rg = get_graph()
    pts = [(p[0], p[1]) for p in body.points]
    if body.close_loop:
        pts.append((rg.settings.home_lat, rg.settings.home_lon))
    if len(pts) < 2:
        raise HTTPException(400, "need at least two points")
    r = route_points(rg, pts, _prefs(body.prefs))
    if r is None:
        raise HTTPException(422, "no route between those points")
    d = r.to_dict()
    d["name"] = f"Manual route {d['distance_mi']:.1f} mi"
    return d


@app.post("/loops")
def loops(body: LoopsIn) -> dict:
    from .loops import LoopRequest, generate

    rg = get_graph()
    req = LoopRequest.from_dict(body.model_dump())
    prefs = _prefs(body.prefs)
    cands = generate(rg, req, prefs)
    return {"candidates": cands, "request": body.model_dump()}


@app.post("/gpx")
def gpx(body: GpxIn) -> Response:
    from .gpx import route_to_gpx, safe_filename

    name = body.name or body.route.get("name") or "quietloops"
    if not isinstance(name, str):
        raise HTTPException(422, "name must be a string")
    missing = [k for k in ("geometry", "turns") if k not in body.route]
    if missing:
        raise HTTPException(422, f"route is missing {', '.join(missing)}")
    try:
        xml = route_to_gpx(body.route, name)
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise HTTPException(422, f"malformed route: {e!r}") from e
    return Response(
        content=xml,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename(name)}"'},
    )


@app.get("/prefs")
def prefs_get() -> dict:
    return load_user_prefs()


@app.post("/prefs")
def prefs_set(body: UserPrefsIn) -> dict:
    return save_user_prefs(body.model_dump())


@app.post("/prefs/toggle")
def prefs_toggle(body: PrefToggleIn) -> dict:
    up = load_user_prefs()
    banned, preferred = set(up["banned"]), set(up["preferred"])
    banned.discard(body.eid)
    preferred.discard(body.eid)
    if body.action == "ban":
        banned.add(body.eid)
    elif body.action == "prefer":
        preferred.add(body.eid)
    elif body.action != "clear":
        raise HTTPException(400, "action must be ban, prefer or clear")
    return save_user_prefs({"banned": sorted(banned), "preferred": sorted(preferred)})


@app.get("/edge/{eid}")
def edge_info(eid: str) -> dict:
    rg = get_graph()
    idxs = rg.eid_to_edges.get(eid)
    if not idxs:
        raise HTTPException(404, "unknown edge")
    d = rg.edge_data(idxs[0])
    return {
        "eid": eid,
        "name": d.get("name"),
        "ref": d.get("ref"),
        "highway": d.get("highway"),
        "lts": d.get("lts"),
        "lts_rule": d.get("lts_rule"),
        "maxspeed_mph": d.get("maxspeed_mph"),
        "lanes": d.get("lanes_n"),
        "surface": d.get("surface"),
        "length_mi": round(d["length_m"] / 1609.344, 3),
        "max_grade_pct": round(d.get("max_grade", 0) * 100, 1),
        "ban_ids": d.get("ban_ids"),
    }


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True})


def _web_dir() -> Path:
    return load_settings().root / "web"


app.mount("/static", StaticFiles(directory=str(_web_dir())), name="static")
