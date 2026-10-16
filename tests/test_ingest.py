"""Graph structure checks on the built graph: connectivity, home node, ban edges."""

import networkx as nx

from quietloops.config import MILE_M, load_bans


def test_home_node_in_largest_component(graph):
    home = graph.graph["home_node"]
    assert graph.nodes[home]["routable"]
    R = nx.Graph()
    for u, v, _k, d in graph.edges(keys=True, data=True):
        if d["routable"]:
            R.add_edge(u, v)
    largest = max(nx.connected_components(R), key=len)
    assert home in largest
    assert len(largest) == graph.graph["main_component_size"]


def test_home_node_is_near_home(graph, settings):
    home = graph.graph["home_node"]
    n = graph.nodes[home]
    assert abs(n["y"] - settings.home_lat) < 0.005
    assert abs(n["x"] - settings.home_lon) < 0.005


def test_every_edge_has_core_attributes(graph):
    for _u, _v, _k, d in graph.edges(keys=True, data=True):
        assert d["lts"] in (1, 2, 3, 4)
        assert d["length_m"] > 0
        assert d["geometry"].geom_type == "LineString"
        assert d["ban_mult"] in (1.0,) or d["ban_mult"] >= 1000
        assert isinstance(d["ban_ids"], list)
        break


def test_bans_matched_edges(graph):
    counts = graph.graph["ban_counts"]
    for feat in load_bans()["features"]:
        bid = feat["properties"]["id"]
        assert counts.get(bid, 0) > 0, f"ban {bid} matched nothing"


def test_hamburg_stretch_is_banned_and_routable(graph):
    """The banned Hamburg Turnpike edges exist, are rideable, and carry the ban multiplier."""
    hits = [
        d
        for _u, _v, _k, d in graph.edges(keys=True, data=True)
        if "hamburg-tpk-bloomingdale-riverdale" in d["ban_ids"]
    ]
    assert len(hits) >= 10
    miles = sum(d["length_m"] for d in hits) / MILE_M / 2  # both directions
    assert 1.0 < miles < 5.0, miles
    assert all(d["ban_mult"] >= 1000 for d in hits)
    assert any(d["routable"] for d in hits)
    names = {str(d.get("name")).lower() for d in hits}
    assert any("hamburg" in n for n in names)
    assert not any(n.startswith("main street") for n in names)  # Main St is tolerated


def test_nj23_banned_by_ref(graph):
    hits = [
        d for _u, _v, _k, d in graph.edges(keys=True, data=True) if "nj-23-along" in d["ban_ids"]
    ]
    assert len(hits) > 100
    for d in hits:
        ref = d.get("ref")
        refs = ref if isinstance(ref, list) else [ref]
        assert any("NJ 23" in str(r) for r in refs)


def test_trunk_kept_for_display_but_not_routable(graph):
    trunk = [
        d for _u, _v, _k, d in graph.edges(keys=True, data=True) if d.get("highway") == "trunk"
    ]
    assert trunk, "trunk geometry should be kept for drawing/crossing detection"
    assert not any(d["routable"] for d in trunk)
    assert all(d["display_only"] for d in trunk)


def test_elevation_present(graph):
    assert graph.graph["elevation_source"] in ("3dep", "valhalla")
    home = graph.graph["home_node"]
    assert 50 < graph.nodes[home]["elev"] < 400  # Butler sits around 150-200 m
