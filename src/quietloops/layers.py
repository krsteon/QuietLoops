"""Browse layers: open trail / route sources -> one normalized data/derived/layers.geojson.

Pipeline (`quietloops layers`, also run at the end of `quietloops build`):
  1. Fetch every enabled source in config/layers.yaml, cache-first into data/raw/layers/:
     ArcGIS FeatureServer/MapServer layers (paged GeoJSON queries over the area bbox), NJDOT
     tour KMLs, and bicycle/mtb route relations read from the cached Geofabrik PBF. A failed
     download logs a warning and that source is skipped; the build never fails on layers.
  2. Normalize to one schema: id, source, source_id, kind, name, bike_use, mtb, surface,
     park, length_m (EPSG:32618), attribution, url, note, fetched_at.
  3. Dedupe across sources of the same kind in metric CRS: a lower-priority feature whose
     length lies mostly inside a buffer of higher-priority features is dropped.
  4. Write data/derived/layers.geojson; the API serves bbox queries from it (LayerIndex).
"""

from __future__ import annotations

import json
import logging
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import LineString, MultiLineString, box, mapping, shape
from shapely.strtree import STRtree

from .config import Settings, load_yaml_config

log = logging.getLogger(__name__)

BIKE_USES = ("yes", "unverified", "no", "restricted")
KINDS = ("trail", "designated_route", "tour")
# bike_use values a dedupe conflict is recorded for ("unverified" says nothing)
_STATED = {"yes", "no", "restricted"}


# ---------- fetching ----------
class Fetcher(Protocol):
    def get_json(self, url: str, params: dict | None = None) -> dict: ...

    def get_bytes(self, url: str) -> bytes: ...


class HttpFetcher:
    """httpx client with the configured User-Agent; raises on HTTP errors."""

    def __init__(self, user_agent: str, timeout_s: float = 90):
        import httpx

        self.client = httpx.Client(
            headers={"User-Agent": user_agent}, timeout=timeout_s, follow_redirects=True
        )

    def get_json(self, url: str, params: dict | None = None) -> dict:
        r = self.client.get(url, params=params)
        r.raise_for_status()
        return r.json()

    def get_bytes(self, url: str) -> bytes:
        r = self.client.get(url)
        r.raise_for_status()
        return r.content


def area_bbox(settings: Settings) -> tuple[float, float, float, float]:
    """WGS84 (minx, miny, maxx, maxy) = home +- [layers].radius_miles."""
    return settings.bbox(settings.layers_radius_miles)


def fetch_arcgis(
    url: str,
    bbox: tuple[float, float, float, float],
    fetcher: Fetcher,
    page_size: int = 2000,
    where: str = "1=1",
) -> list[dict]:
    """All features of an ArcGIS layer intersecting bbox, as GeoJSON, paging by offset.

    inSR/outSR are always 4326 (MCPC's layer is native NJ State Plane). Paging stops when a
    page is short and the server does not flag exceededTransferLimit.
    """
    params = {
        "geometry": ",".join(f"{v:.6f}" for v in bbox),
        "geometryType": "esriGeometryEnvelope",
        "inSR": 4326,
        "outSR": 4326,
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "*",
        "where": where,
        "f": "geojson",
        "resultRecordCount": page_size,
    }
    feats: list[dict] = []
    offset = 0
    for _ in range(200):  # hard stop: 400k features is far beyond any layer here
        page = fetcher.get_json(url.rstrip("/") + "/query", {**params, "resultOffset": offset})
        if "error" in page:
            raise RuntimeError(f"ArcGIS error: {page['error']}")
        got = page.get("features") or []
        feats.extend(got)
        exceeded = page.get("exceededTransferLimit") or (page.get("properties") or {}).get(
            "exceededTransferLimit"
        )
        if not got or (len(got) < page_size and not exceeded):
            break
        offset += len(got)
    return feats


def _cache_path(settings: Settings, source_id: str) -> Path:
    return settings.layers_raw_dir / f"{source_id}.geojson"


def _read_cache(path: Path, bbox: tuple[float, float, float, float]) -> dict:
    with open(path, encoding="utf-8") as f:
        fc = json.load(f)
    meta = fc.get("quietloops", {})
    cached = meta.get("bbox")
    if cached and not box(*cached).buffer(1e-6).contains(box(*bbox)):
        log.warning(
            "%s covers a smaller area than the current layers radius; "
            "run `quietloops layers --refresh` to re-download",
            path.name,
        )
    return fc


def _write_cache(path: Path, feats: list[dict], bbox, url: str) -> dict:
    fc = {
        "type": "FeatureCollection",
        "quietloops": {
            "bbox": list(bbox),
            "url": url,
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        },
        "features": feats,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(fc, f)
    tmp.replace(path)
    return fc


def load_arcgis_source(
    src: dict, settings: Settings, bbox, fetcher: Fetcher | None, refresh: bool
) -> dict:
    path = _cache_path(settings, src["id"])
    if path.exists() and not refresh:
        return _read_cache(path, bbox)
    if fetcher is None:
        if path.exists():
            return _read_cache(path, bbox)
        raise RuntimeError("no cached file and no fetcher")
    try:
        feats = fetch_arcgis(
            src["url"], bbox, fetcher, int(src.get("page_size", 2000)), src.get("where", "1=1")
        )
    except Exception as e:  # noqa: BLE001 - a failed refresh must not throw away good data
        if not path.exists():
            raise
        log.warning("%s: refresh failed (%s); using the cached copy", src["id"], e)
        return _read_cache(path, bbox)
    log.info("%s: downloaded %d features", src["id"], len(feats))
    return _write_cache(path, feats, bbox, src["url"])


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_kml(data: bytes | str) -> dict:
    """KML -> {"name", "description", "lines": [[(lon, lat), ...], ...]} (LineStrings only).

    Namespace-agnostic: NJDOT files use the old earth.google.com/kml/2.2 namespace.
    """
    root = ET.fromstring(data.encode("utf-8") if isinstance(data, str) else data)
    name = desc = None
    for el in root.iter():
        if _local(el.tag) == "Document":
            for child in el:
                if _local(child.tag) == "name" and child.text:
                    name = child.text.strip()
                elif _local(child.tag) == "description" and child.text:
                    desc = child.text.strip()
            break
    lines: list[list[tuple[float, float]]] = []
    for el in root.iter():
        if _local(el.tag) != "LineString":
            continue
        for child in el:
            if _local(child.tag) != "coordinates" or not child.text:
                continue
            pts = []
            for tok in child.text.split():
                parts = tok.split(",")
                if len(parts) >= 2:
                    pts.append((float(parts[0]), float(parts[1])))
            # drop consecutive duplicates (the NJDOT files repeat snapped vertices)
            pts = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
            if len(pts) >= 2:
                lines.append(pts)
    return {"name": name, "description": desc, "lines": lines}


def load_njdot_source(
    src: dict, settings: Settings, bbox, fetcher: Fetcher | None, refresh: bool
) -> dict:
    """One feature per tour KML; each KML is cached under data/raw/layers/<id>/.

    A tour is "Name" (page and KML share the name) or {page, kml} when NJDOT named the KML
    differently from the guide page (e.g. BrickSandyHook.html -> bricksandyhook.kml).
    """
    folder = settings.layers_raw_dir / src["id"]
    feats = []
    for entry in src.get("tours", []):
        if isinstance(entry, dict):
            tour, kml = str(entry["page"]), str(entry.get("kml") or entry["page"])
        else:
            tour = kml = str(entry)
        names = {"tour": kml, "kml": kml, "page": tour}
        path = folder / f"{kml}.kml"
        if (not path.exists() or refresh) and fetcher is not None:
            try:
                data = fetcher.get_bytes(src["url"].format(**names))
                ET.fromstring(data)  # refuse to cache an HTML error page
            except Exception as e:  # noqa: BLE001 - one bad tour must not stop the rest
                # on a refresh the cached copy (if any) is kept and parsed below
                cached = "using the cached copy" if path.exists() else "skipped"
                log.warning("%s: could not fetch %s (%s); %s", src["id"], tour, e, cached)
            else:
                folder.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        if not path.exists():
            if fetcher is None:
                log.warning("%s: %s not cached and no fetcher; skipped", src["id"], tour)
            continue
        parsed = parse_kml(path.read_bytes())
        if not parsed["lines"]:
            log.warning("%s: %s has no LineString; skipped", src["id"], tour)
            continue
        feats.append(
            {
                "type": "Feature",
                "geometry": {"type": "MultiLineString", "coordinates": parsed["lines"]},
                "properties": {
                    "source_id": tour,
                    "name": parsed["name"] or tour,
                    "description": parsed["description"],
                    "url": src["page_url"].format(**names) if src.get("page_url") else None,
                    "fetched_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime)
                    ),
                },
            }
        )
    return {"type": "FeatureCollection", "features": feats}


def bike_route_values(route: Any, wanted: Iterable[str], aliases: dict | None = None) -> list:
    """The wanted route values in an OSM route tag, which may list several uses.

    Shared trails are often one relation tagged route=hiking;mtb or hiking;horse;bicycle
    (sometimes with commas); aliases map spellings like "biking" to a wanted value.
    """
    if not isinstance(route, str):
        return []
    aliases = {str(k).lower(): str(v) for k, v in (aliases or {}).items()}
    wanted = list(wanted)
    out: list[str] = []
    for part in route.replace(",", ";").split(";"):
        v = part.strip().lower()
        v = aliases.get(v, v)
        if v in wanted and v not in out:
            out.append(v)
    return out


def load_osm_relations(src: dict, settings: Settings, bbox) -> dict:
    """type=route relations whose route tag includes one of src.routes, any network tag.

    Every route relation is read (multi-use values like "hiking;mtb" do not pass pyrosm's
    exact-value filter) and the route values are matched here. The whole extract is
    scanned (a few seconds) and then filtered to the area, because pyrosm's bbox mode
    returns relations crossing the edge with incomplete geometry.
    """
    from pyrosm import OSM

    if not settings.pbf_path.exists():
        raise RuntimeError(f"{settings.pbf_path.name} not downloaded yet (run make build)")
    wanted = [str(r).lower() for r in src.get("routes", ["bicycle", "mtb"])]
    aliases = src.get("route_aliases") or {}
    # e.g. {state: [proposed]}: a planned greenway is not a route anyone can ride yet
    exclude = {k: {str(v).lower() for v in vals} for k, vals in (src.get("exclude") or {}).items()}
    osm = OSM(str(settings.pbf_path))
    gdf = osm.get_data_by_custom_criteria(
        custom_filter={"route": True},
        filter_type="keep",
        keep_nodes=False,
        keep_ways=False,
        keep_relations=True,
    )
    feats = []
    if gdf is None or gdf.empty:
        return {"type": "FeatureCollection", "features": feats}
    area = box(*bbox)
    no_geom = matched = excluded = 0
    for rec in gdf.to_dict("records"):
        uses = bike_route_values(rec.get("route"), wanted, aliases)
        if not uses:
            continue
        matched += 1
        geom = rec.get("geometry")
        if geom is None or geom.is_empty:
            no_geom += 1
            continue
        if not geom.intersects(area):
            continue
        tags = rec.get("tags")
        if isinstance(tags, str):
            try:
                tags = json.loads(tags)
            except json.JSONDecodeError:
                tags = {}
        tags = tags if isinstance(tags, dict) else {}

        def tag(k: str, rec=rec, tags=tags):
            v = rec.get(k)
            if v is None or (isinstance(v, float) and np.isnan(v)):
                v = tags.get(k)
            return v if isinstance(v, str) and v.strip() else None

        if any((tag(k) or "").strip().lower() in vals for k, vals in exclude.items()):
            excluded += 1
            continue
        name = tag("name")
        if not name:
            ends = " to ".join(x for x in (tag("from"), tag("to")) if x)
            name = ends or f"Unnamed {'/'.join(uses)} route ({tag('network') or 'no network'})"
        feats.append(
            {
                "type": "Feature",
                "geometry": mapping(geom),
                "properties": {
                    "source_id": f"r{int(rec['id'])}",
                    "name": name,
                    "ref": tag("ref"),
                    "network": tag("network"),
                    "route": "/".join(uses),
                    "route_tag": tag("route"),
                    "url": f"https://www.openstreetmap.org/relation/{int(rec['id'])}",
                },
            }
        )
    if no_geom:
        log.info("%s: %d relations without buildable geometry skipped", src["id"], no_geom)
    if excluded:
        log.info("%s: %d relations in the area excluded by tag", src["id"], excluded)
    log.info("%s: %d of %d bike/mtb relations reach the area", src["id"], len(feats), matched)
    return {"type": "FeatureCollection", "features": feats}


# ---------- normalizing ----------
@dataclass
class LayerFeature:
    props: dict
    geom: LineString | MultiLineString  # WGS84
    geom_m: LineString | MultiLineString  # EPSG:32618
    priority: int


def _clean(v: Any, null_values: set[str]) -> Any:
    if v is None:
        return None
    if isinstance(v, float) and np.isnan(v):
        return None
    if isinstance(v, str):
        v = v.strip()
        return None if v in null_values else v
    return v


def _map_flag(spec: dict | None, props: dict, null_values: set[str]) -> str | None:
    """Map a raw flag value through spec {"field", "map"}; None when the source has no field.

    A missing value (null / null_values) is "unverified"; an unmapped value also counts as
    unverified rather than guessing yes/no. spec["no_only_if"] = {"field", "values"} keeps a
    mapped "no" only on rows where that field has one of the values (e.g. NJSP's "No" means
    "not designated", which is a ban only on state land, where the park rules apply);
    elsewhere it becomes unverified.
    """
    if not spec:
        return None
    raw = _clean(props.get(spec["field"]), null_values)
    if raw is None:
        return "unverified"
    table = {str(k): v for k, v in (spec.get("map") or {}).items()}
    use = table.get(str(raw), "unverified")
    cond = spec.get("no_only_if")
    if use == "no" and cond:
        got = _clean(props.get(cond["field"]), null_values)
        if got is None or str(got).lower() not in {str(x).lower() for x in cond["values"]}:
            use = "unverified"
    return use


def map_bike_use(fields: dict, props: dict, null_values: set[str], default: str) -> dict:
    """{"bike_use", "mtb"} from a source's field mapping (see config/layers.yaml).

    The general bike flag decides; a mountain-bike "yes" overrides it (MTB-only park trails
    are rideable), and the MTB flag is used on its own only when there is no general flag.
    So BIKING=N with MOUNTAIN_BIKING=U stays "no", and BIKING=U with MOUNTAIN_BIKING=N stays
    "unverified" (no mountain bikes says nothing about bikes in general).
    """
    bike = _map_flag(fields.get("bike"), props, null_values)
    mtb = _map_flag(fields.get("mtb"), props, null_values)
    if mtb == "yes":
        use = "yes"
    elif bike is not None:
        use = bike
    else:
        use = mtb or default
    rule = fields.get("restricted")
    if rule:
        raw = _clean(props.get(rule["field"]), null_values)
        if raw is not None and str(raw).lower() in {str(x).lower() for x in rule["values"]}:
            use = "restricted"
    return {"bike_use": use, "mtb": mtb}


def apply_overrides(props: dict, overrides: Iterable[dict]) -> None:
    for rule in overrides:
        match = rule.get("match") or {}
        if not match:
            continue
        ok = all(
            str(props.get(k) or "").strip().lower() == str(v).strip().lower()
            for k, v in match.items()
        )
        if ok:
            if rule.get("bike_use") in BIKE_USES:
                props["bike_use"] = rule["bike_use"]
            if rule.get("note"):
                props["note"] = rule["note"]


def _lines_only(geom) -> LineString | MultiLineString | None:
    if geom is None or geom.is_empty:
        return None
    if isinstance(geom, LineString | MultiLineString):
        return geom
    parts = [g for g in getattr(geom, "geoms", []) if isinstance(g, LineString | MultiLineString)]
    lines: list[LineString] = []
    for p in parts:
        lines.extend(p.geoms if isinstance(p, MultiLineString) else [p])
    lines = [ln for ln in lines if not ln.is_empty and ln.length > 0]
    if not lines:
        return None
    return lines[0] if len(lines) == 1 else MultiLineString(lines)


def _to_metric(geom, to_m: Transformer):
    def fn(c: np.ndarray) -> np.ndarray:
        x, y = to_m.transform(c[:, 0], c[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geom, fn)


def _first(props: dict, keys: Iterable[str], null_values: set[str]) -> Any:
    for k in keys:
        v = _clean(props.get(k), null_values)
        if v is not None:
            return v
    return None


def normalize(
    src: dict,
    fc: dict,
    bbox: tuple[float, float, float, float],
    to_m: Transformer,
    null_values: set[str],
    overrides: list[dict],
) -> list[LayerFeature]:
    """Raw source GeoJSON -> LayerFeatures in the shared schema, clipped to the area."""
    fields = src.get("fields") or {}
    names = fields.get("name") or ["name"]
    names = [names] if isinstance(names, str) else names
    area = box(*bbox)
    fetched_at = (fc.get("quietloops") or {}).get("fetched_at")
    default_use = src.get("default_bike_use", "unverified")
    out: list[LayerFeature] = []
    seen: dict[str, int] = {}
    for i, f in enumerate(fc.get("features", [])):
        try:
            geom = _lines_only(shape(f["geometry"])) if f.get("geometry") else None
        except (ValueError, TypeError, KeyError, shapely.errors.GEOSException):
            geom = None
        if geom is None:
            continue
        p = f.get("properties") or {}
        full_m = None
        if not area.contains(geom):
            if not area.intersects(geom):
                continue
            full_m = _to_metric(geom, to_m).length
            geom = _lines_only(geom.intersection(area))
            if geom is None:
                continue
        geom_m = _to_metric(geom, to_m)
        sid = _clean(p.get(fields.get("source_id", "source_id")), null_values)
        sid = str(sid) if sid is not None else str(i)
        fid = f"{src['id']}:{sid}"
        if fid in seen:  # ids are not always unique (multi-part rows); keep them apart
            seen[fid] += 1
            fid = f"{fid}#{seen[fid]}"
        else:
            seen[fid] = 0
        park = _clean(p.get(fields["park"]), null_values) if fields.get("park") else None
        name = _first(p, names, null_values)
        if not name:
            name = f"Unnamed trail ({park})" if park else "Unnamed trail"
        props = {
            "id": fid,
            "source": src["id"],
            "source_id": sid,
            "kind": src["kind"],
            "name": str(name),
            **map_bike_use(fields, p, null_values, default_use),
            "surface": _clean(p.get(fields.get("surface", "surface")), null_values),
            "park": park,
            "length_m": round(float(geom_m.length), 1),
            "attribution": src.get("attribution"),
            "url": _clean(p.get(fields.get("url", "url")), null_values),
            "note": src.get("note"),
            "fetched_at": p.get("fetched_at") or fetched_at,
        }
        if full_m is not None:
            props["full_length_m"] = round(float(full_m), 1)
        for extra in ("ref", "network", "route", "route_tag", "description"):
            if p.get(extra) and src["fetch"] != "arcgis":
                props[extra] = p[extra]
        apply_overrides(props, overrides)
        # e.g. NJSP "no": the state park rule that makes a non-bike trail foot-only (after the
        # overrides, so a trail an override re-classes does not keep the wrong note)
        by_use = (src.get("notes_by_bike_use") or {}).get(props["bike_use"])
        if by_use and not props["note"]:
            props["note"] = by_use
        out.append(LayerFeature(props, geom, geom_m, int(src.get("priority", 100))))
    return out


# ---------- dedupe ----------
def dedupe(
    features: list[LayerFeature], buffer_m: float = 15.0, min_inside: float = 0.8
) -> tuple[list[LayerFeature], dict[str, dict[str, int]]]:
    """Drop lower-priority features lying >= min_inside of their length inside a buffer_m
    buffer (metric CRS) of strictly higher-priority features of the same kind.

    Sources at the same priority never dedupe each other. When a dropped feature states a
    different bike_use (yes / no / restricted) than the kept feature it overlaps most, that
    is recorded on the kept one as bike_use_conflicts [{"source", "bike_use", "name"}], so
    the card can show that another source disagrees. Returns (kept, per-source stats).
    """
    stats: dict[str, dict[str, int]] = {}
    kept: list[LayerFeature] = []
    for kind in sorted({f.props["kind"] for f in features}):
        group = [f for f in features if f.props["kind"] == kind]
        accepted: list[LayerFeature] = []
        for prio in sorted({f.priority for f in group}):
            level = [f for f in group if f.priority == prio]
            buffers = [a.geom_m.buffer(buffer_m) for a in accepted]
            tree = STRtree(buffers) if buffers else None
            for f in level:
                st = stats.setdefault(f.props["source"], {"kept": 0, "dropped": 0})
                inside, idx = 0.0, []
                if tree is not None and f.geom_m.length > 0:
                    idx = tree.query(f.geom_m)
                    if len(idx):
                        cover = shapely.union_all([buffers[j] for j in idx])
                        inside = f.geom_m.intersection(cover).length / f.geom_m.length
                if len(idx) and inside >= min_inside:
                    st["dropped"] += 1
                    _note_conflict(f, [accepted[j] for j in idx], [buffers[j] for j in idx])
                else:
                    st["kept"] += 1
                    accepted.append(f)
        kept.extend(accepted)
    return kept, stats


def _note_conflict(dropped: LayerFeature, cands: list[LayerFeature], bufs: list) -> None:
    use = dropped.props.get("bike_use")
    if use not in _STATED:
        return
    overlap = [dropped.geom_m.intersection(b).length for b in bufs]
    keep = cands[int(np.argmax(overlap))]
    if keep.props.get("bike_use") == use:
        return
    conflicts = keep.props.setdefault("bike_use_conflicts", [])
    entry = {"source": dropped.props["source"], "bike_use": use, "name": dropped.props.get("name")}
    if not any(c["source"] == entry["source"] and c["bike_use"] == use for c in conflicts):
        conflicts.append(entry)


# ---------- build ----------
def load_layers_config(root: Path | None = None) -> dict:
    cfg = load_yaml_config("layers.yaml", root)
    cfg.setdefault("sources", [])
    cfg.setdefault("overlays", [])
    return cfg


def _round_coords(geom) -> dict:
    g = mapping(shapely.transform(geom, lambda c: np.round(c, 6)))
    return {"type": g["type"], "coordinates": json.loads(json.dumps(g["coordinates"]))}


def build_layers(
    settings: Settings,
    refresh: bool = False,
    fetcher: Fetcher | None = None,
    offline: bool = False,
) -> dict:
    """Fetch (cache-first), normalize, dedupe and write data/derived/layers.geojson.

    Returns {"path", "sources": {id: {...counts...}}}. Never raises for a source failure.
    """
    cfg = load_layers_config(settings.root)
    overrides = []
    if cfg.get("overrides_file"):
        overrides = load_yaml_config(cfg["overrides_file"], settings.root).get("overrides", [])
    null_values = {str(x) for x in cfg.get("null_values", [])}
    bbox = area_bbox(settings)
    to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True)
    if fetcher is None and not offline:
        fetcher = HttpFetcher(cfg.get("user_agent", "QuietLoops"), cfg.get("timeout_s", 90))
    summary: dict[str, dict] = {}
    allf: list[LayerFeature] = []
    for src in cfg["sources"]:
        sid = src["id"]
        meta = {
            "label": src.get("label", sid),
            "kind": src.get("kind"),
            "attribution": src.get("attribution"),
            "disclaimer": src.get("disclaimer"),
            "licence": src.get("licence"),
            "enabled": bool(src.get("enabled", True)),
            "priority": src.get("priority"),
            "raw": 0,
            "status": "ok",
        }
        summary[sid] = meta
        if not meta["enabled"]:
            meta["status"] = "disabled"
            continue
        t0 = time.time()
        try:
            kind = src["fetch"]
            if kind == "arcgis":
                fc = load_arcgis_source(src, settings, bbox, fetcher, refresh)
            elif kind == "njdot_kml":
                fc = load_njdot_source(src, settings, bbox, fetcher, refresh)
            elif kind == "osm_relations":
                fc = load_osm_relations(src, settings, bbox)
            else:
                raise ValueError(f"unknown fetch type {kind!r}")
            feats = normalize(src, fc, bbox, to_m, null_values, overrides)
        except Exception as e:  # noqa: BLE001 - an optional layer must never fail the build
            log.warning("layer source %s skipped: %s", sid, e)
            meta["status"] = f"skipped: {e}"[:300]
            continue
        meta["raw"] = len(feats)
        log.info("%s: %d features in the area (%.1fs)", sid, len(feats), time.time() - t0)
        allf.extend(feats)
    dd = cfg.get("dedupe") or {}
    kept, stats = dedupe(
        allf, float(dd.get("buffer_m", 15)), float(dd.get("min_inside_fraction", 0.8))
    )
    for sid, st in stats.items():
        summary[sid].update(st)
        log.info("dedupe %s: kept %d, dropped %d", sid, st["kept"], st["dropped"])
    for meta in summary.values():
        meta.setdefault("kept", 0)
        meta.setdefault("dropped", 0)
    kept.sort(key=lambda f: (f.priority, f.props["source"], f.props["id"]))
    out = {
        "type": "FeatureCollection",
        "quietloops": {
            "bbox": [round(v, 6) for v in bbox],
            "radius_miles": settings.layers_radius_miles,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "sources": summary,
        },
        "features": [
            {"type": "Feature", "geometry": _round_coords(f.geom), "properties": f.props}
            for f in kept
        ],
    }
    path = settings.layers_geojson_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f)
    tmp.replace(path)
    return {"path": path, "sources": summary}


# ---------- serving ----------
class LayerIndex:
    """In-memory bbox index over layers.geojson for the /browse endpoint."""

    def __init__(self, fc: dict):
        self.meta = fc.get("quietloops") or {}
        self.features = fc.get("features", [])
        self.geoms = [shape(f["geometry"]) for f in self.features]
        b = shapely.bounds(np.array(self.geoms, dtype=object)) if self.geoms else np.zeros((0, 4))
        self.minx, self.miny, self.maxx, self.maxy = (b[:, i] for i in range(4))
        self.kind = np.array([f["properties"]["kind"] for f in self.features], dtype=object)
        self.source = np.array([f["properties"]["source"] for f in self.features], dtype=object)
        self.length = np.array(
            [f["properties"].get("length_m", 0.0) for f in self.features], dtype=float
        )

    @classmethod
    def from_path(cls, path: Path) -> LayerIndex:
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for s in self.source:
            out[s] = out.get(s, 0) + 1
        return out

    def query(
        self,
        bbox: tuple[float, float, float, float],
        kinds: set[str] | None = None,
        sources: set[str] | None = None,
        limit: int = 2000,
        zoom: float | None = None,
    ) -> dict:
        """Features whose geometry intersects bbox, longest first when over the limit."""
        x0, y0, x1, y1 = bbox
        hit = (self.maxx >= x0) & (self.minx <= x1) & (self.maxy >= y0) & (self.miny <= y1)
        if kinds:
            hit &= np.isin(self.kind, list(kinds))
        if sources:
            hit &= np.isin(self.source, list(sources))
        idx = np.nonzero(hit)[0]
        q = box(*bbox)
        idx = [int(i) for i in idx if self.geoms[i].intersects(q)]
        total = len(idx)
        if total > limit:
            idx = sorted(idx, key=lambda i: -self.length[i])[:limit]
        # half a screen pixel at this zoom (256 px tiles), in degrees
        tol = 360.0 / (512.0 * 2.0**zoom) if zoom is not None else 0.0
        feats = []
        for i in idx:
            g = self.geoms[i]
            if tol > 0:
                g = g.simplify(tol, preserve_topology=False)
                if g.is_empty:
                    continue
            feats.append(
                {
                    "type": "Feature",
                    "id": i,
                    "geometry": _round_coords(g),
                    "properties": self.features[i]["properties"],
                }
            )
        return {
            "type": "FeatureCollection",
            "features": feats,
            "total": total,
            "truncated": total > len(idx),
        }
