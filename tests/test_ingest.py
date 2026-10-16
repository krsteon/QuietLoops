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


def test_oneway_streets_are_directed(graph):
    """oneway=yes roads (without oneway:bicycle=no) must not have a mirrored reverse edge.

    Loop roads and divided roads legitimately have u->v and v->u edges that are
    different pieces of asphalt, so only exact reversed copies count.
    """
    first = {}
    for u, v, _k, d in graph.edges(keys=True, data=True):
        if d["routable"]:
            first.setdefault((u, v), d)
    oneway = [
        ((u, v), d)
        for (u, v), d in first.items()
        if u != v and str(d.get("oneway")).lower() in ("yes", "true", "1", "-1")
    ]
    assert len(oneway) > 100
    mirrored = 0
    for (u, v), d in oneway:
        r = first.get((v, u))
        if r is None:
            continue
        if list(r["geometry"].coords) == list(d["geometry"].coords)[::-1]:
            mirrored += 1
    assert mirrored == 0, f"{mirrored}/{len(oneway)} one-way edges have a mirrored reverse"


def test_edge_geometry_runs_from_u_to_v(graph):
    bad = 0
    for u, v, _k, d in graph.edges(keys=True, data=True):
        c = list(d["geometry"].coords)
        du = (c[0][0] - graph.nodes[u]["x"]) ** 2 + (c[0][1] - graph.nodes[u]["y"]) ** 2
        dv = (c[0][0] - graph.nodes[v]["x"]) ** 2 + (c[0][1] - graph.nodes[v]["y"]) ** 2
        if dv < du:
            bad += 1
    assert bad == 0, f"{bad} edges have geometry stored v->u"


def test_reverse_edges_have_mirrored_gain(graph):
    """gain(u->v) must equal loss(v->u) for two-way roads."""
    data = {}
    for u, v, k, d in graph.edges(keys=True, data=True):
        if k == 0:
            data[(u, v)] = d
    checked = mismatched = 0
    for (u, v), d in data.items():
        r = data.get((v, u))
        if r is None:
            continue
        checked += 1
        if abs(d["gain_m"] - r["loss_m"]) > 0.5:
            mismatched += 1
    assert checked > 1000
    assert mismatched < 0.01 * checked, f"{mismatched}/{checked} reverse pairs disagree on gain"


def test_short_banned_connectors_are_crossings_not_bans(graph):
    """Few-metre stubs of a banned road between cross streets model an intersection."""
    connectors = [d for _u, _v, _k, d in graph.edges(keys=True, data=True) if d.get("crossing_of")]
    assert connectors, "expected some intersection connectors on banned roads"
    for d in connectors:
        assert d["length_m"] < 30
        assert d["ban_mult"] == 1.0 and d["ban_ids"] == []
    for _u, _v, _k, d in graph.edges(keys=True, data=True):
        if d["ban_ids"]:
            assert d["length_m"] >= 30
