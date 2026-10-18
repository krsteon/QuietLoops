"""Car-free classification of graph edges, the car-free network index, and tap-in suggestions.

Every routable edge gets a class (config/carfree.yaml has every list and threshold):

  -2 closed to bikes   agency trail data says no / restricted (Norvin Green hiking trails,
                       Pequannock Watershed permit land) or OSM access=permit/no/private
                       without a bike-legal bicycle tag; weighted like a ban (x1000)
  -1 not everyday      singletrack, MTB-graded, hiking-graded (sac_scale), informal, rough or
                       unknown surface in the woods; routable but x10, never a via-point
   0 road or connector
   1 bike-only         highway=cycleway, or a path with bicycle=designated and no foot access
   2 shared path       bikes + walking (bicycle yes/designated on a path / footway, a
                       rail-trail / greenway name, or a signed bike route relation)
   3 other car-free    firm tracks, park roads closed to cars, firm paths without bike tags,
                       sidepaths beside a road

Agency trail lines (layers.geojson, NJDEP / NJ State Park Service / MCPC / USGS) are never
routed on; they only tell us about OSM edges they cover (conflation by a 12 m buffer in
EPSG:32618). The classification is cached in data/derived/carfree.json, keyed by the graph
build time, layers.geojson and the two config files.

trail_options() finds the places where any route (generated, manual, imported) passes near a
car-free path and offers concrete variants that ride it (section "suggestions" below).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from .config import MILE_M, load_yaml_config

if TYPE_CHECKING:  # pragma: no cover
    import networkx as nx

    from .graph import Prefs, RoutingGraph
    from .routing import Route

log = logging.getLogger(__name__)

CACHE_VERSION = 1


def _yes_no(v):
    """YAML 1.1 reads bare yes / no as booleans; inside lists and as keys they are OSM tag
    values ("yes", "no"), so turn them back into strings."""
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, list):
        return [_yes_no(x) for x in v]
    if isinstance(v, dict):
        return {(_yes_no(k) if isinstance(k, bool) else k): _fix(x) for k, x in v.items()}
    return v


def _fix(v):
    if isinstance(v, list | dict):
        return _yes_no(v)
    return v  # a plain boolean setting (e.g. route_network_required: true) stays a boolean


def load_carfree_config(root: Path | None = None) -> dict:
    cfg = load_yaml_config("carfree.yaml", root)
    if not cfg:
        cfg = load_yaml_config("carfree.yaml")
    return _fix(cfg)


# ---------------------------------------------------------------- classification
@dataclass
class EdgeCF:
    cls: int = 0
    unverified: bool = False
    sidepath: bool = False
    surface: str | None = None  # paved | packed | rough | None
    surface_src: str | None = None  # osm | agency
    reason: str = "road"
    agency: dict | None = None  # {bike_use, source, label, name, park, mtb, surface}
    route_networks: list[str] = field(default_factory=list)
    trail_name: str | None = None

    def to_row(self) -> list:
        return [
            self.cls,
            self.unverified,
            self.sidepath,
            self.surface,
            self.surface_src,
            self.reason,
            self.agency,
            self.route_networks,
            self.trail_name,
        ]

    @classmethod
    def from_row(cls, row: list) -> EdgeCF:
        return cls(*row)


def cf_key(d: dict) -> str:
    """Key of an edge in the classification: its eid plus the OSM way id(s), so a path and a
    road that join the same two intersections (334 such pairs) are classified separately."""
    osm = d.get("osmid")
    if isinstance(osm, list):
        osm = ",".join(sorted(str(x) for x in osm))
    return f"{d['eid']}|{osm}" if osm is not None else str(d["eid"])


def _first(v):
    if isinstance(v, list | tuple):
        return v[0] if v else None
    if isinstance(v, float) and v != v:
        return None
    return v


def _val(tags: dict, key: str) -> str | None:
    """Lower-cased, stripped first value of an OSM tag (None when absent)."""
    v = _first(tags.get(key))
    if v is None:
        return None
    s = str(v).strip().lower()
    return s if s and s not in ("none", "nan") else None


def _name(tags: dict) -> str | None:
    v = _first(tags.get("name"))
    return str(v) if v else None


def _norm_surface(s) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s).strip().lower())
    return s or None


def surface_class(value: str | None, table: dict) -> str | None:
    if value is None:
        return None
    for cls in ("paved", "packed", "rough"):
        if value in {str(x).lower() for x in table.get(cls, [])}:
            return cls
    return None


def _mtb_scale(v: str | None) -> float | None:
    if v is None:
        return None
    m = re.match(r"\s*(\d+(?:\.\d+)?)", v)
    return float(m.group(1)) if m else None


def classify_tags(
    tags: dict,
    cfg: dict,
    agency: dict | None = None,
    route_networks: list[str] | tuple = (),
    override: dict | None = None,
) -> EdgeCF:
    """The car-free class of one edge from its OSM tags (+ conflated agency data / route
    relations / a config override). Graph rules (sidepath, connector) come later."""
    hw = _val(tags, "highway") or ""
    bicycle = _val(tags, "bicycle")
    foot = _val(tags, "foot")
    access = _val(tags, "access")
    legal = {str(x).lower() for x in cfg.get("bike_legal", [])}
    offroad = hw in set(cfg.get("offroad_highways", []))
    park_road = hw in set(cfg.get("park_road_highways", []))
    nets = sorted({str(n) for n in route_networks})
    name = _name(tags)
    trail_name = name or (agency or {}).get("name")
    # effective surface: OSM surface, a firm tracktype, then the agency's surface
    osm_surf = surface_class(_val(tags, "surface"), cfg.get("surfaces", {}))
    tt = _val(tags, "tracktype")
    tt_surf = (cfg.get("tracktype_surface") or {}).get(tt) if tt else None
    ag_surf = surface_class(
        _norm_surface((agency or {}).get("surface")), cfg.get("agency_surface", {})
    )
    if osm_surf:
        surf, src = osm_surf, "osm"
    elif tt_surf:
        surf, src = tt_surf, "osm"
    elif ag_surf and offroad:
        surf, src = ag_surf, "agency"
    else:
        surf, src = None, None
    out = EdgeCF(
        surface=surf,
        surface_src=src,
        agency=agency,
        route_networks=nets,
        trail_name=trail_name,
    )
    # 2. closed to bikes (bans always win: nothing below reopens these)
    cc = cfg.get("closed", {})
    if offroad and agency and agency.get("bike_use") in set(cc.get("agency_bike_use", [])):
        y = cc.get("agency_yields_to_osm") or {}
        yields = (
            hw in set(y.get("highway", []))
            and bicycle in set(y.get("bicycle", []))
            and (bool(nets) or not y.get("route_network_required", True))
        )
        if not yields:
            out.cls, out.reason = -2, f"agency_{agency['bike_use']}"
            return out
    if access in set(cc.get("access", [])) and bicycle not in legal:
        out.cls, out.reason = -2, f"access_{access}"
        return out
    # 3. overrides from config
    if override is not None:
        out.cls = int(override["cls"])
        out.reason = str(override.get("reason") or "override")
        out.unverified = _unverified(out, hw, bicycle, legal, agency)
        return out
    if not offroad:
        mv, veh = _val(tags, "motor_vehicle"), _val(tags, "vehicle")
        if park_road and (mv in ("no", "private") or veh == "no") and bicycle in legal:
            out.cls, out.reason = 3, "park_road_no_cars"
            out.unverified = _unverified(out, hw, bicycle, legal, agency)
        return out
    # 4. sidewalks and crossings are legal connectors, not car-free paths
    if _val(tags, "footway") in {str(x) for x in (cfg.get("not_carfree") or {}).get("footway", [])}:
        out.cls, out.reason = 0, f"footway_{_val(tags, 'footway')}"
        return out
    # 5. not everyday (singletrack / MTB / hiking / rough)
    corridor = bool(
        trail_name and re.search(cfg.get("corridor_name_regex", "$^"), trail_name, re.I)
    )
    # OSM packed but the agency says rough (MCPC "Dirt" on a gravel-tagged park track): the
    # rougher value wins unless a cycleway, a corridor name or a bike route vouches for it
    if (
        cfg.get("agency_rougher_wins")
        and surf == "packed"
        and ag_surf == "rough"
        and not (hw == "cycleway" or corridor or nets)
    ):
        surf, src = "rough", "agency"
        out.surface, out.surface_src = surf, src
    why = _excluded(tags, cfg, agency, surf, hw, corridor, nets)
    if why:
        out.cls, out.reason = -1, why
        return out
    # 6. classes
    if hw == "cycleway":
        out.cls, out.reason = 1, "cycleway"
    elif hw == "path" and bicycle == "designated" and foot in (None, "no"):
        out.cls, out.reason = 1, "path_bicycle_designated"
    elif hw in ("path", "footway", "pedestrian", "bridleway") and (
        bicycle in legal or (agency or {}).get("bike_use") == "yes"
    ):
        out.cls, out.reason = 2, "shared_path"
    elif corridor:
        out.cls, out.reason = 2, "corridor_name"
    elif nets:
        out.cls, out.reason = 2, "route_network"
    elif hw == "track" and bicycle != "no":
        out.cls, out.reason = 3, "firm_track"
    elif surf in ("paved", "packed"):
        out.cls, out.reason = 3, "firm_path"
    else:
        out.cls, out.reason = 3, "offroad_other"
    # 7. unverified bike access
    out.unverified = _unverified(out, hw, bicycle, legal, agency)
    return out


def _unverified(out: EdgeCF, hw: str, bicycle, legal: set, agency: dict | None) -> bool:
    if out.cls < 1:
        return False
    return not (hw == "cycleway" or bicycle in legal or (agency or {}).get("bike_use") == "yes")


def _excluded(tags, cfg, agency, surf, hw, corridor, nets) -> str | None:
    ex = cfg.get("exclude", {})
    mtb = _mtb_scale(_val(tags, "mtb_scale") or _val(tags, "mtb:scale"))
    if mtb is not None and mtb >= float(ex.get("mtb_scale_min", 1)):
        return "mtb_scale"
    if ex.get("mtb_scale_imba_any") and (
        _val(tags, "mtb_scale_imba") or _val(tags, "mtb:scale:imba")
    ):
        return "mtb_scale_imba"
    if ex.get("sac_scale_any") and _val(tags, "sac_scale"):
        return "sac_scale"
    for key in ("informal", "trail_visibility", "smoothness", "tracktype"):
        v = _val(tags, key)
        if v and v in {str(x).lower() for x in ex.get(key, [])}:
            return key
    op = _val(tags, "operator")
    if op and ex.get("operator_regex") and re.search(ex["operator_regex"], op, re.I):
        return "operator"
    if (
        ex.get("agency_mtb_only")
        and agency
        and agency.get("mtb") == "yes"
        and agency.get("bike_use") != "yes"
    ):
        return "agency_mtb_only"
    if ex.get("rough_surface") and surf == "rough":
        return "rough_surface"
    if surf is None:
        unless = set(ex.get("unknown_surface_unless", []))
        rescued = (
            ("cycleway" in unless and hw == "cycleway")
            or ("corridor_name" in unless and corridor)
            or ("route_network" in unless and bool(nets))
        )
        if not rescued:
            return "unknown_surface"
    return None


# ---------------------------------------------------------------- graph-level rules
def _agency_features(layers_fc: dict, cfg: dict, to_m) -> tuple[list, list]:
    """(trail features, bike route features) as [(metric buffer, props), ...]."""
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform

    conf = cfg.get("conflation", {})
    buf = float(conf.get("buffer_m", 12))
    sources = set(conf.get("sources", []))
    route_sources = set(conf.get("route_sources", []))
    networks = set(conf.get("route_networks", []))
    labels = {
        sid: (m or {}).get("label", sid)
        for sid, m in ((layers_fc.get("quietloops") or {}).get("sources") or {}).items()
    }
    trails, routes = [], []
    for f in layers_fc.get("features", []):
        p = f.get("properties") or {}
        if not f.get("geometry"):
            continue
        src = p.get("source")
        is_trail = p.get("kind") == "trail" and src in sources
        is_route = (
            src in route_sources
            and "bicycle" in str(p.get("route_tag") or p.get("route") or "")
            and p.get("network") in networks
        )
        if not (is_trail or is_route):
            continue
        try:
            g = shp_transform(to_m.transform, shape(f["geometry"]))
        except Exception:  # noqa: BLE001 - one bad geometry never fails the build
            continue
        if g.is_empty:
            continue
        if is_trail:
            trails.append(
                (
                    g.buffer(buf),
                    {
                        "bike_use": p.get("bike_use"),
                        "source": src,
                        "label": labels.get(src, src),
                        "name": p.get("name"),
                        "park": p.get("park"),
                        "mtb": p.get("mtb"),
                        "surface": p.get("surface"),
                    },
                )
            )
        else:
            routes.append((g.buffer(buf), {"network": p.get("network"), "name": p.get("name")}))
    return trails, routes


def _covering(geom, tree, items: list, min_inside: float, key: str) -> list[tuple[float, dict]]:
    """[(share, props)] of buffered features that cover >= min_inside of geom, grouped by
    props[key]: agency data often splits one trail into short pieces, so the pieces with the
    same value (bike_use, network) count together. When no group reaches min_inside but all of
    them together do, the group with the largest share stands for the edge."""
    from shapely.ops import unary_union

    if tree is None or geom.length <= 0:
        return []
    groups: dict = {}
    for i in tree.query(geom):
        poly, props = items[int(i)]
        if geom.intersection(poly).length <= 0:
            continue
        groups.setdefault(props.get(key), []).append((poly, props))
    if not groups:
        return []
    out = []
    best = None
    for members in groups.values():
        polys = [p for p, _ in members]
        zone = polys[0] if len(polys) == 1 else unary_union(polys)
        share = geom.intersection(zone).length / geom.length
        # the member covering the most of the edge carries the name / surface
        top = max(members, key=lambda m: geom.intersection(m[0]).length)[1]
        if share >= min_inside:
            out.append((share, top))
        if best is None or share > best[0]:
            best = (share, top)
    if not out and len(groups) > 1:
        allz = unary_union([p for ms in groups.values() for p, _ in ms])
        if geom.intersection(allz).length / geom.length >= min_inside:
            out.append(best)
    return out


def _override_for(cfg: dict, eid: str, d: dict) -> dict | None:
    found = None
    names = {
        str(x).lower()
        for x in (d.get("name") if isinstance(d.get("name"), list) else [d.get("name")])
        if x
    }
    osmids = d.get("osmid") if isinstance(d.get("osmid"), list) else [d.get("osmid")]
    osmids = {str(x) for x in osmids if x is not None}
    for rule in cfg.get("overrides") or []:
        m = rule.get("match") or {}
        ok = True
        if "eid" in m and str(m["eid"]) != eid:
            ok = False
        if "name" in m and str(m["name"]).lower() not in names:
            ok = False
        if "osmid" in m and str(m["osmid"]) not in osmids:
            ok = False
        if ok and m:
            found = rule  # later rules win
    return found


def classify_graph(
    G: nx.MultiDiGraph, settings, layers_fc: dict | None, cfg: dict
) -> dict[str, EdgeCF]:
    """eid -> EdgeCF for the off-road edges and every edge whose class is not 0."""
    from pyproj import Transformer
    from shapely import STRtree
    from shapely.ops import unary_union

    to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True)
    if layers_fc is None:
        log.warning("car-free classification without layers.geojson: OSM tags only")
        trails, routes = [], []
    else:
        trails, routes = _agency_features(layers_fc, cfg, to_m)
    t_tree = STRtree([p for p, _ in trails]) if trails else None
    r_tree = STRtree([p for p, _ in routes]) if routes else None
    conf = cfg.get("conflation", {})
    min_inside = float(conf.get("min_inside", 0.6))
    prec = {v: i for i, v in enumerate(conf.get("precedence", []))}
    offroad = set(cfg.get("offroad_highways", []))
    park = set(cfg.get("park_road_highways", []))

    reps: dict[str, tuple[int, int, dict]] = {}
    for u, v, _k, d in G.edges(keys=True, data=True):
        if not d.get("routable"):
            continue
        reps.setdefault(cf_key(d), (u, v, d))

    out: dict[str, EdgeCF] = {}
    node_road: dict[int, bool] = {}  # node touches a class-0 routable edge
    for eid, (u, v, d) in reps.items():
        hw = str(_first(d.get("highway")) or "")
        is_off = hw in offroad
        agency = None
        nets: list[str] = []
        if is_off:
            cov = _covering(d["geom_m"], t_tree, trails, min_inside, "bike_use")
            if cov:
                best = min(cov, key=lambda c: (prec.get(c[1].get("bike_use"), 99), -c[0]))
                agency = dict(best[1])
                if any(c[1].get("mtb") == "yes" for c in cov):
                    agency["mtb"] = "yes"
                # surface and name from the feature that covers the most of the edge
                biggest = max(cov, key=lambda c: c[0])[1]
                agency["surface"] = agency.get("surface") or biggest.get("surface")
                agency["name"] = agency.get("name") or biggest.get("name")
            nets = sorted(
                {
                    c[1]["network"]
                    for c in _covering(d["geom_m"], r_tree, routes, min_inside, "network")
                    if c[1].get("network")
                }
            )
        ecf = classify_tags(d, cfg, agency, nets, _override_for(cfg, str(d["eid"]), d))
        if ecf.cls != 0 or is_off or hw in park:
            out[eid] = ecf
        if ecf.cls == 0:
            node_road[u] = node_road[v] = True

    # 8. sidepaths: car-free edges running beside a road -> class 3, flagged
    sp = cfg.get("sidepath", {})
    sp_buf, sp_frac = float(sp.get("buffer_m", 20)), float(sp.get("min_fraction", 0.6))
    min_lts = int(sp.get("road_min_lts", 1))
    roads = [
        reps[eid][2]["geom_m"]
        for eid in reps
        if (eid not in out or out[eid].cls == 0)
        and str(_first(reps[eid][2].get("highway")) or "") not in offroad
        and int(reps[eid][2].get("lts") or 1) >= min_lts
    ]
    road_tree = STRtree(roads) if roads else None
    for eid, ecf in out.items():
        if ecf.cls < 1 or road_tree is None:
            continue
        g = reps[eid][2]["geom_m"]
        if g.length <= 0:
            continue
        near = road_tree.query(g, predicate="dwithin", distance=sp_buf)
        if not len(near):
            continue
        zone = unary_union([roads[int(i)].buffer(sp_buf) for i in near])
        if g.intersection(zone).length / g.length >= sp_frac:
            ecf.sidepath = True
            ecf.cls = max(ecf.cls, 3)
    # 9. short excluded links between two roads are connectors (never a closed edge)
    cmax = float(cfg.get("connector_max_m", 60))
    for eid, ecf in out.items():
        u, v, d = reps[eid]
        if ecf.cls == -1 and d["length_m"] < cmax and node_road.get(u) and node_road.get(v):
            ecf.cls, ecf.reason = 0, "connector"
    return out


# ---------------------------------------------------------------- cache
def _sha1(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest() if path.exists() else "-"


def cache_key(G, settings, layers_path: Path | None) -> str | None:
    built = G.graph.get("built_at")
    if not built:
        return None
    if layers_path is not None and Path(layers_path).exists():
        st = Path(layers_path).stat()
        lk = f"{st.st_mtime_ns}:{st.st_size}"
    else:
        lk = "no-layers"
    cdir = settings.config_dir
    return "|".join(
        [
            f"v{CACHE_VERSION}",
            str(built),
            lk,
            _sha1(cdir / "carfree.yaml"),
            _sha1(cdir / "layer_overrides.yaml"),
            # the rules themselves: a code update never serves a stale classification
            _sha1(Path(__file__)),
        ]
    )


def cache_path(settings) -> Path:
    return settings.derived_dir / "carfree.json"


def classify_cached(
    G, settings, cfg: dict, layers_path: Path | None, write: bool = True
) -> dict[str, EdgeCF]:
    """classify_graph through data/derived/carfree.json (recomputed when the key changes)."""
    key = cache_key(G, settings, layers_path)
    path = cache_path(settings)
    if key is not None and path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("key") == key:
                return {eid: EdgeCF.from_row(r) for eid, r in data["edges"].items()}
        except (OSError, ValueError, TypeError, KeyError):
            pass
    t0 = time.time()
    fc = None
    if layers_path is not None and Path(layers_path).exists():
        fc = json.loads(Path(layers_path).read_text(encoding="utf-8"))
    res = classify_graph(G, settings, fc, cfg)
    log.info("car-free classification: %d edges in %.1fs", len(res), time.time() - t0)
    if key is not None and write:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.part")
            tmp.write_text(
                json.dumps({"key": key, "edges": {k: v.to_row() for k, v in res.items()}}),
                encoding="utf-8",
            )
            tmp.replace(path)
        except OSError as e:
            log.warning("could not write %s: %s", path, e)
    return res


def closed_reason(ecf: EdgeCF, cfg: dict) -> str:
    text = (cfg.get("closed") or {}).get("text") or {}
    if ecf.reason.startswith("access_"):
        tpl = text.get("access", "access={value}")
        return tpl.format(value=ecf.reason.split("_", 1)[1])
    ag = ecf.agency or {}
    who = ag.get("park") or ag.get("label") or ag.get("source") or "trail data"
    return f"{who}: {text.get(ag.get('bike_use'), ag.get('bike_use') or 'closed')}"


# ---------------------------------------------------------------- RoutingGraph index
@dataclass
class Component:
    id: int
    length_m: float
    verified_m: float
    name: str
    cls: int  # dominant class by length
    unverified_frac: float
    nodes: np.ndarray
    access: dict[int, tuple[int, str]]  # node -> (lowest road LTS, road name)
    edges: np.ndarray  # directed car-free edge indices
    indexed: bool = True  # offered for anchors / suggestions / nearest (see build_components)


def edge_arrays(rg: RoutingGraph, cf: dict[str, EdgeCF]) -> None:
    """Per-edge car-free arrays on the RoutingGraph (cf_cls, cf_unverified, ...)."""
    n = rg.n_edges
    rg.cf_cls = np.zeros(n, dtype=np.int8)
    rg.cf_unverified = np.zeros(n, dtype=bool)
    rg.cf_sidepath = np.zeros(n, dtype=bool)
    rg.cf_packed = np.zeros(n, dtype=bool)
    rg.cf_agency_packed = np.zeros(n, dtype=bool)
    rg.cf_name = np.empty(n, dtype=object)
    rg.closed_reason = np.empty(n, dtype=object)
    for i in range(n):
        e = cf.get(cf_key(rg.edge_data(i)))
        if e is None:
            continue
        rg.cf_cls[i] = e.cls
        rg.cf_unverified[i] = e.unverified
        rg.cf_sidepath[i] = e.sidepath
        rg.cf_packed[i] = e.surface == "packed"
        rg.cf_agency_packed[i] = e.surface == "packed" and e.surface_src == "agency"
        rg.cf_name[i] = e.trail_name
        if e.cls == -2:
            rg.closed_reason[i] = closed_reason(e, rg.cf_cfg)
    rg.cf_info = cf


def build_components(rg: RoutingGraph) -> None:
    """Car-free networks (union-find over class >= 1 edges), their road access points and a
    KD-tree over the nodes of the ones worth suggesting."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree

    cfg = rg.cf_cfg
    good = (rg.cf_cls >= 1) & ~rg.banned
    idx = np.nonzero(good)[0]
    n_nodes = len(rg.node_ids)
    rg.cf_comp_of_node = np.full(n_nodes, -1, dtype=np.int64)
    rg.cf_components = []
    # trail-only lengths (for spurs / exits along a component): every car-free edge
    keep = idx[rg._keep[idx]]
    from scipy.sparse import csr_matrix

    rg.cf_csr = csr_matrix((rg.length[keep], (rg.eu[keep], rg.ev[keep])), shape=(n_nodes, n_nodes))
    if not len(idx):
        rg.cf_tree, rg.cf_tree_nodes = None, np.zeros(0, dtype=np.int64)
        return
    A = coo_matrix((np.ones(len(idx)), (rg.eu[idx], rg.ev[idx])), shape=(n_nodes, n_nodes)).tocsr()
    _n, labels = connected_components(A, directed=False)
    touched = np.zeros(n_nodes, dtype=bool)
    touched[rg.eu[idx]] = True
    touched[rg.ev[idx]] = True
    # road access: class-0, non-banned edges at a node
    road = (rg.cf_cls == 0) & ~rg.banned
    road_at: dict[int, tuple[int, str]] = {}
    from .routing import _name as road_name

    for e in np.nonzero(road)[0]:
        for nd in (int(rg.eu[e]), int(rg.ev[e])):
            if not touched[nd]:
                continue
            lts = int(rg.lts[e])
            if nd not in road_at or lts < road_at[nd][0]:
                road_at[nd] = (lts, road_name(rg.edge_data(int(e))))
    comp_edges: dict[int, list[int]] = {}
    for e in idx:
        comp_edges.setdefault(int(labels[rg.eu[e]]), []).append(int(e))
    min_m = float(cfg.get("min_component_m", 400))
    min_acc3 = int(cfg.get("dead_end_cls3_min_access", 0))
    # nodes on a woods or closed trail: a class-3 dead end into them is not worth offering
    woods_node = np.zeros(n_nodes, dtype=bool)
    neg = np.nonzero(rg.cf_cls < 0)[0]
    woods_node[rg.eu[neg]] = True
    woods_node[rg.ev[neg]] = True
    tree_pts, tree_nodes = [], []
    for edges in comp_edges.values():
        ea = np.array(edges, dtype=np.int64)
        nodes = np.unique(np.r_[rg.eu[ea], rg.ev[ea]])
        access = {int(nd): road_at[int(nd)] for nd in nodes if int(nd) in road_at}
        if not access:
            continue  # no way in from a road (e.g. inside a closed or woods-only network)
        seen: set[str] = set()
        length = verified = 0.0
        by_cls: dict[int, float] = {}
        by_name: dict[str, float] = {}
        for e in edges:
            k = str(rg.eid[e])
            if k in seen:
                continue
            seen.add(k)
            m = float(rg.length[e])
            length += m
            if not rg.cf_unverified[e]:
                verified += m
            c = int(rg.cf_cls[e])
            by_cls[c] = by_cls.get(c, 0.0) + m
            if rg.cf_name[e]:
                by_name[str(rg.cf_name[e])] = by_name.get(str(rg.cf_name[e]), 0.0) + m
        comp = Component(
            id=len(rg.cf_components),
            length_m=length,
            verified_m=verified,
            name=max(by_name, key=by_name.get) if by_name else "",
            cls=max(by_cls, key=by_cls.get),
            unverified_frac=1.0 - verified / length if length else 0.0,
            nodes=nodes,
            access=access,
            edges=ea,
        )
        dead_end = comp.cls == 3 and len(access) < min_acc3 and bool(woods_node[nodes].any())
        comp.indexed = length >= min_m and not dead_end
        rg.cf_components.append(comp)
        rg.cf_comp_of_node[nodes] = comp.id
        if comp.indexed:
            tree_pts.append(np.c_[rg.xm[nodes], rg.ym[nodes]])
            tree_nodes.append(nodes)
    if tree_pts:
        rg.cf_tree_nodes = np.concatenate(tree_nodes)
        rg.cf_tree = cKDTree(np.vstack(tree_pts))
    else:
        rg.cf_tree, rg.cf_tree_nodes = None, np.zeros(0, dtype=np.int64)


def label(cfg: dict, cls: int) -> str:
    labels = cfg.get("labels") or {}
    return str(labels.get(cls, labels.get(str(cls), "car-free path")))


# ---------------------------------------------------------------- route stats
def _same_trail(a: str | None, b: str | None) -> bool:
    """Names that do not split a run: either missing, equal, or one a prefix of the other
    ("Highlands Rail Trail" / "Highlands Rail Trail Phase 1")."""
    if not a or not b:
        return True
    a, b = a.lower(), b.lower()
    return a == b or a.startswith(b) or b.startswith(a)


def carfree_runs(rg: RoutingGraph, edges) -> list[tuple[int, int]]:
    """[i, j) index ranges of the car-free runs of an edge sequence. A run is not split by a
    name variant of the same trail, and two runs of the same trail separated by less than
    stats.merge_gap_m of other edges (a road crossing) are one run."""
    sc = rg.cf_cfg.get("stats") or {}
    gap_m = float(sc.get("merge_gap_m", 60))
    ea = np.asarray(edges)
    if not len(ea):
        return []
    L = rg.length[ea]
    cf = rg.cf_cls[ea] >= 1
    raw: list[list] = []  # [i, j, name]
    i, n = 0, len(ea)
    while i < n:
        if not cf[i]:
            i += 1
            continue
        j = i + 1
        cur = rg.cf_name[ea[i]]
        while j < n and cf[j]:
            nm = rg.cf_name[ea[j]]
            if not _same_trail(nm, cur):
                break
            cur = cur or nm
            j += 1
        raw.append([i, j, cur])
        i = j
    runs: list[list] = []
    for r in raw:
        if runs:
            p = runs[-1]
            gap = float(L[p[1] : r[0]].sum())
            if gap <= gap_m and _same_trail(p[2], r[2]):
                p[1] = r[1]
                p[2] = p[2] or r[2]
                continue
        runs.append(r)
    return [(i, j) for i, j, _nm in runs]


def route_stats(rg: RoutingGraph, edges: list[int]) -> dict:
    """Car-free / closed / woods-trail miles and the car-free runs of an edge sequence.

    carfree_miles counts every pass (it is what the rider rides); carfree_distinct_miles counts
    each path once (out and back on 1 mi of trail: 2.0 and 1.0)."""
    cfg = rg.cf_cfg
    if not edges:
        return {
            "closed_miles": 0.0,
            "excluded_trail_miles": 0.0,
            "carfree_miles": 0.0,
            "carfree_distinct_miles": 0.0,
            "carfree_distinct_verified_miles": 0.0,
            "carfree_by_class": {"1": 0.0, "2": 0.0, "3": 0.0},
            "carfree_unverified_miles": 0.0,
            "carfree_max_passes": 0,
            "trails": [],
            "carfree_credit_mi": 0.0,
        }
    ea = np.asarray(edges)
    L = rg.length[ea]
    c = rg.cf_cls[ea].astype(int)
    cf = c >= 1
    passes = _passes(rg, ea)
    distinct = float((rg.length[ea] / passes)[cf].sum())
    distinct_v = float((rg.length[ea] / passes)[cf & ~rg.cf_unverified[ea]].sum())
    out = {
        "closed_miles": round(float(L[c == -2].sum()) / MILE_M, 3),
        "excluded_trail_miles": round(float(L[c == -1].sum()) / MILE_M, 3),
        "carfree_miles": round(float(L[cf].sum()) / MILE_M, 3),
        "carfree_distinct_miles": round(distinct / MILE_M, 3),
        "carfree_distinct_verified_miles": round(distinct_v / MILE_M, 3),
        "carfree_by_class": {str(k): round(float(L[c == k].sum()) / MILE_M, 3) for k in (1, 2, 3)},
        "carfree_unverified_miles": round(float(L[cf & rg.cf_unverified[ea]].sum()) / MILE_M, 3),
        "carfree_max_passes": int(passes[cf].max()) if cf.any() else 0,
    }
    st = cfg.get("stats") or {}
    min_m = float(st.get("trail_run_min_m", 160))
    flag_m = float(st.get("unverified_flag_m", 100))
    starts = np.r_[0.0, np.cumsum(L)[:-1]]
    trails = []
    for i, j in carfree_runs(rg, ea):
        seg = ea[i:j]
        on = cf[i:j]
        m = float(L[i:j][on].sum())
        if m < min_m:
            continue
        span = float(L[i:j].sum())
        by_cls: dict[int, float] = {}
        by_name: dict[str, float] = {}
        for e, le, ok in zip(seg, L[i:j], on, strict=True):
            if not ok:
                continue
            by_cls[int(rg.cf_cls[e])] = by_cls.get(int(rg.cf_cls[e]), 0.0) + float(le)
            if rg.cf_name[e]:
                by_name[str(rg.cf_name[e])] = by_name.get(str(rg.cf_name[e]), 0.0) + float(le)
        k = max(by_cls, key=by_cls.get)
        unv = float(L[i:j][on & rg.cf_unverified[seg]].sum())
        sid = float(L[i:j][on & rg.cf_sidepath[seg]].sum())
        trails.append(
            {
                "name": max(by_name, key=by_name.get) if by_name else None,
                "cls": k,
                "label": label(cfg, k),
                "miles": round(m / MILE_M, 2),
                "from_mi": round(float(starts[i]) / MILE_M, 2),
                "to_mi": round(float(starts[i] + span) / MILE_M, 2),
                "from_m": round(float(starts[i]), 1),
                "to_m": round(float(starts[i] + span), 1),
                "unverified": unv >= flag_m,
                "unverified_mi": round(unv / MILE_M, 2),
                "sidepath": sid > 0.5 * m,
            }
        )
    out["trails"] = trails
    out["carfree_credit_mi"] = round(credit_miles(rg, edges), 3)
    return out


def _passes(rg: RoutingGraph, ea: np.ndarray) -> np.ndarray:
    """For each position, how often the route rides that edge (either direction) in total."""
    keys = rg.eid[ea]
    _u, inv, counts = np.unique(keys.astype(str), return_inverse=True, return_counts=True)
    return counts[inv].astype(float)


def credit_miles(rg: RoutingGraph, edges: list[int]) -> float:
    """Car-free miles weighted by class credit (unverified miles get unverified_credit); each
    path earns credit for at most loops.max_credit_passes passes (one out and back)."""
    lc = rg.cf_cfg.get("loops") or {}
    credit = {int(k): float(v) for k, v in (lc.get("credit") or {}).items()}
    unv = float(lc.get("unverified_credit", 0.0))
    cap = float(lc.get("max_credit_passes", 2))
    if not edges:
        return 0.0
    ea = np.asarray(edges)
    c = rg.cf_cls[ea].astype(int)
    w = np.array([credit.get(int(k), 0.0) for k in c])
    w = np.where(rg.cf_unverified[ea], unv, w)
    w = np.where(c >= 1, w, 0.0)
    passes = _passes(rg, ea)
    w = w * np.minimum(1.0, cap / passes)
    return float((rg.length[ea] * w).sum()) / MILE_M


# ---------------------------------------------------------------- report (quietloops carfree)
def report(rg: RoutingGraph) -> str:
    """Miles by class and reason within 5 and 10 mi, the top components, closed miles."""
    from scipy.sparse.csgraph import dijkstra

    from .graph import Prefs

    cfg = rg.cf_cfg
    lines = []
    hx, hy = rg.xm[rg.home], rg.ym[rg.home]
    mid_x = (rg.xm[rg.eu] + rg.xm[rg.ev]) / 2
    mid_y = (rg.ym[rg.eu] + rg.ym[rg.ev]) / 2
    dist = np.hypot(mid_x - hx, mid_y - hy)
    first = np.zeros(rg.n_edges, dtype=bool)
    seen: set[str] = set()
    for i in range(rg.n_edges):
        k = str(rg.eid[i])
        if k not in seen:
            seen.add(k)
            first[i] = True
    reasons = np.array(
        [
            (rg.cf_info.get(cf_key(rg.edge_data(i))) or EdgeCF()).reason if first[i] else ""
            for i in range(rg.n_edges)
        ],
        dtype=object,
    )
    names = {
        -2: "closed to bikes",
        -1: "not everyday (woods)",
        1: "bike-only",
        2: "shared",
        3: "other car-free",
    }
    for r_mi in (5, 10):
        inside = first & (dist <= r_mi * MILE_M)
        lines.append(f"within {r_mi} mi of home (straight line, undirected miles):")
        for c in (1, 2, 3, -1, -2):
            m = inside & (rg.cf_cls == c)
            tot = rg.length[m].sum() / MILE_M
            unv = rg.length[m & rg.cf_unverified].sum() / MILE_M
            extra = f"  ({unv:.1f} unverified)" if c >= 1 else ""
            lines.append(f"  class {c:2d} {names[c]:22s} {tot:7.1f} mi{extra}")
            by: dict[str, float] = {}
            for i in np.nonzero(m)[0]:
                by[reasons[i]] = by.get(reasons[i], 0.0) + rg.length[i] / MILE_M
            for rsn, mi in sorted(by.items(), key=lambda x: -x[1])[:8]:
                lines.append(f"      {rsn:28s} {mi:7.1f} mi")
    # quiet-route distance from home to each component's nearest access node
    w = rg.weights(Prefs())
    d_w, pred = dijkstra(rg.csr(w), directed=True, indices=rg.home, return_predecessors=True)
    comps = sorted(rg.cf_components, key=lambda c: -c.length_m)[:15]
    lines.append("top car-free networks (by length):")
    for c in comps:
        acc = list(c.access)
        best = min(acc, key=lambda nd: d_w[nd])
        path = rg.path_from_pred(pred, rg.home, best) if np.isfinite(d_w[best]) else None
        road_mi = rg.length[path].sum() / MILE_M if path else float("nan")
        lines.append(
            f"  {c.name or '(unnamed)':42s} {c.length_m / MILE_M:5.2f} mi  class {c.cls}  "
            f"unverified {c.unverified_frac * 100:3.0f}%  access {len(acc):3d}  "
            f"from home {road_mi:5.1f} mi by quiet roads"
        )
    lines.append("closed miles by reason (undirected, whole graph):")
    by_reason: dict[str, float] = {}
    for i in np.nonzero(first & (rg.cf_cls == -2))[0]:
        by_reason[rg.closed_reason[i]] = (
            by_reason.get(rg.closed_reason[i], 0.0) + rg.length[i] / MILE_M
        )
    for rsn, mi in sorted(by_reason.items(), key=lambda x: -x[1])[:20]:
        lines.append(f"  {mi:6.1f} mi  {rsn}")
    lines.append("agency 'no' / 'restricted' that yielded to OSM (cycleway + designated + route):")
    closed_uses = set((cfg.get("closed") or {}).get("agency_bike_use", []))
    any_y = False
    for key, e in rg.cf_info.items():
        if e.agency and e.agency.get("bike_use") in closed_uses and e.cls != -2:
            any_y = True
            eid = key.split("|")[0]
            idxs = rg.eid_to_edges.get(eid) or []
            m = rg.length[idxs[0]] / MILE_M if idxs else 0.0
            lines.append(
                f"  {eid}: {e.trail_name or '(unnamed)'} {m:.2f} mi, "
                f"{e.agency.get('label')} says {e.agency.get('bike_use')}; class {e.cls} "
                f"({e.reason}; routes {','.join(e.route_networks) or '-'})"
            )
    if not any_y:
        lines.append("  none")
    return "\n".join(lines)


# ---------------------------------------------------------------- suggestions
# metric vector per edge for numpy sums: see _edge_metrics
_LEN, _L34, _CF, _WCF, _ELEV, _BAN, _CLOSED, _EXCL, _UNV, _SIDE, _UNP, _OVER = range(12)


def _edge_metrics(rg: RoutingGraph, prefs: Prefs) -> np.ndarray:
    """(n_edges, 12): length, LTS 3-4 m, car-free m, tier-weighted car-free m, climb m,
    banned m (incl. the rider's own bans), closed m, woods-trail m, unverified car-free m,
    sidepath car-free m, unpaved m, m above the rider's stress cap."""
    sc = rg.cf_cfg.get("suggest") or {}
    tier = {int(k): float(v) for k, v in (sc.get("tier_weight") or {}).items()}
    uw = float(sc.get("unverified_weight", 0.4))
    L = rg.length
    cf = rg.cf_cls >= 1
    tw = np.array([tier.get(int(c), 0.0) for c in rg.cf_cls]) * np.where(rg.cf_unverified, uw, 1.0)
    banned = rg.banned | rg.user_banned_mask(prefs)
    M = np.zeros((rg.n_edges, 12))
    M[:, _LEN] = L
    M[:, _L34] = np.where(rg.lts >= 3, L, 0.0)
    M[:, _CF] = np.where(cf, L, 0.0)
    M[:, _WCF] = np.where(cf, L * tw, 0.0)
    M[:, _ELEV] = rg.gain
    M[:, _BAN] = np.where(banned & ~rg.closed, L, 0.0)
    M[:, _CLOSED] = np.where(rg.closed, L, 0.0)
    M[:, _EXCL] = np.where(rg.cf_cls == -1, L, 0.0)
    M[:, _UNV] = np.where(cf & rg.cf_unverified, L, 0.0)
    M[:, _SIDE] = np.where(cf & rg.cf_sidepath, L, 0.0)
    M[:, _UNP] = np.where(rg.unpaved, L, 0.0)
    M[:, _OVER] = np.where(rg.lts > int(prefs.stress_cap), L, 0.0)
    return M


def _trail_csr(rg: RoutingGraph, avoid_unpaved: bool):
    """Trail-only lengths for spurs and through legs; without unpaved edges when the rider
    avoids unpaved surfaces (built once per RoutingGraph)."""
    if not avoid_unpaved:
        return rg.cf_csr
    m = getattr(rg, "_cf_csr_paved", None)
    if m is None:
        from scipy.sparse import csr_matrix

        n = len(rg.node_ids)
        keep = np.nonzero((rg.cf_cls >= 1) & ~rg.banned & rg._keep & ~rg.unpaved)[0]
        m = csr_matrix((rg.length[keep], (rg.eu[keep], rg.ev[keep])), shape=(n, n))
        rg._cf_csr_paved = m
    return m


def _csr_struct(rg: RoutingGraph):
    """CSR index structure (forward and transposed) with the edge index of every slot, so a
    per-window weight change is a numpy assignment instead of a new sparse matrix."""
    st = getattr(rg, "_cf_csr_struct", None)
    if st is not None:
        return st
    from scipy.sparse import csr_matrix

    keep = np.nonzero(rg._keep)[0]
    n = len(rg.node_ids)
    tag = np.arange(1, len(keep) + 1, dtype=float)
    M = csr_matrix((tag, (rg.eu[keep], rg.ev[keep])), shape=(n, n))
    MT = csr_matrix((tag, (rg.ev[keep], rg.eu[keep])), shape=(n, n))
    st = {
        "n": n,
        "f": (M.indptr, M.indices, keep[M.data.astype(np.int64) - 1]),
        "t": (MT.indptr, MT.indices, keep[MT.data.astype(np.int64) - 1]),
    }
    for k in ("f", "t"):
        slot = np.full(rg.n_edges, -1, dtype=np.int64)
        slot[st[k][2]] = np.arange(len(st[k][2]))
        st[k + "_slot"] = slot
    rg._cf_csr_struct = st
    return st


def _matrix(st: dict, which: str, w: np.ndarray, scale_edges: np.ndarray | None, mult: float):
    from scipy.sparse import csr_matrix

    indptr, indices, edge_of = st[which]
    data = w[edge_of].copy()
    if scale_edges is not None and len(scale_edges):
        slots = st[which + "_slot"][scale_edges]
        data[slots[slots >= 0]] *= mult
    return csr_matrix((data, indices, indptr), shape=(st["n"], st["n"]))


def _walk_back(rg: RoutingGraph, pred: np.ndarray, src: int, dst: int) -> list[int] | None:
    return rg.path_from_pred(pred, src, dst)


def _walk_forward(rg: RoutingGraph, pred_t: np.ndarray, node: int, dst: int) -> list[int] | None:
    """Edges node -> dst from a Dijkstra run on the transposed graph rooted at dst."""
    out = []
    guard = 0
    while node != dst:
        nxt = int(pred_t[node])
        if nxt < 0:
            return None
        out.append(rg._best[(node, nxt)])
        node = nxt
        guard += 1
        if guard > 100000:
            return None
    return out


def _stub_tips(rg: RoutingGraph, edges: list[int]) -> set[int]:
    """Turnaround nodes of out-and-back stubs already in a route (kept when pruning)."""
    return {
        int(rg.ev[a]) for a, b in zip(edges[:-1], edges[1:], strict=True) if int(rg.reverse[a]) == b
    }


def _longest_run(rg: RoutingGraph, edges: list[int]) -> float:
    best = cur = 0.0
    for e in edges:
        if rg.cf_cls[e] >= 1:
            cur += float(rg.length[e])
            best = max(best, cur)
        else:
            cur = 0.0
    return best


def _mi1(m: float) -> str:
    """Miles to one decimal, from the same 2-decimal value the option fields carry, so the
    text and the UI's stat line (toFixed(1) of that field) never disagree."""
    return f"{round(abs(m) / MILE_M, 2):.1f}"


@dataclass
class _Cand:
    rank: float
    kind: str
    comp: int
    edges: list[int]  # full variant (pruned)
    i0: int  # first changed edge index in the original route
    j_old: int  # end of the changed range in the original route (exclusive)
    j_new: int  # end of the changed range in the variant (exclusive)
    x: int
    end: int  # y (through) or F (out-and-back)
    m: np.ndarray  # metric deltas (variant - original)
    run_m: float
    near_m: float
    replaced: str | None


def trail_options(
    rg: RoutingGraph,
    route: Route,
    prefs: Prefs,
    protect_nodes: set[int] | None = None,
    cfg: dict | None = None,
) -> dict:
    """Tap-in variants of a route onto nearby car-free paths (through and out-and-back).

    {"options": [option, ...], "nearest": {...} | None}; see docs in config/carfree.yaml
    "suggest" for every threshold. Variants never add a banned, closed or woods-trail edge
    the route did not already use, never skip a protected node (manual vias, must-visit
    points) and are judged by net stress: LTS 3-4 added to reach a trail must be removed
    elsewhere in the same window."""
    from scipy.sparse.csgraph import dijkstra

    from .graph import Prefs as _Prefs
    from .routing import _name as road_name
    from .routing import prune_spurs

    cfg = cfg or rg.cf_cfg
    sc = cfg.get("suggest") or {}
    if route.extra.get("piece_starts"):
        return {"options": [], "nearest": None, "note": "needs a track fully on the mapped roads"}
    edges = list(route.edges)
    if not edges:
        return {"options": [], "nearest": None}
    t0 = time.time()
    cap = float(sc.get("time_cap_s", 2.0))
    protect_nodes = set(protect_nodes or ())
    nodes = [int(rg.eu[edges[0]])] + [int(rg.ev[e]) for e in edges]
    ea = np.asarray(edges)
    L = rg.length[ea]
    pos = np.r_[0.0, np.cumsum(L)]
    total = float(pos[-1])
    min_gain = float(sc.get("min_carfree_gain_m", 400))

    # a. scan: indexed car-free networks within search_radius_m of the route
    near: dict[int, dict[int, float]] = {}  # comp -> {route node index: distance}
    if rg.cf_tree is not None:
        pts = np.c_[rg.xm[nodes], rg.ym[nodes]]
        rad = float(sc.get("search_radius_m", 800))
        dd, ii = rg.cf_tree.query(pts, k=16, distance_upper_bound=rad)
        for ri in range(len(nodes)):
            for d, j in zip(dd[ri], ii[ri], strict=True):
                if not np.isfinite(d):
                    break
                c = int(rg.cf_comp_of_node[rg.cf_tree_nodes[j]])
                slot = near.setdefault(c, {})
                if d < slot.get(ri, math.inf):
                    slot[ri] = float(d)
    ridden: dict[int, float] = {}
    seen_e: set[str] = set()
    for e in edges:
        if rg.cf_cls[e] >= 1 and str(rg.eid[e]) not in seen_e:
            seen_e.add(str(rg.eid[e]))
            c = int(rg.cf_comp_of_node[rg.eu[e]])
            if c >= 0:
                ridden[c] = ridden.get(c, 0.0) + float(rg.length[e])
    tier = {int(k): float(v) for k, v in (sc.get("tier_weight") or {}).items()}
    slack = float(sc.get("slack_m", 1200))
    gap = float(sc.get("pass_gap_m", 1600))
    prot_idx = [i for i, n in enumerate(nodes) if n in protect_nodes and 0 < i < len(nodes) - 1]
    windows = []
    for c, hits in near.items():
        comp = rg.cf_components[c]
        if comp.length_m - ridden.get(c, 0.0) < min_gain:
            continue
        idx = sorted(hits)
        passes, cur = [], [idx[0]]
        for i in idx[1:]:
            # a new pass after a long stretch away from the network, or past a protected
            # via (a window never skips one, so each side gets its own)
            if pos[i] - pos[cur[-1]] > gap or any(cur[-1] < k <= i for k in prot_idx):
                passes.append(cur)
                cur = [i]
            else:
                cur.append(i)
        passes.append(cur)
        for ps in passes:
            s0, s1 = ps[0], ps[-1]
            A = int(np.searchsorted(pos, pos[s0] - slack, side="right")) - 1
            B = int(np.searchsorted(pos, pos[s1] + slack, side="left"))
            A, B = max(A, 0), min(B, len(nodes) - 1)
            for k in prot_idx:  # never skip a protected via
                if A < k < B:
                    if k <= s0:
                        A = k
                    elif k >= s1:
                        B = k
                    else:
                        A = B = -1
                        break
            if A < 0 or B <= A or A > s0 or B < s1:
                continue
            d_m = min(hits[i] for i in ps)
            prio = comp.length_m * tier.get(comp.cls, 0.5) / (1.0 + d_m / 400.0)
            windows.append((prio, c, A, B, ps))
    windows.sort(key=lambda w: -w[0])
    windows = windows[: int(sc.get("max_windows", 8))]
    for prio, c, A, B, _ps in windows:
        log.debug(
            "window %s (%.0f m): route mi %.2f-%.2f, priority %.0f",
            rg.cf_components[c].name,
            rg.cf_components[c].length_m,
            pos[A] / MILE_M,
            pos[B] / MILE_M,
            prio,
        )

    nearest = None
    # the nearest-path fallback never names a network the route already rides or touches
    touched = {c for c, m in ridden.items() if m > 0} | {
        int(c) for c in rg.cf_comp_of_node[np.asarray(nodes)] if c >= 0
    }
    if not windows:
        nearest = nearest_carfree(rg, nodes, exclude=touched)
        return {"options": [], "nearest": nearest}

    # b. weights: car-free preference at least min_pref; woods trails the route does not use
    #    cost 1e6; route edges outside the window x3 (no backtracking onto them)
    p2 = _Prefs(
        **{**prefs.__dict__, "carfree": max(float(prefs.carfree), float(sc.get("min_pref", 0.5)))}
    )
    w = rg.weights(p2)
    used = np.zeros(rg.n_edges, dtype=bool)
    used[ea] = True
    rev = rg.reverse[ea]
    used[rev[rev >= 0]] = True
    w = np.where((rg.cf_cls == -1) & ~used, w * float(sc.get("excluded_mult", 1e6)), w)
    st = _csr_struct(rg)
    M = _edge_metrics(rg, prefs)
    orig_eids = {str(e) for e in rg.eid[ea]}
    bad_edge = (rg.banned | rg.user_banned_mask(prefs) | (rg.cf_cls == -1)) & ~np.isin(
        rg.eid, list(orig_eids)
    )
    tips = _stub_tips(rg, edges)
    max_added = min(
        max(float(sc.get("min_added_cap_m", 1609)), float(sc.get("max_added_frac", 0.25)) * total),
        float(sc.get("max_added_m", 4828)),
    )
    min_saved = -float(sc.get("max_saved_frac", 0.15)) * total
    k_ent = int(sc.get("k_entries", 6))
    spur_max, spur_min = float(sc.get("spur_max_m", 3219)), float(sc.get("spur_min_m", 500))
    min_run = float(sc.get("min_run_m", 300))
    lts_w = float(sc.get("lts34_weight", 2.0))
    min_den = float(sc.get("min_denominator_m", 805))
    limit = 3.0 * (slack + max_added)
    off_mult = float(sc.get("off_window_mult", 3.0))
    need_share = float(sc.get("unverified_need_share", 0.5))
    avoid_unp = bool(prefs.avoid_unpaved)
    unp_max = float(sc.get("avoid_unpaved_max_m", 100))
    capped = int(prefs.stress_cap) < 4
    oab_side = float(sc.get("out_and_back_max_sidepath_frac", 0.5))
    thr_side = float(sc.get("through_sidepath_frac", 0.5))
    trail_csr = _trail_csr(rg, avoid_unp)

    def accept(m: np.ndarray, run_m: float, kind: str, why: list | None = None) -> bool:
        if why is not None:
            why.append(
                f"gain {m[_CF]:.0f} run {run_m:.0f} added {m[_LEN]:.0f} (max {max_added:.0f}) "
                f"ban {m[_BAN]:.0f} closed {m[_CLOSED]:.0f} woods {m[_EXCL]:.0f} "
                f"lts34 {m[_L34]:.0f} over-cap {m[_OVER]:.0f} unpaved {m[_UNP]:.0f} "
                f"sidepath {m[_SIDE]:.0f}"
            )
        gain = m[_CF]
        unv_share = m[_UNV] / gain if gain > 0 else 0.0
        side_share = m[_SIDE] / gain if gain > 0 else 0.0
        need = float(sc.get("unverified_min_gain_m", 800)) if unv_share > need_share else min_gain
        added = m[_LEN]
        return bool(
            gain >= need
            and run_m >= min_run
            and min_saved <= added <= max_added
            and added <= float(sc.get("max_cost_ratio", 3.0)) * gain
            and m[_BAN] <= 1e-6
            and m[_CLOSED] <= 1e-6
            and m[_EXCL] <= 1e-6
            and m[_L34] <= float(sc.get("max_net_lts34_m", 160))
            # the rider's own limits: no extra road above the stress cap, no gravel when
            # avoiding unpaved surfaces
            and (not capped or m[_OVER] <= 1e-6)
            and (not avoid_unp or m[_UNP] <= unp_max)
            # a sidewalk-like path beside a road is worth it only instead of that road
            and not (kind == "out_and_back" and side_share > oab_side)
            and not (kind == "through" and side_share > thr_side and m[_L34] >= -1e-6)
        )

    def rank_of(m: np.ndarray) -> float:
        benefit = m[_WCF] + lts_w * max(0.0, -m[_L34])
        return benefit / max(m[_LEN], min_den)

    def exact(kind, c, A, B, x, end, middle, extra_protect) -> _Cand | None:
        var = edges[:A] + middle + edges[B:]
        var = prune_spurs(rg, var, protect=protect_nodes | tips | extra_protect)
        if not var or bad_edge[np.asarray(var)].any():
            return None
        i0 = 0
        n_min = min(len(var), len(edges))
        while i0 < n_min and var[i0] == edges[i0]:
            i0 += 1
        j0 = 0
        while j0 < n_min - i0 and var[-1 - j0] == edges[-1 - j0]:
            j0 += 1
        new_mid, old_mid = var[i0 : len(var) - j0], edges[i0 : len(edges) - j0]
        if not new_mid:
            return None
        m = M[new_mid].sum(axis=0) - (M[old_mid].sum(axis=0) if old_mid else 0.0)
        run_m = _longest_run(rg, new_mid)
        if not accept(m, run_m, kind):
            return None
        # the entry point actually ridden: pruning can drop the planned x when the route
        # already ran along the trail, so take the first edge of the network in the change
        vpos = np.r_[0.0, np.cumsum(rg.length[np.asarray(new_mid)])]
        on_c = [
            k
            for k, e in enumerate(new_mid)
            if rg.cf_cls[e] >= 1 and int(rg.cf_comp_of_node[rg.eu[e]]) == c
        ]
        if not on_c:
            return None
        x = int(rg.eu[new_mid[on_c[0]]])
        near_m = float(vpos[on_c[0]])
        if kind == "out_and_back" and end not in {int(rg.ev[e]) for e in new_mid}:
            return None
        new_names = {road_name(rg.edge_data(e)) for e in new_mid}
        busy: dict[str, float] = {}
        for e in old_mid:
            if rg.lts[e] >= 3:
                nm = road_name(rg.edge_data(e))
                if nm not in new_names and not nm.startswith("unnamed"):
                    busy[nm] = busy.get(nm, 0.0) + float(rg.length[e])
        replaced = max(busy, key=busy.get) if busy else None
        return _Cand(
            rank_of(m),
            kind,
            c,
            var,
            i0,
            len(edges) - j0,
            len(var) - j0,
            x,
            end,
            m,
            run_m,
            near_m,
            replaced,
        )

    def seg(e_list) -> np.ndarray:
        return M[e_list].sum(axis=0) if e_list else np.zeros(M.shape[1])

    found: list[_Cand] = []
    partial = False
    for _prio, c, A, B, _ps in windows:
        if time.time() - t0 > cap:
            partial = True
            break
        comp = rg.cf_components[c]
        # route edges outside the window cost more (no backtracking onto them); a road the
        # route also rides inside the window (out and back on the same street) does not
        outside = np.r_[ea[:A], ea[B:]]
        orev = rg.reverse[outside]
        inside = ea[A:B]
        irev = rg.reverse[inside]
        scale = np.setdiff1d(
            np.r_[outside, orev[orev >= 0]], np.r_[inside, irev[irev >= 0]], assume_unique=False
        )
        Mf = _matrix(st, "f", w, scale, off_mult)
        Mt = _matrix(st, "t", w, scale, off_mult)
        a_node, b_node = nodes[A], nodes[B]
        df, pf = dijkstra(Mf, directed=True, indices=a_node, return_predecessors=True, limit=limit)
        dr, pr = dijkstra(Mt, directed=True, indices=b_node, return_predecessors=True, limit=limit)
        cn = comp.nodes
        ent = cn[np.isfinite(df[cn])]
        ent = ent[np.argsort(df[ent])][:k_ent]
        ext = cn[np.isfinite(dr[cn])]
        ext = ext[np.argsort(dr[ext])][: 2 * k_ent]
        old = seg(edges[A:B])
        seg_len = float(pos[B] - pos[A])
        to_b: dict[int, list[int] | None] = {}
        approx: list[tuple[float, str, int, int, list[int], set[int]]] = []
        for x in (int(v) for v in ent):
            ax = _walk_back(rg, pf, a_node, x)
            if ax is None:
                continue
            dt, pt = dijkstra(
                trail_csr, directed=True, indices=x, return_predecessors=True, limit=2 * spur_max
            )
            m_ax = seg(ax)
            # through: x -> y along the trail, then on to B
            for y in (int(v) for v in ext):
                if y == x or not np.isfinite(dt[y]) or dt[y] < min_run:
                    continue
                if y not in to_b:
                    to_b[y] = _walk_forward(rg, pr, y, b_node)
                yb = to_b[y]
                xy = rg.path_from_pred(pt, x, y)
                if yb is None or xy is None:
                    continue
                m = m_ax + seg(xy) + seg(yb) - old
                if accept(m, float(dt[y]), "through"):
                    approx.append((rank_of(m), "through", x, y, ax + xy + yb, set()))
                elif log.isEnabledFor(logging.DEBUG):
                    why: list[str] = []
                    accept(m, float(dt[y]), "through", why)
                    log.debug("  through %d->%d rejected: %s", x, y, why[0])
            # out-and-back: as far along the trail as the added-distance budget allows
            if x not in to_b:
                to_b[x] = _walk_forward(rg, pr, x, b_node)
            xb = to_b[x]
            if xb is None:
                continue
            len_ax, len_xb = (
                float(rg.length[ax].sum()) if ax else 0.0,
                float(rg.length[xb].sum()) if xb else 0.0,
            )
            budget = min(spur_max, (max_added - (len_ax + len_xb - seg_len)) / 2.0)
            if budget < spur_min:
                continue
            reach = cn[np.isfinite(dt[cn]) & (dt[cn] <= budget)]
            if not len(reach):
                continue
            F = int(reach[np.argmax(dt[reach])])
            if dt[F] < spur_min:
                continue
            xf = rg.path_from_pred(pt, x, F)
            if not xf:
                continue
            back = [int(rg.reverse[e]) for e in reversed(xf)]
            if min(back) < 0:
                continue  # a one-way piece cannot be ridden back
            m = m_ax + seg(xf) + seg(back) + seg(xb) - old
            if accept(m, float(dt[F]), "out_and_back"):
                approx.append((rank_of(m), "out_and_back", x, F, ax + xf + back + xb, {F}))
            elif log.isEnabledFor(logging.DEBUG):
                why = []
                accept(m, float(dt[F]), "out_and_back", why)
                log.debug("  out-and-back %d->%d rejected: %s", x, F, why[0])
        log.debug(
            "window %s: %d entries, %d exits, %d through + %d out-and-back pass the screen",
            comp.name,
            len(ent),
            len(ext),
            sum(1 for a in approx if a[1] == "through"),
            sum(1 for a in approx if a[1] == "out_and_back"),
        )
        # exact check (pruned, against the original) for the best few of each kind
        for kind in ("through", "out_and_back"):
            best = sorted((a for a in approx if a[1] == kind), key=lambda a: -a[0])[:4]
            for _r, _k, x, end, middle, extra in best:
                cand = exact(kind, c, A, B, x, end, middle, extra)
                if cand is not None:
                    found.append(cand)
                    break

    # f. one per (network, kind), no near-duplicates, best first
    found.sort(key=lambda f: -f.rank)
    kept: list[_Cand] = []
    used_kinds: set[tuple[int, str]] = set()
    jac = float(sc.get("dedupe_jaccard", 0.5))
    for f in found:
        if (f.comp, f.kind) in used_kinds:
            continue
        ch = {str(rg.eid[e]) for e in f.edges[f.i0 : f.j_new]}
        dup = False
        for k in kept:
            kh = {str(rg.eid[e]) for e in k.edges[k.i0 : k.j_new]}
            if ch and kh and len(ch & kh) / len(ch | kh) > jac:
                dup = True
                break
        if dup:
            continue
        kept.append(f)
        used_kinds.add((f.comp, f.kind))
        if len(kept) >= int(sc.get("max_options", 3)):
            break
    options = [
        _option(rg, route, prefs, cfg, f, n, nodes, pos, protect_nodes)
        for n, f in enumerate(kept, 1)
    ]
    out: dict = {"options": options, "nearest": None}
    if partial:
        # safety cap hit (a loaded machine): say so instead of a misleading "nearest" line
        log.info("trail_options: time cap %.1f s hit after %d windows", cap, len(found))
        out["partial"] = True
        if not options:
            out["note"] = "were not finished in time; plan the route again"
    elif not options:
        out["nearest"] = nearest_carfree(rg, nodes, exclude=touched)
    return out


def _option(rg, route, prefs, cfg, f: _Cand, n: int, nodes, pos, protect_nodes) -> dict:
    from .routing import build_route

    tx = cfg.get("text") or {}
    r = build_route(rg, f.edges, prefs, protect=sorted(protect_nodes) if protect_nodes else None)
    new_mid = f.edges[f.i0 : f.j_new]
    comp = rg.cf_components[f.comp]
    # the gained car-free stretch: its name, class and flags
    old_e = {str(e) for e in rg.eid[np.asarray(route.edges)]}
    gained = [e for e in new_mid if rg.cf_cls[e] >= 1 and str(rg.eid[e]) not in old_e] or [
        e for e in new_mid if rg.cf_cls[e] >= 1
    ]
    by_cls: dict[int, float] = {}
    by_name: dict[str, float] = {}
    unv = side = tot = 0.0
    for e in gained:
        m = float(rg.length[e])
        tot += m
        by_cls[int(rg.cf_cls[e])] = by_cls.get(int(rg.cf_cls[e]), 0.0) + m
        if rg.cf_name[e]:
            by_name[str(rg.cf_name[e])] = by_name.get(str(rg.cf_name[e]), 0.0) + m
        unv += m if rg.cf_unverified[e] else 0.0
        side += m if rg.cf_sidepath[e] else 0.0
    cls = max(by_cls, key=by_cls.get) if by_cls else comp.cls
    trail = (max(by_name, key=by_name.get) if by_name else comp.name) or tx.get(
        "unnamed", "unnamed car-free path"
    )
    sc = cfg.get("suggest") or {}
    # any real amount of unverified access is flagged (not only a majority of the gain)
    unverified = unv >= float(sc.get("unverified_flag_m", 100))
    sidepath = tot > 0 and side > 0.5 * tot
    unpaved_m = max(0.0, float(f.m[_UNP]))
    lab = label(cfg, cls)
    at_m = float(pos[f.i0])
    added_m = r.distance_m - route.distance_m
    gain_m = (
        float(r.extra.get("carfree_miles", 0.0) - route.extra.get("carfree_miles", 0.0)) * MILE_M
    )
    lts34_net = f.m[_L34]
    if abs(added_m) < 0.05 * MILE_M:
        added = tx.get("added_same", "is about the same length")
    elif added_m > 0:
        added = tx.get("added_more", "adds {mi} mi").format(mi=_mi1(added_m))
    else:
        added = tx.get("added_less", "is {mi} mi shorter").format(mi=_mi1(added_m))
    near = (
        tx.get("near_here", "right here")
        if f.near_m < 30
        else tx.get("near_away", "{mi} mi away by road").format(
            mi=f"{max(f.near_m, 0.05 * MILE_M) / MILE_M:.1f}"
        )
    )
    on_route = bool(set(nodes[max(f.i0 - 1, 0) : f.j_old + 2]) & set(comp.nodes.tolist()))
    vals = {
        "at_mi": f"{at_m / MILE_M:.1f}",
        "trail": trail,
        "label": lab,
        "added": added,
        "gain": _mi1(max(gain_m, 0.0)),
        "near": near,
        "relation": tx.get("relation_crosses", "crosses")
        if on_route
        else tx.get("relation_passes", "passes near"),
    }
    key = "through" if f.kind == "through" else "out_and_back"
    text = tx.get(key, "").format(**vals)
    if lts34_net < -0.05 * MILE_M and f.replaced:
        text += tx.get("skips", "").format(lts34=_mi1(-lts34_net), road=f.replaced)
    elif round(lts34_net / MILE_M, 2) >= 0.05:
        text += tx.get("adds_busy", ", adds {mi} mi of busy road (LTS 3-4)").format(
            mi=_mi1(lts34_net)
        )
    if unpaved_m >= float(sc.get("unpaved_text_m", 160)):
        text += tx.get("unpaved", ", {mi} mi unpaved").format(mi=_mi1(unpaved_m))
    if unverified:
        text += tx.get("unverified", ", {mi} mi with bike access not confirmed").format(
            mi=_mi1(unv)
        )
    if sidepath:
        text += tx.get("sidepath", "")
    text += "."
    tap = int(rg.eu[new_mid[0]])
    coords: list[list[float]] = []
    for e in new_mid:
        pts = [[round(x, 6), round(y, 6)] for x, y in rg.edge_data(e)["geometry"].coords]
        coords.extend(pts[1:] if coords else pts)
    return {
        "id": f"cf{n}-{f.comp}-{f.kind}-{f.i0}",
        "n": n,
        "trail": trail,
        "cls": int(cls),
        "label": lab,
        "unverified": bool(unverified),
        "sidepath": bool(sidepath),
        "kind": f.kind,
        "at_mi": round(at_m / MILE_M, 2),
        # where the variant leaves the route ("At mile N", the map marker) and where it
        # gets onto the trail (the same point when the trail is right here)
        "tap": [round(float(rg.lat[tap]), 6), round(float(rg.lon[tap]), 6)],
        "entry": [round(float(rg.lat[f.x]), 6), round(float(rg.lon[f.x]), 6)],
        "unverified_mi": round(unv / MILE_M, 2),
        "unpaved_added_mi": round(unpaved_m / MILE_M, 2),
        "turnaround": [round(float(rg.lat[f.end]), 6), round(float(rg.lon[f.end]), 6)]
        if f.kind == "out_and_back"
        else None,
        "rejoin_mi": round(float(pos[f.j_old]) / MILE_M, 2),
        "added_mi": round(added_m / MILE_M, 2),
        "distance_mi": round(r.distance_mi, 2),
        "carfree_gain_mi": round(gain_m / MILE_M, 2),
        "carfree_total_mi": round(float(r.extra.get("carfree_miles", 0.0)), 2),
        "lts34_removed_mi": round(max(0.0, -float(lts34_net)) / MILE_M, 2),
        "lts34_net_mi": round(float(lts34_net) / MILE_M, 2),
        "replaced_road": f.replaced,
        "gain_change_ft": round(float(f.m[_ELEV]) * 3.28084),
        "near": near,
        "text": text,
        "preview": coords,
        "path": r.extra["path"],
        "protect": sorted(
            {int(rg.node_ids[p]) for p in protect_nodes}
            | ({int(rg.node_ids[f.end])} if f.kind == "out_and_back" else set())
        ),
        "closed_miles": float(r.extra.get("closed_miles", 0.0)),
    }


def nearest_carfree(
    rg: RoutingGraph, sources: list[int], exclude: set[int] | None = None
) -> dict | None:
    """The nearest indexed car-free network by quiet roads from any of `sources` (network
    distance, never a straight line), or None within suggest.nearest_limit_mi."""
    from scipy.sparse.csgraph import dijkstra

    from .graph import Prefs as _Prefs
    from .routing import _name as road_name

    cfg = rg.cf_cfg
    sc = cfg.get("suggest") or {}
    tx = cfg.get("text") or {}
    if not rg.cf_components:
        return None
    exclude = exclude or set()
    lim_m = float(sc.get("nearest_limit_mi", 8)) * MILE_M
    w = rg.weights(_Prefs())
    src = sorted({int(s) for s in sources})
    dist, pred, _srcs = dijkstra(
        rg.csr(w),
        directed=True,
        indices=src,
        return_predecessors=True,
        min_only=True,
        limit=lim_m * 4.0,
    )
    best = None
    for c in rg.cf_components:
        if c.id in exclude or not c.indexed:
            continue
        for nd in c.access:
            if np.isfinite(dist[nd]) and (best is None or dist[nd] < best[0]):
                best = (float(dist[nd]), c, nd)
    if best is None:
        return None
    _d, comp, nd = best
    path: list[int] = []
    node = nd
    srcset = set(src)
    while node not in srcset:
        p = int(pred[node])
        if p < 0:
            break
        path.append(rg._best[(p, node)])
        node = p
    path.reverse()
    length = float(rg.length[path].sum()) if path else 0.0
    if length > lim_m:
        return None
    busy: dict[str, float] = {}
    for e in path:
        if rg.lts[e] >= 3:
            nm = road_name(rg.edge_data(e))
            if not nm.startswith("unnamed"):
                busy[nm] = busy.get(nm, 0.0) + float(rg.length[e])
    lts34 = float(sum(rg.length[e] for e in path if rg.lts[e] >= 3))
    via = max(busy, key=busy.get) if busy else None
    trail = comp.name or tx.get("unnamed", "unnamed car-free path")
    mi = f"{length / MILE_M:.1f}"
    # "by quiet roads" only when the way there really is quiet
    if via and lts34 / MILE_M >= float(tx.get("nearest_busy_min_mi", 0.1)):
        text = tx.get(
            "nearest_busy",
            "Nearest car-free path: {trail}, {mi} mi away by road ({lts34} mi on busy roads, "
            "mostly {road})",
        ).format(trail=trail, mi=mi, lts34=f"{lts34 / MILE_M:.1f}", road=via)
    else:
        text = tx.get("nearest", "Nearest car-free path: {trail}, {mi} mi away by quiet roads")
        text = text.format(trail=trail, mi=mi)
    return {
        "trail": trail,
        "cls": int(comp.cls),
        "label": label(cfg, comp.cls),
        "by_road_mi": round(length / MILE_M, 2),
        "lts34_mi": round(lts34 / MILE_M, 2),
        "via_road": via,
        "trail_mi": round(comp.length_m / MILE_M, 2),
        "lat": round(float(rg.lat[nd]), 6),
        "lon": round(float(rg.lon[nd]), 6),
        "text": text,
    }


def to_jsonable(ecf: EdgeCF) -> dict:
    return asdict(ecf)


__all__ = [
    "EdgeCF",
    "trail_options",
    "nearest_carfree",
    "classify_tags",
    "classify_graph",
    "classify_cached",
    "load_carfree_config",
    "route_stats",
    "report",
    "math",
]
