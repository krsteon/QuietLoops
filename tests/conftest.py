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

    return RoutingGraph(graph, settings, load_lts_rules(settings.root))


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
