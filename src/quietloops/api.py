"""FastAPI app: static web UI + JSON endpoints for stress map, routing, loops, GPX, prefs,
the trail/route browse layers (/browse, /browse/sources, /linkouts) and the personal route
library (/library: import files or links, list, delete, match + explain)."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, conlist, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from .config import (
    load_bans,
    load_secrets,
    load_settings,
    load_user_prefs,
    load_yaml_config,
    save_user_prefs,
)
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


def graph_or_503() -> RoutingGraph:
    """The routing graph, or 503 with a hint when `make build` has not produced it yet
    (endpoints that only read the library or the browse layers never call this)."""
    if _rg is None and not load_settings().graph_path.exists():
        raise HTTPException(503, "no routing graph yet: run `make build` on the server")
    return get_graph()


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
    # car-free paths: 0 off, 0.5 prefer (the UI default), 1 seek out (DECISIONS.md 60)
    carfree: float = Field(0.5, ge=0, le=1)
    banned_eids: list[str] = Field(default_factory=list)
    preferred_eids: list[str] = Field(default_factory=list)


NAME_MAX = 120


class RouteIn(BaseModel):
    """Either points (snapped and routed) or path (an exact node sequence, e.g. a car-free
    option's "path": every consecutive pair must still be an edge, else 409)."""

    points: list[LatLon] | None = Field(None, min_length=1)  # [[lat, lon], ...] ordered
    path: list[int] | None = Field(None, min_length=2)  # OSM node ids
    protect: list[int] = Field(default_factory=list)  # OSM node ids the route must keep
    name: str | None = None  # cut to NAME_MAX (library names can be long)
    prefs: PrefsIn = Field(default_factory=PrefsIn)
    close_loop: bool = False  # append home at the end (points only)

    _check_points = field_validator("points")(lambda v: _check_points(v) if v is not None else v)

    @model_validator(mode="after")
    def _one_of(self):
        if (self.points is None) == (self.path is None):
            raise ValueError("give exactly one of points or path")
        return self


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
    from .carfree import trail_options
    from .explain import explain_route
    from .routing import build_route, route_points, snap_points

    rg = get_graph()
    prefs = _prefs(body.prefs)
    if body.path is not None:
        # an applied car-free option (or any exact route): re-validated and recomputed here,
        # nothing the client sent about it is trusted
        idx = [rg.node_index.get(int(n)) for n in body.path]
        edges = []
        for a, b in zip(idx[:-1], idx[1:], strict=True):
            e = rg._best.get((a, b)) if a is not None and b is not None else None
            if e is None:
                raise HTTPException(409, "This route is out of date; plan it again.")
            edges.append(e)
        protect = {rg.node_index[int(n)] for n in body.protect if int(n) in rg.node_index}
        protect &= set(idx)
        r = build_route(rg, edges, prefs, protect=sorted(protect))
        name = (body.name or "").strip()[:NAME_MAX] or f"Route {r.distance_mi:.1f} mi"
    else:
        pts = [(p[0], p[1]) for p in body.points]
        if body.close_loop:
            pts.append((rg.settings.home_lat, rg.settings.home_lon))
        if len(pts) < 2:
            raise HTTPException(400, "need at least two points")
        r = route_points(rg, pts, prefs)
        if r is None:
            raise HTTPException(422, "no route between those points")
        # the tapped via-points: a car-free option never skips one
        protect = set(snap_points(rg, pts)[1:-1])
        r.extra["protect"] = [int(rg.node_ids[n]) for n in sorted(protect)]
        name = None
    opts = trail_options(rg, r, prefs, protect_nodes=protect)
    d = r.to_dict()
    d["name"] = name or f"Manual route {d['distance_mi']:.1f} mi"
    d["trail_options"] = opts
    d["explain"] = explain_route(rg, r, prefs, options=opts["options"])
    return d


@app.post("/loops")
def loops(body: LoopsIn) -> dict:
    from .loops import LoopRequest, carfree_hint, generate

    rg = get_graph()
    req = LoopRequest.from_dict(body.model_dump())
    prefs = _prefs(body.prefs)
    cands = generate(rg, req, prefs)
    return {
        "candidates": cands,
        "request": body.model_dump(),
        "carfree_hint": carfree_hint(rg, cands),
    }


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
    from .carfree import EdgeCF, cf_key, label

    e = rg.cf_info.get(cf_key(d)) or EdgeCF()
    return {
        "carfree": {
            "cls": e.cls,
            "label": label(rg.cf_cfg, e.cls) if e.cls >= 1 else None,
            "reason": e.reason,
            "unverified": e.unverified,
            "sidepath": e.sidepath,
            "agency": e.agency,
            "closed_reason": rg.closed_reason[idxs[0]] if e.cls == -2 else None,
        },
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


# ---------- trail / route browse layers (never touch the routing graph) ----------
BROWSE_LIMIT_MAX = 5000
_layers_lock = threading.Lock()
_layers_cache: dict[str, Any] = {"key": None, "index": None}


def _layer_index():
    """LayerIndex over data/derived/layers.geojson, reloaded when the file changes."""
    from .layers import LayerIndex

    path = load_settings().layers_geojson_path
    if not path.exists():
        return None
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _layers_lock:
        if _layers_cache["key"] != key:
            _layers_cache["index"] = LayerIndex.from_path(path)
            _layers_cache["key"] = key
        return _layers_cache["index"]


def _parse_bbox(bbox: str) -> tuple[float, float, float, float]:
    try:
        vals = [float(x) for x in bbox.split(",")]
    except ValueError:
        raise HTTPException(422, "bbox must be four numbers: minLon,minLat,maxLon,maxLat") from None
    if len(vals) != 4 or any(v != v for v in vals):  # v != v catches NaN
        raise HTTPException(422, "bbox must be four numbers: minLon,minLat,maxLon,maxLat")
    x0, y0, x1, y1 = vals
    for lon in (x0, x1):
        if not -180 <= lon <= 180:
            raise HTTPException(422, f"bbox longitude {lon} out of range [-180, 180]")
    for lat in (y0, y1):
        if not -90 <= lat <= 90:
            raise HTTPException(422, f"bbox latitude {lat} out of range [-90, 90]")
    if x0 >= x1 or y0 >= y1:
        raise HTTPException(422, "bbox must have minLon < maxLon and minLat < maxLat")
    return x0, y0, x1, y1


def _csv(value: str | None) -> set[str] | None:
    if not value:
        return None
    return {v.strip() for v in value.split(",") if v.strip()} or None


@app.get("/browse")
def browse(
    bbox: str,
    kinds: str | None = None,
    sources: str | None = None,
    limit: int = Query(1500, ge=1),
    zoom: float | None = Query(None, ge=0, le=24),
) -> dict:
    """Trail/route features intersecting bbox (GeoJSON), optionally simplified for a zoom.

    The rider's own library tracks come first (source "library", kind own_ride /
    saved_route / club_route), simplified for the zoom like the trails; they count toward
    the limit (longest first when there are more), the trail layers get the rest."""
    box_ = _parse_bbox(bbox)
    kinds_, sources_ = _csv(kinds), _csv(sources)
    limit = min(limit, BROWSE_LIMIT_MAX)
    mine = _library_features(box_, kinds_, sources_, zoom)
    n_mine = len(mine)
    if n_mine > limit:
        mine = sorted(mine, key=lambda f: -f["properties"]["length_m"])[:limit]
    idx = _layer_index()
    if idx is None:
        return {
            "type": "FeatureCollection",
            "features": mine,
            "total": n_mine,
            "truncated": n_mine > len(mine),
            "hint": "no trail/route layers yet: run `make layers` (or `make build`)",
        }
    res = idx.query(box_, kinds_, sources_, limit - len(mine), zoom)
    res["features"] = mine + res["features"]
    res["total"] += n_mine
    res["truncated"] = res["truncated"] or n_mine > len(mine)
    return res


def _library_features(
    box_, kinds: set[str] | None, sources: set[str] | None, zoom: float | None = None
) -> list[dict]:
    from .library import KINDS as LIB_KINDS
    from .library import Library

    if sources is not None and "library" not in sources:
        return []
    if kinds is not None and not kinds & set(LIB_KINDS):
        return []
    feats = Library(load_settings()).features_in_bbox(
        box_, kinds & set(LIB_KINDS) if kinds else None, zoom
    )
    for n, f in enumerate(feats):
        f["id"] = 10_000_000 + n  # numeric feature ids never collide with layer indices
    return feats


@app.get("/browse/sources")
def browse_sources() -> dict:
    """Source + overlay metadata for the UI legend: labels, counts, attribution, enabled."""
    from .layers import BIKE_USES, KINDS, load_layers_config

    s = load_settings()
    cfg = load_layers_config(s.root)
    idx = _layer_index()
    built = (idx.meta.get("sources") if idx else None) or {}
    counts = idx.counts() if idx else {}
    sources = []
    for src in cfg["sources"]:
        b = built.get(src["id"], {})
        sources.append(
            {
                "id": src["id"],
                "label": src.get("label", src["id"]),
                "kind": src.get("kind"),
                "attribution": src.get("attribution"),
                "disclaimer": src.get("disclaimer"),
                "licence": src.get("licence"),
                "note": src.get("note"),
                "enabled": bool(src.get("enabled", True)),
                "count": counts.get(src["id"], 0),
                "dropped_duplicates": b.get("dropped", 0),
                "status": b.get("status", "not built"),
            }
        )
    from .library import Library

    n_lib = len(Library(s).entries())
    sources.append(
        {
            "id": "library",
            "label": "My library",
            "kind": "library",
            # credits are per track (Ride with GPS items carry their own), shown on its card
            "attribution": None,
            "disclaimer": None,
            "licence": None,
            "note": "your imported rides and routes (data/library)",
            "enabled": True,
            "count": n_lib,
            "dropped_duplicates": 0,
            "status": "ok",
        }
    )
    return {
        "built": idx is not None,
        "library_count": n_lib,
        "built_at": idx.meta.get("built_at") if idx else None,
        "bbox": idx.meta.get("bbox") if idx else None,
        "kinds": list(KINDS),
        "bike_uses": list(BIKE_USES),
        "sources": sources,
        "overlays": cfg["overlays"],
        "hint": None if idx else "run `make layers` (or `make build`)",
    }


@app.get("/linkouts")
def linkouts() -> dict:
    """Open-this-view-in URL templates from config/linkouts.yaml (nothing is fetched)."""
    cfg = load_yaml_config("linkouts.yaml")
    return {"linkouts": cfg.get("linkouts", [])}


# ---------- personal route library (never needs the graph, except /match) ----------
LibKind = Literal["own_ride", "saved_route", "club_route"]


class ImportUrlIn(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    kind: LibKind | None = None


class MatchIn(BaseModel):
    prefs: PrefsIn = Field(default_factory=PrefsIn)


def _library():
    from .library import Library

    return Library(load_settings())


@app.post("/library/import")
async def library_import(
    request: Request,
    filename: str = Query(..., min_length=1, max_length=255),
    kind: LibKind | None = None,
) -> dict:
    """Raw file body (GPX / FIT / TCX / KML / .gz / zip / Strava archive) + ?filename=."""
    from .library import UnreadableFile, short_reason

    lib = _library()
    mb = float(lib.icfg.get("max_upload_mb", 60))
    cap = int(mb * 2**20)
    too_big = f"file is larger than {mb:g} MB; import big archives with `make import FILES=...`"
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise HTTPException(413, too_big)
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > cap:
            raise HTTPException(413, too_big)
    if not buf:
        raise HTTPException(422, "empty upload")
    try:
        report = await run_in_threadpool(lib.import_bytes, bytes(buf), filename, kind)
    except UnreadableFile as e:
        # plain language for the rider; the parser's detail goes to the server log
        log.info("import of %s failed: %s", filename, e)
        raise HTTPException(
            422,
            f"{filename} couldn't be imported ({short_reason(e)}). Export it again as a GPX, "
            "FIT or TCX file (or the whole Strava archive) and import that.",
        ) from e
    return report.to_dict()


@app.post("/library/import-url")
def library_import_url(body: ImportUrlIn) -> dict:
    """A pasted link: Ride with GPS through the optional connector, anything else a bookmark."""
    from .library import ConnectorError

    try:
        return _library().import_url(body.url, body.kind)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    except ConnectorError as e:
        raise HTTPException(502, str(e)) from e


@app.get("/library")
def library_list() -> dict:
    from .library import KINDS as LIB_KINDS

    lib = _library()
    creds = load_secrets(lib.settings.root).get("ridewithgps") or {}
    return {
        "entries": lib.entries(),
        "bookmarks": lib.bookmarks(),
        "kinds": list(LIB_KINDS),
        "connectors": {"rwgps": bool(creds.get("api_key") and creds.get("auth_token"))},
        "max_upload_mb": lib.icfg.get("max_upload_mb", 60),
    }


@app.get("/library/{entry_id}")
def library_get(entry_id: str) -> dict:
    entry = _library().get(entry_id)
    if entry is None:
        raise HTTPException(404, "no such library entry")
    return entry


@app.delete("/library/{entry_id}")
def library_delete(entry_id: str) -> dict:
    if not _library().delete(entry_id):
        raise HTTPException(404, "no such library entry")
    return {"deleted": entry_id}


@app.post("/library/{entry_id}/match")
def library_match(entry_id: str, body: MatchIn | None = None) -> dict:
    """Map-match a library track onto the graph -> the same Route dict as /route, plus
    "match" (quality, gaps) and "explain" (What to expect)."""
    from .explain import explain_route
    from .matching import match_track

    lib = _library()
    entry = lib.get(entry_id)
    if entry is None:
        raise HTTPException(404, "no such library entry")
    rg = graph_or_503()
    prefs = _prefs((body or MatchIn()).prefs)
    m = match_track(rg, entry["lines"], prefs, lib.cfg)
    if m.route is None:
        raise HTTPException(
            422,
            f"none of this track is on the mapped roads (the map covers "
            f"{rg.G.graph.get('radius_miles', rg.settings.radius_miles):g} mi around home)",
        )
    from .carfree import trail_options

    md = m.to_dict()
    opts = trail_options(rg, m.route, prefs)
    d = m.route.to_dict()
    d.update(
        {
            "name": entry["name"],
            "library_id": entry_id,
            "kind": entry["kind"],
            "date": entry.get("date"),
            "source": entry["source"],
            "match": md,
            "trail_options": opts,
            "explain": explain_route(rg, m.route, prefs, match=md, options=opts["options"]),
        }
    )
    return d


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True})


def _web_dir() -> Path:
    return load_settings().root / "web"


app.mount("/static", StaticFiles(directory=str(_web_dir())), name="static")
