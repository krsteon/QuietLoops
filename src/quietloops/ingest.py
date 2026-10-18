"""PBF -> cycling network graph with LTS, bans and elevation.

Pipeline (all cached under data/raw, rebuilt into data/derived by `quietloops build`):
  1. pyrosm reads the Geofabrik PBF inside bbox = home +- radius.
  2. osmnx.simplify_graph merges degree-2 chains so edges run intersection to intersection.
  3. Per-edge tags -> LTS class, multipliers, routable/display-only flags.
  4. Bans from config/bans.geojson matched by buffered geometry and/or name/ref.
  5. Node + vertex elevations from USGS 3DEP; per-edge gain/loss/max grade.
"""

from __future__ import annotations

import json
import logging
import math
import pickle
import time
from pathlib import Path

import networkx as nx
import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, Point, shape
from shapely.ops import transform as shp_transform

from . import stress
from .config import MILE_M, Settings, load_bans, load_lts_rules
from .elevation import ElevationSampler, gain_and_grades, sample_valhalla

log = logging.getLogger(__name__)

# banned-road edges shorter than this are intersection connectors (crossings)
CROSSING_CONNECTOR_M = 30.0

TAG_COLUMNS = [
    "highway",
    "name",
    "ref",
    "maxspeed",
    "lanes",
    "oneway",
    "surface",
    "cycleway",
    "cycleway:left",
    "cycleway:right",
    "cycleway:both",
    "shoulder",
    "bicycle",
    "access",
    "service",
    "foot",
    "junction",
    "lit",
    "sidewalk",
    "tracktype",
    "width",
    # car-free classification (carfree.py): access to cars, MTB / hiking grades, trail state
    "motor_vehicle",
    "vehicle",
    "segregated",
    "mtb:scale",
    "mtb:scale:imba",
    "sac_scale",
    "smoothness",
    "informal",
    "trail_visibility",
    "operator",
    "footway",
]
# tags pyrosm does not read as columns by default (motor_vehicle, segregated, smoothness and
# footway already are; listing them again would duplicate the column)
EXTRA_ATTRIBUTES = [
    "cycleway:left",
    "cycleway:right",
    "cycleway:both",
    "shoulder",
    "vehicle",
    "mtb:scale",
    "mtb:scale:imba",
    "sac_scale",
    "informal",
    "trail_visibility",
    "operator",
]
# lifted from pyrosm's `tags` JSON when the column is missing
TAGS_JSON_KEYS = [
    "shoulder",
    "cycleway:left",
    "cycleway:right",
    "cycleway:both",
    "parking:both",
    "parking:lane:both",
    "smoothness",
    "motor_vehicle",
    "vehicle",
    "segregated",
    "mtb:scale",
    "mtb:scale:imba",
    "sac_scale",
    "informal",
    "trail_visibility",
    "operator",
    "footway",
    "bicycle",
    "foot",
    "access",
    "tracktype",
]
# edges whose values differ on any of these must not be merged by simplification
DIFFER_ATTRS = [
    "highway",
    "name",
    "ref",
    "maxspeed",
    "lanes",
    "oneway",
    "surface",
    "cycleway",
    "shoulder",
    "bicycle",
    "access",
    "service",
    # a rail-trail must never be merged into the singletrack it meets (no width: noisy)
    "foot",
    "segregated",
    "mtb:scale",
    "sac_scale",
    "smoothness",
    "tracktype",
    "informal",
    "motor_vehicle",
]


def edge_id(u: int, v: int) -> str:
    """Undirected, key-less edge identifier used for user prefs and display."""
    return f"{min(u, v)}-{max(u, v)}"


def download_pbf(settings: Settings, parallel: int = 32) -> Path:
    """Fetch the PBF into data/raw with parallel range requests. Never re-downloads."""
    import httpx

    path = settings.pbf_path
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    url = settings.pbf_url
    with httpx.Client(follow_redirects=True, timeout=120) as client:
        head = client.head(url)
        head.raise_for_status()
        size = int(head.headers["content-length"])
        chunk = math.ceil(size / parallel)
        log.info("downloading %s (%.0f MB) in %d parts", url, size / 1e6, parallel)
        from concurrent.futures import ThreadPoolExecutor

        def fetch(i: int) -> bytes:
            start, end = i * chunk, min(size - 1, (i + 1) * chunk - 1)
            for attempt in range(5):
                try:
                    r = client.get(url, headers={"Range": f"bytes={start}-{end}"})
                    r.raise_for_status()
                    return r.content
                except httpx.HTTPError:
                    if attempt == 4:
                        raise
                    time.sleep(2)
            raise RuntimeError("unreachable")

        with ThreadPoolExecutor(max_workers=parallel) as ex:
            parts = list(ex.map(fetch, range(parallel)))
    tmp = path.with_suffix(".pbf.part")
    with open(tmp, "wb") as f:
        for p in parts:
            f.write(p)
    if tmp.stat().st_size != size:
        tmp.unlink()
        raise RuntimeError("PBF download size mismatch")
    tmp.rename(path)
    return path


def _clean(v):
    """NaN/empty -> None; numpy scalars -> python; keep lists."""
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    if isinstance(v, np.generic):
        return v.item()
    if isinstance(v, list | tuple):
        vals = [_clean(x) for x in v]
        vals = [x for x in vals if x is not None]
        if not vals:
            return None
        return vals[0] if len(vals) == 1 else vals
    return v


def _merge_tags_json(data: dict) -> None:
    """pyrosm stores non-column tags as a JSON string in `tags`; lift the ones we use."""
    raw = data.pop("tags", None)
    if not raw or not isinstance(raw, str):
        return
    try:
        extra = json.loads(raw)
    except json.JSONDecodeError:
        return
    for k in TAGS_JSON_KEYS:
        if k in extra and data.get(k) is None:
            data[k] = extra[k]


def load_raw_graph(settings: Settings, radius_miles: float) -> nx.MultiDiGraph:
    """Read the PBF with pyrosm inside the bbox and return a raw (unsimplified) graph."""
    from pyrosm import OSM

    rules = load_lts_rules(settings.root)
    bbox = settings.bbox(radius_miles)
    t0 = time.time()
    osm = OSM(str(settings.pbf_path), bounding_box=list(bbox))
    nodes, edges = osm.get_network(
        network_type="all", nodes=True, extra_attributes=EXTRA_ATTRIBUTES
    )
    log.info(
        "pyrosm: %d nodes, %d edge segments in %.0fs", len(nodes), len(edges), time.time() - t0
    )
    # keep rideable roads + major roads (display/crossings); drop driveways, footways, steps...
    cols = [c for c in TAG_COLUMNS if c in edges.columns]
    records = edges[cols].to_dict("records")
    keep = np.array(
        [stress.is_routable(r, rules) or stress.is_display_only(r, rules) for r in records],
        dtype=bool,
    )
    edges = edges.loc[keep].copy()
    # bicycles may ride both ways on oneway streets tagged oneway:bicycle=no
    if "oneway:bicycle" in edges.columns:
        two_way = edges["oneway:bicycle"].astype(str).str.lower() == "no"
        edges.loc[two_way, "oneway"] = "no"
    used = set(edges["u"]) | set(edges["v"])
    nodes = nodes.loc[nodes["id"].isin(used)].copy()
    log.info("filtered to %d edge segments, %d nodes", len(edges), len(nodes))
    # network_type="cycling" makes pyrosm honour oneway / oneway=-1 / oneway:bicycle;
    # with "all" it forces every edge bidirectional
    G = osm.to_graph(
        nodes,
        edges,
        graph_type="networkx",
        network_type="cycling",
        osmnx_compatible=True,
        simplify=False,
    )
    G.graph["crs"] = "EPSG:4326"
    G.graph["simplified"] = False
    return G


def _edge_tags(data: dict) -> dict:
    return {k: data.get(k) for k in TAG_COLUMNS + ["parking:both", "parking:lane:both"]}


def simplify(G: nx.MultiDiGraph) -> nx.MultiDiGraph:
    import osmnx as ox

    for _u, _v, _k, d in G.edges(keys=True, data=True):
        _merge_tags_json(d)
        for key in list(d.keys()):
            if key in ("geometry",):
                continue
            d[key] = _clean(d[key])
        for key in DIFFER_ATTRS:
            d.setdefault(key, None)
    keep_node = {"x", "y", "osmid"}
    for _n, d in G.nodes(data=True):
        for key in list(d.keys()):
            if key not in keep_node:
                d.pop(key)
    G = ox.simplification.simplify_graph(G, edge_attrs_differ=DIFFER_ATTRS)
    return G


def _bearing(p0, p1) -> float:
    lon0, lat0 = p0
    lon1, lat1 = p1
    dlon = math.radians(lon1 - lon0)
    y = math.sin(dlon) * math.cos(math.radians(lat1))
    x = math.cos(math.radians(lat0)) * math.sin(math.radians(lat1)) - math.sin(
        math.radians(lat0)
    ) * math.cos(math.radians(lat1)) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def annotate(G: nx.MultiDiGraph, settings: Settings, rules: dict) -> None:
    """Geometry, projected length, LTS and flags on every edge."""
    to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True)
    for u, v, _k, d in G.edges(keys=True, data=True):
        geom = d.get("geometry")
        if geom is None:
            geom = LineString(
                [(G.nodes[u]["x"], G.nodes[u]["y"]), (G.nodes[v]["x"], G.nodes[v]["y"])]
            )
            d["geometry"] = geom
        coords = list(geom.coords)
        ux, uy = G.nodes[u]["x"], G.nodes[u]["y"]
        d_first = (coords[0][0] - ux) ** 2 + (coords[0][1] - uy) ** 2
        d_last = (coords[-1][0] - ux) ** 2 + (coords[-1][1] - uy) ** 2
        if d_last < d_first:  # stored v -> u: flip so gain/profile follow travel direction
            geom = LineString(coords[::-1])
            d["geometry"] = geom
        pgeom = shp_transform(to_m.transform, geom)
        d["geom_m"] = pgeom
        d["length_m"] = float(pgeom.length)
        tags = _edge_tags(d)
        lts, rule = stress.classify_lts(tags, rules)
        d["lts"] = lts
        d["lts_rule"] = rule
        d["lts_mult"] = stress.lts_multiplier(lts, rules)
        d["routable"] = stress.is_routable(tags, rules)
        d["display_only"] = stress.is_display_only(tags, rules)
        d["major"] = stress.is_major_road(tags)
        d["unpaved"] = stress.is_unpaved(tags, rules)
        d["maxspeed_mph"] = stress.effective_maxspeed(tags, rules)
        # False = maxspeed_mph is the class default from lts_rules.yaml, not a posted limit
        d["maxspeed_tagged"] = stress.parse_maxspeed(tags.get("maxspeed")) is not None
        d["lanes_n"] = stress.effective_lanes(tags, rules)
        d["name"] = _clean(d.get("name"))
        d["ref"] = _clean(d.get("ref"))
        d["eid"] = edge_id(u, v)
        coords = list(geom.coords)
        d["bearing_start"] = _bearing(coords[0], coords[1])
        d["bearing_end"] = _bearing(coords[-2], coords[-1])
        d["ban_ids"] = []
        d["ban_mult"] = 1.0
        # OSM keys with colons are stored under python-friendly names
        for osm_key, attr in RENAMED_ATTRS.items():
            if osm_key in d:
                d[attr] = _clean(d.pop(osm_key))
        for key in list(d.keys()):
            if key not in KEEP_EDGE_ATTRS:
                d.pop(key)


RENAMED_ATTRS = {"mtb:scale": "mtb_scale", "mtb:scale:imba": "mtb_scale_imba"}

KEEP_EDGE_ATTRS = {
    "osmid",
    "geometry",
    "geom_m",
    "length_m",
    "lts",
    "lts_rule",
    "lts_mult",
    "routable",
    "display_only",
    "major",
    "unpaved",
    "maxspeed_mph",
    "maxspeed_tagged",
    "lanes_n",
    "name",
    "ref",
    "highway",
    "surface",
    "oneway",
    "cycleway",
    "shoulder",
    "eid",
    "bearing_start",
    "bearing_end",
    "ban_ids",
    "ban_mult",
    "crossing_of",
    "gain_m",
    "loss_m",
    "max_grade",
    "elev",
    "length",
    # access + trail tags for the car-free classification (carfree.py)
    "bicycle",
    "foot",
    "access",
    "motor_vehicle",
    "vehicle",
    "segregated",
    "tracktype",
    "smoothness",
    "sac_scale",
    "informal",
    "trail_visibility",
    "operator",
    "footway",
    "mtb_scale",
    "mtb_scale_imba",
}


def _names_of(d: dict) -> set[str]:
    vals = set()
    for key in ("name", "ref"):
        v = d.get(key)
        if isinstance(v, list):
            vals.update(str(x).lower() for x in v)
        elif v:
            vals.add(str(v).lower())
    out = set()
    for v in vals:
        out.update(p.strip() for p in v.split(";"))
    return out


def apply_bans(G: nx.MultiDiGraph, settings: Settings, rules: dict, bans: dict) -> dict[str, int]:
    """Mark edges hit by each ban feature. Returns {ban_id: matched edge count}."""
    to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True)
    ban_mult = float(rules["multipliers"]["ban"])
    counts: dict[str, int] = {}
    for feat in bans["features"]:
        props = feat["properties"]
        bid = props["id"]
        names = {n.lower() for n in props.get("match_names", [])}
        refs = {r.lower() for r in props.get("match_refs", [])}
        require_tag = bool(props.get("require_tag_match", True))
        buffer_m = float(props.get("buffer_m", 15))
        zone = None
        if feat.get("geometry"):
            g = shape(feat["geometry"])
            zone = shp_transform(to_m.transform, g)
            if zone.geom_type in ("LineString", "MultiLineString", "Point"):
                zone = zone.buffer(buffer_m)
            elif buffer_m > 0:
                zone = zone.buffer(buffer_m)
        n = 0
        connectors = 0
        for _u, _v, _k, d in G.edges(keys=True, data=True):
            # names take precedence: a ref alone (CR 694) also covers tolerated streets
            # such as Main Street, so refs only count when no names are listed
            tag_hit = bool(_names_of(d) & (names if names else refs))
            if zone is not None:
                geo_hit = d["geom_m"].intersects(zone)
                # require most of the edge to be in the corridor, so a cross street that
                # merely touches the corridor is not banned
                if geo_hit:
                    inter = d["geom_m"].intersection(zone).length
                    geo_hit = inter >= 0.5 * d["length_m"] or inter >= 60
                hit = geo_hit and (tag_hit or not require_tag)
            else:
                hit = tag_hit
            if hit and d["length_m"] < CROSSING_CONNECTOR_M:
                # a few-metre stub of the banned road between two cross-street nodes is
                # how OSM models an intersection; using it is crossing, not riding along
                d["crossing_of"] = bid
                connectors += 1
                hit = False
            if hit:
                d["ban_ids"].append(bid)
                d["ban_mult"] = ban_mult
                n += 1
        counts[bid] = n
        if connectors:
            log.info("ban %s: %d short connector edges left as crossings", bid, connectors)
        log.info("ban %s matched %d edges", bid, n)
    return counts


def add_elevation(G: nx.MultiDiGraph, settings: Settings, radius_miles: float) -> str:
    """Sample elevation at every geometry vertex; returns the source used."""
    bbox = settings.bbox(radius_miles)
    source = settings.elevation_source
    sampler = None
    if source == "3dep":
        try:
            sampler = ElevationSampler(settings, bbox)
        except Exception as e:  # noqa: BLE001 - fall back on any failure
            log.warning("3DEP elevation failed (%s); falling back to Valhalla", e)
            source = "valhalla"

    # unique vertex list across all edges
    verts: list[tuple[float, float]] = []
    index: dict[tuple[float, float], int] = {}
    for _u, _v, _k, d in G.edges(keys=True, data=True):
        for c in d["geometry"].coords:
            key = (round(c[0], 7), round(c[1], 7))
            if key not in index:
                index[key] = len(verts)
                verts.append(key)
    lons = np.array([p[0] for p in verts])
    lats = np.array([p[1] for p in verts])
    if sampler is not None:
        elev = sampler.sample(lons, lats)
    elif source == "valhalla":
        try:
            elev = sample_valhalla(settings, lons, lats)
        except Exception as e:  # noqa: BLE001
            log.warning("Valhalla elevation failed (%s); elevation disabled", e)
            source = "none"
            elev = np.zeros(len(verts), dtype=np.float32)
    else:
        source = "none"
        elev = np.zeros(len(verts), dtype=np.float32)

    for _u, _v, _k, d in G.edges(keys=True, data=True):
        coords = list(d["geometry"].coords)
        idx = [index[(round(c[0], 7), round(c[1], 7))] for c in coords]
        e = elev[idx].astype(np.float64)
        pm = list(d["geom_m"].coords)
        dist = np.zeros(len(pm))
        for i in range(1, len(pm)):
            dist[i] = dist[i - 1] + math.hypot(pm[i][0] - pm[i - 1][0], pm[i][1] - pm[i - 1][1])
        gain, loss, mx = gain_and_grades(dist, e)
        d["gain_m"], d["loss_m"], d["max_grade"] = gain, loss, mx
        d["elev"] = [round(float(x), 1) for x in np.nan_to_num(e, nan=0.0)]
    for _n, d in G.nodes(data=True):
        key = (round(d["x"], 7), round(d["y"], 7))
        i = index.get(key)
        d["elev"] = float(elev[i]) if i is not None and not np.isnan(elev[i]) else 0.0
    return source


def nearest_node(G: nx.MultiDiGraph, lat: float, lon: float, routable_only: bool = True) -> int:
    best, best_d = None, float("inf")
    for n, d in G.nodes(data=True):
        if routable_only and not d.get("routable", True):
            continue
        dd = (d["x"] - lon) ** 2 * math.cos(math.radians(lat)) ** 2 + (d["y"] - lat) ** 2
        if dd < best_d:
            best, best_d = n, dd
    return best


def mark_components(G: nx.MultiDiGraph) -> int:
    """Flag nodes touched by routable edges; keep the largest routable component."""
    R = nx.Graph()
    for u, v, _k, d in G.edges(keys=True, data=True):
        if d["routable"]:
            R.add_edge(u, v)
    comps = sorted(nx.connected_components(R), key=len, reverse=True)
    main = comps[0] if comps else set()
    for n, d in G.nodes(data=True):
        d["routable"] = n in main
    for _u, _v, _k, d in G.edges(keys=True, data=True):
        if d["routable"] and not (_u in main and _v in main):
            d["routable"] = False
    return len(main)


def build(settings: Settings, radius_miles: float | None = None) -> nx.MultiDiGraph:
    radius = radius_miles or settings.radius_miles
    rules = load_lts_rules(settings.root)
    bans = load_bans(settings.root)
    download_pbf(settings)
    t0 = time.time()
    G = load_raw_graph(settings, radius)
    G = simplify(G)
    log.info(
        "simplified: %d nodes, %d edges (%.0fs)",
        G.number_of_nodes(),
        G.number_of_edges(),
        time.time() - t0,
    )
    annotate(G, settings, rules)
    counts = apply_bans(G, settings, rules, bans)
    source = add_elevation(G, settings, radius)
    main_size = mark_components(G)
    home = nearest_node(G, settings.home_lat, settings.home_lon)
    G.graph.update(
        {
            "radius_miles": radius,
            "home_node": home,
            "home": (settings.home_lat, settings.home_lon),
            "ban_counts": counts,
            "elevation_source": source,
            "main_component_size": main_size,
            "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    return G


def save_graph(G: nx.MultiDiGraph, settings: Settings) -> Path:
    settings.derived_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.graph_path, "wb") as f:
        pickle.dump(G, f, protocol=pickle.HIGHEST_PROTOCOL)
    return settings.graph_path


def load_graph(settings: Settings) -> nx.MultiDiGraph:
    with open(settings.graph_path, "rb") as f:
        return pickle.load(f)  # noqa: S301 - our own derived file


def export_stress_geojson(G: nx.MultiDiGraph, settings: Settings) -> Path:
    """One feature per undirected edge (dedupe reverse directions)."""
    seen: set[str] = set()
    feats = []
    to_wgs = Transformer.from_crs(f"EPSG:{settings.metric_epsg}", "EPSG:4326", always_xy=True)
    for _u, _v, _k, d in G.edges(keys=True, data=True):
        if d["eid"] in seen:
            continue
        seen.add(d["eid"])
        # simplify ~1.5 m in projected space for a lighter file (display only)
        geom = d["geometry"]
        if len(geom.coords) > 2:
            geom = shp_transform(to_wgs.transform, d["geom_m"].simplify(1.5))
        coords = [[round(x, 6), round(y, 6)] for x, y in geom.coords]
        feats.append(
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {
                    "eid": d["eid"],
                    "lts": d["lts"],
                    "mult": d["lts_mult"] * d["ban_mult"],
                    "name": _scalar(d.get("name")),
                    "ref": _scalar(d.get("ref")),
                    "class": _scalar(d.get("highway")),
                    "maxspeed": d["maxspeed_mph"],
                    "maxspeed_tagged": bool(d.get("maxspeed_tagged")),
                    "surface": _scalar(d.get("surface")),
                    "grade": round(d.get("max_grade", 0.0), 3),
                    "length_mi": round(d["length_m"] / MILE_M, 3),
                    "routable": bool(d["routable"]),
                    "banned": bool(d["ban_ids"]),
                },
            }
        )
    settings.derived_dir.mkdir(parents=True, exist_ok=True)
    out = settings.stress_geojson_path
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection", "features": feats}, f)
    return out


def _scalar(v):
    if isinstance(v, list):
        return "; ".join(str(x) for x in v)
    return v


def home_point(settings: Settings) -> Point:
    return Point(settings.home_lon, settings.home_lat)
