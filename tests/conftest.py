"""Shared fixtures. Data-backed tests skip when `make build` has not produced the graph."""

import pytest

from quietloops.config import load_lts_rules, load_settings


@pytest.fixture(scope="session")
def settings():
    return load_settings()


@pytest.fixture(scope="session")
def graph(settings):
    from quietloops.ingest import load_graph

    if not settings.graph_path.exists():
        pytest.skip("no built graph (run `make build`)")
    return load_graph(settings)


@pytest.fixture(scope="session")
def rg(graph, settings):
    from quietloops.graph import RoutingGraph

    return RoutingGraph(
        graph, settings, load_lts_rules(settings.root), layers_path=settings.layers_geojson_path
    )


# ---------- synthetic graph (no data needed) ----------
def make_line_graph(settings, specs: list[dict], crossings: dict[int, dict] | None = None):
    """A RoutingGraph for one straight road running east from home, one edge per spec (both
    directions). Spec keys (all optional): length_m (200), name, ref, lts (1), highway,
    maxspeed (25; a posted limit only when given), lanes (2), unpaved, surface, banned, rise_m
    (elevation change over the edge). crossings = {node position: {"name", "ref"}} adds a
    major road (trunk, not routable) crossing the line at that node. Node ids are 1..n+1 from
    west to east."""
    import math

    import networkx as nx
    from pyproj import Transformer
    from shapely.geometry import LineString

    from quietloops.config import load_lts_rules
    from quietloops.graph import RoutingGraph

    to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True)
    lat0, lon0 = settings.home_lat, settings.home_lon
    deg_per_m = 1.0 / (111_320.0 * math.cos(math.radians(lat0)))
    G = nx.MultiDiGraph()
    x = 0.0
    elev = 100.0
    G.graph["home_node"] = 1
    G.add_node(1, x=lon0, y=lat0, elev=elev, routable=True)
    rules = load_lts_rules(settings.root)
    lts_mult = {1: 1.0, 2: 1.15, 3: 2.5, 4: 6.0}

    def add_edge(u, v, coords, z, spec, routable=True, major=False):
        geom = LineString(coords)
        gm = LineString([to_m.transform(a, b) for a, b in coords])
        rise = z[-1] - z[0]
        G.add_edge(
            u,
            v,
            geometry=geom,
            geom_m=gm,
            length_m=gm.length,
            lts=spec.get("lts", 1),
            lts_mult=lts_mult[spec.get("lts", 1)],
            ban_mult=1000.0 if spec.get("banned") else 1.0,
            ban_ids=["test-ban"] if spec.get("banned") else [],
            routable=routable,
            major=major,
            unpaved=bool(spec.get("unpaved")),
            surface=spec.get("surface"),
            maxspeed_mph=spec.get("maxspeed", 25),
            # a spec that sets maxspeed has a posted limit; otherwise 25 is a class default
            maxspeed_tagged=spec.get("maxspeed_tagged", "maxspeed" in spec),
            lanes_n=spec.get("lanes", 2),
            name=spec.get("name"),
            ref=spec.get("ref"),
            highway=spec.get("highway", "residential"),
            eid=f"{min(u, v)}-{max(u, v)}",
            gain_m=max(rise, 0.0),
            loss_m=max(-rise, 0.0),
            max_grade=abs(rise) / gm.length if gm.length else 0.0,
            elev=list(z),
            bearing_start=90.0 if coords[-1][0] > coords[0][0] else 270.0,
            bearing_end=90.0 if coords[-1][0] > coords[0][0] else 270.0,
        )

    for i, spec in enumerate(specs):
        u, v = i + 1, i + 2
        length = float(spec.get("length_m", 200.0))
        n_sub = max(1, int(length // 50))
        xs = [x + length * k / n_sub for k in range(n_sub + 1)]
        coords = [(lon0 + xx * deg_per_m, lat0) for xx in xs]
        rise = float(spec.get("rise_m", 0.0))
        z = [elev + rise * k / n_sub for k in range(n_sub + 1)]
        G.add_node(v, x=coords[-1][0], y=lat0, elev=z[-1], routable=True)
        add_edge(u, v, coords, z, spec)
        add_edge(v, u, coords[::-1], z[::-1], spec)
        x += length
        elev = z[-1]
    for pos, road in (crossings or {}).items():
        lon, lat = G.nodes[pos]["x"], G.nodes[pos]["y"]
        z = G.nodes[pos]["elev"]
        spec = {"name": road.get("name"), "ref": road.get("ref"), "lts": 4, "highway": "trunk"}
        for k, dlat in ((1, 0.003), (2, -0.003)):
            nid = 1000 * pos + k
            G.add_node(nid, x=lon, y=lat + dlat, elev=z, routable=False)
            add_edge(pos, nid, [(lon, lat), (lon, lat + dlat)], [z, z], spec, False, True)
            add_edge(nid, pos, [(lon, lat + dlat), (lon, lat)], [z, z], spec, False, True)
    return RoutingGraph(G, settings, rules)


def forward_edges(rg, n_edges: int) -> list[int]:
    """Edge indices of a make_line_graph road from west to east."""
    return [rg.pair_index[(rg.node_index[i + 1], rg.node_index[i + 2])] for i in range(n_edges)]


# ---------- synthetic graphs with arbitrary tags (car-free tests) ----------
LTS_MULT = {1: 1.0, 2: 1.15, 3: 2.5, 4: 6.0}


def build_graph(
    settings,
    nodes: dict[int, tuple[float, float]],
    edges: list[dict],
    home: int,
    layers_fc: dict | None = None,
    cfg: dict | None = None,
):
    """A RoutingGraph from nodes {id: (x_m, y_m) east/north of home} and edges (both
    directions unless oneway). Edge keys: u, v, via (extra (x_m, y_m) vertices), lts (1),
    highway (residential), name, surface, unpaved, banned, osmid, and any OSM tag the
    car-free classifier reads (bicycle, foot, access, mtb_scale, sac_scale, ...).
    layers_fc is an in-memory layers.geojson FeatureCollection (agency trails, routes)."""
    import json
    import math
    import tempfile
    from pathlib import Path

    import networkx as nx
    from pyproj import Transformer
    from shapely.geometry import LineString

    from quietloops.carfree import load_carfree_config
    from quietloops.config import load_lts_rules
    from quietloops.graph import RoutingGraph

    to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True)
    to_ll = Transformer.from_crs(f"EPSG:{settings.metric_epsg}", "EPSG:4326", always_xy=True)
    hx, hy = to_m.transform(settings.home_lon, settings.home_lat)
    G = nx.MultiDiGraph()
    G.graph["home_node"] = home
    for n, (x, y) in nodes.items():
        lon, lat = to_ll.transform(hx + x, hy + y)
        G.add_node(n, x=lon, y=lat, elev=100.0, routable=True)

    def bearing(a, b):
        return (math.degrees(math.atan2(b[0] - a[0], b[1] - a[1])) + 360) % 360

    unpaved_surfaces = set(load_lts_rules(settings.root).get("unpaved_surfaces", []))
    tags_keep = (
        "bicycle foot access motor_vehicle vehicle segregated tracktype smoothness sac_scale "
        "informal trail_visibility operator footway mtb_scale mtb_scale_imba"
    ).split()
    for i, spec in enumerate(edges):
        u, v = spec["u"], spec["v"]
        pts_m = [nodes[u], *spec.get("via", []), nodes[v]]
        for a, b, pm in ((u, v, pts_m), (v, u, pts_m[::-1])):
            if a == v and spec.get("oneway"):
                continue
            gm = LineString([(hx + x, hy + y) for x, y in pm])
            geom = LineString([to_ll.transform(hx + x, hy + y) for x, y in pm])
            lts = spec.get("lts", 1)
            d = {
                "geometry": geom,
                "geom_m": gm,
                "length_m": gm.length,
                "lts": lts,
                "lts_mult": LTS_MULT[lts],
                "ban_mult": 1000.0 if spec.get("banned") else 1.0,
                "ban_ids": ["test-ban"] if spec.get("banned") else [],
                "routable": True,
                "major": False,
                # like ingest: an unpaved OSM surface marks the edge unpaved
                "unpaved": bool(spec.get("unpaved", spec.get("surface") in unpaved_surfaces)),
                "surface": spec.get("surface"),
                "maxspeed_mph": spec.get("maxspeed", 25),
                "maxspeed_tagged": "maxspeed" in spec,
                "lanes_n": 2,
                "name": spec.get("name"),
                "ref": None,
                "highway": spec.get("highway", "residential"),
                "eid": f"{min(a, b)}-{max(a, b)}",
                "osmid": spec.get("osmid", 1000 + i),
                "gain_m": 0.0,
                "loss_m": 0.0,
                "max_grade": 0.0,
                "elev": [100.0] * len(pm),
                "bearing_start": bearing(pm[0], pm[1]),
                "bearing_end": bearing(pm[-2], pm[-1]),
            }
            for k in tags_keep:
                if k in spec:
                    d[k] = spec[k]
            G.add_edge(a, b, **d)
    rules = load_lts_rules(settings.root)
    cfg = cfg if cfg is not None else load_carfree_config(settings.root)
    if layers_fc is None:
        return RoutingGraph(G, settings, rules, carfree_cfg=cfg)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "layers.geojson"
        path.write_text(json.dumps(layers_fc), encoding="utf-8")
        return RoutingGraph(G, settings, rules, carfree_cfg=cfg, layers_path=path)


def feature_m(settings, coords_m: list[tuple[float, float]], **props) -> dict:
    """A layers.geojson LineString feature from (x_m, y_m) offsets east/north of home."""
    from pyproj import Transformer

    to_m = Transformer.from_crs("EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True)
    to_ll = Transformer.from_crs(f"EPSG:{settings.metric_epsg}", "EPSG:4326", always_xy=True)
    hx, hy = to_m.transform(settings.home_lon, settings.home_lat)
    coords = [list(to_ll.transform(hx + x, hy + y)) for x, y in coords_m]
    base = {"kind": "trail", "source": "njsp", "bike_use": "yes", "name": "Agency Trail"}
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coords},
        "properties": {**base, **props},
    }


def make_grid_graph(
    settings,
    n: int = 7,
    spacing_m: float = 500.0,
    carfree_path: dict | None = None,
    extra_edges: list[dict] | None = None,
    extra_nodes: dict | None = None,
    road: dict | None = None,
    cfg: dict | None = None,
    zigzag: bool = True,
):
    """An n x n grid of LTS-2 residential streets, home in the middle (node 0 at (0, 0)).
    Node ids: 100 * (col + off) + (row + off) with off = n // 2 (home = 100*off + off,
    renumbered to 0). carfree_path = edge spec keys for a car-free path that runs parallel
    to the bottom-but-one row, 120 m north of it, between its first and last columns, with a
    zig-zag so it is 25 % longer than the street (an Off preference keeps to the street);
    zigzag=False makes it straight, so plain routing would use it."""
    off = n // 2
    nodes: dict[int, tuple[float, float]] = {}

    def nid(c, r):
        return 0 if (c, r) == (off, off) else 100 * (c + 1) + (r + 1)

    for c in range(n):
        for r in range(n):
            nodes[nid(c, r)] = ((c - off) * spacing_m, (r - off) * spacing_m)
    road = {"lts": 2, "highway": "residential", **(road or {})}
    edges = []
    for c in range(n):
        for r in range(n):
            if c + 1 < n:
                edges.append({"u": nid(c, r), "v": nid(c + 1, r), "name": f"Row {r}", **road})
            if r + 1 < n:
                edges.append({"u": nid(c, r), "v": nid(c, r + 1), "name": f"Col {c}", **road})
    if carfree_path is not None:
        r = 1
        y = (r - off) * spacing_m + 120.0
        x0, x1 = (0 - off) * spacing_m, (n - 1 - off) * spacing_m
        nodes[9001] = (x0, y)
        nodes[9002] = (x1, y)
        # zig-zag: amplitude so the path is ~25 % longer than its straight line
        k = 2 * (n - 1)
        step = (x1 - x0) / k
        amp = step * 0.75
        via = [(x0 + step * (i + 0.5), y + (amp if i % 2 else -amp) * 0.5) for i in range(k)]
        if not zigzag:  # straight: cheaper than the street (LTS 1 against LTS 2)
            via = []
        spec = {
            "u": 9001,
            "v": 9002,
            "via": via,
            "highway": "cycleway",
            "surface": "asphalt",
            "name": "Test Rail Trail",
            "lts": 1,
            **carfree_path,
        }
        edges.append(spec)
        edges.append({"u": nid(0, r), "v": 9001, "name": "Link West", **road})
        edges.append({"u": nid(n - 1, r), "v": 9002, "name": "Link East", **road})
    nodes.update(extra_nodes or {})
    edges.extend(extra_edges or [])
    return build_graph(settings, nodes, edges, home=0, cfg=cfg)
