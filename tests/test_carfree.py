"""Car-free classification (tag table, agency conflation, graph rules), routing weights,
violations and the closed / woods / car-free "What to expect" notes. Offline: synthetic
graphs and in-memory layer data only."""

import copy

import numpy as np
import pytest
from conftest import build_graph, feature_m

from quietloops.carfree import classify_graph, classify_tags, load_carfree_config
from quietloops.explain import explain_route
from quietloops.graph import Prefs
from quietloops.routing import build_route


@pytest.fixture(scope="module")
def cfg(settings):
    return load_carfree_config(settings.root)


def cls_of(tags, cfg, **kw):
    return classify_tags(tags, cfg, **kw)


# ---------------------------------------------------------------- tag table
@pytest.mark.parametrize(
    ("tags", "kw", "expected"),
    [
        ({"highway": "cycleway"}, {}, 1),
        (
            {
                "highway": "path",
                "bicycle": "designated",
                "foot": "designated",
                "surface": "asphalt",
            },
            {},
            2,
        ),
        # JORBA networks: bicycle=designated on dirt singletrack with no surface tag
        ({"highway": "path", "bicycle": "designated", "foot": "designated"}, {}, -1),
        (
            {
                "highway": "path",
                "bicycle": "designated",
                "foot": "designated",
                "name": "Old Line Rail Trail",
            },
            {},
            2,
        ),
        (
            {"highway": "path", "bicycle": "designated", "foot": "designated"},
            {"route_networks": ["lcn"]},
            2,
        ),
        # the must-fix: an untagged woods path is not everyday
        ({"highway": "path"}, {}, -1),
        ({"highway": "path", "surface": "dirt"}, {}, -1),
        ({"highway": "path", "surface": "asphalt", "mtb_scale": "1"}, {}, -1),
        ({"highway": "path", "surface": "asphalt", "mtb_scale_imba": "0"}, {}, -1),
        ({"highway": "path", "surface": "asphalt", "sac_scale": "hiking"}, {}, -1),
        ({"highway": "path", "surface": "asphalt", "informal": "yes"}, {}, -1),
        ({"highway": "path", "surface": "asphalt", "smoothness": "bad"}, {}, -1),
        ({"highway": "track", "surface": "gravel", "tracktype": "grade4"}, {}, -1),
        ({"highway": "path", "surface": "asphalt", "operator": "JORBA"}, {}, -1),
        # a name never rescues a rough surface
        ({"highway": "path", "surface": "dirt", "name": "Pequannock Greenway"}, {}, -1),
        ({"highway": "footway", "bicycle": "yes", "surface": "asphalt"}, {}, 2),
        ({"highway": "footway", "footway": "sidewalk", "bicycle": "yes"}, {}, 0),
        ({"highway": "track", "tracktype": "grade2"}, {}, 3),
        (
            {"highway": "service", "motor_vehicle": "no", "bicycle": "yes", "surface": "asphalt"},
            {},
            3,
        ),
        ({"highway": "path", "access": "permit", "surface": "asphalt"}, {}, -2),
        ({"highway": "residential"}, {}, 0),
    ],
)
def test_classifier_table(tags, kw, expected, cfg):
    assert cls_of(tags, cfg, **kw).cls == expected


def test_firm_path_without_bike_tag_is_unverified(cfg):
    e = cls_of({"highway": "path", "surface": "gravel"}, cfg)
    assert e.cls == 3 and e.unverified
    assert not cls_of({"highway": "cycleway"}, cfg).unverified
    assert not cls_of({"highway": "path", "bicycle": "yes", "surface": "gravel"}, cfg).unverified


def test_agency_surface_fills_a_missing_osm_surface(cfg):
    # stone dust (packed): car-free, and marked unpaved for avoid-unpaved
    e = cls_of(
        {"highway": "path", "bicycle": "yes"},
        cfg,
        agency={"bike_use": "yes", "surface": "StoneDust", "source": "mcpc"},
    )
    assert (e.cls, e.surface, e.surface_src) == (2, "packed", "agency")
    # PorousPavement is listed as paved in config/carfree.yaml (DECISIONS.md 58)
    e = cls_of(
        {"highway": "path", "bicycle": "yes"},
        cfg,
        agency={"bike_use": "yes", "surface": "PorousPavement", "source": "mcpc"},
    )
    assert (e.cls, e.surface) == (2, "paved")
    # OSM wins over the agency surface
    e = cls_of(
        {"highway": "path", "bicycle": "yes", "surface": "asphalt"},
        cfg,
        agency={"bike_use": "yes", "surface": "Dirt", "source": "mcpc"},
    )
    assert (e.cls, e.surface_src) == (2, "osm")
    # agency "yes" alone is not everyday evidence without a surface
    e = cls_of({"highway": "path"}, cfg, agency={"bike_use": "yes", "source": "njsp"})
    assert e.cls == -1


def test_yaml_yes_no_are_strings(cfg):
    """YAML 1.1 reads bare yes / no as booleans; the config loader turns them back."""
    assert "yes" in cfg["bike_legal"]
    assert cfg["closed"]["agency_bike_use"][0] == "no"
    assert "no" in cfg["exclude"]["trail_visibility"]


def test_agency_mtb_only_is_excluded(cfg):
    e = cls_of(
        {"highway": "path", "surface": "gravel"},
        cfg,
        agency={"bike_use": "unverified", "mtb": "yes", "source": "njdep"},
    )
    assert (e.cls, e.reason) == (-1, "agency_mtb_only")


def test_overrides(settings, cfg):
    c2 = copy.deepcopy(cfg)
    c2["overrides"] = [{"match": {"name": "Secret Path"}, "cls": 2, "reason": "rider says ok"}]
    e = classify_tags({"highway": "path", "name": "Secret Path"}, c2, override=c2["overrides"][0])
    assert (e.cls, e.reason) == (2, "rider says ok")
    # an override never reopens a trail closed to bikes
    e = classify_tags(
        {"highway": "path", "access": "permit", "name": "Secret Path"},
        c2,
        override=c2["overrides"][0],
    )
    assert e.cls == -2


# ---------------------------------------------------------------- graph rules
def _two_roads_and_a_path(path_len: float, path: dict, settings, cfg, fc=None):
    """Road 1-2 (east-west), road 3-4 north of it; a path 2-3 of path_len metres."""
    nodes = {1: (-400.0, 0.0), 2: (0.0, 0.0), 3: (0.0, path_len), 4: (-400.0, path_len)}
    edges = [
        {"u": 1, "v": 2, "name": "South Road"},
        {"u": 3, "v": 4, "name": "North Road"},
        {"u": 1, "v": 4, "name": "West Road"},
        {"u": 2, "v": 3, "highway": "path", "name": "Woods Path", **path},
    ]
    return build_graph(settings, nodes, edges, home=1, layers_fc=fc, cfg=cfg)


def _cls(rg, name):
    return {int(rg.cf_cls[i]) for i in range(rg.n_edges) if rg.edge_data(i).get("name") == name}


def test_short_woods_link_between_roads_is_a_connector(settings, cfg):
    rg = _two_roads_and_a_path(40, {"surface": "dirt"}, settings, cfg)
    assert _cls(rg, "Woods Path") == {0}
    rg = _two_roads_and_a_path(200, {"surface": "dirt"}, settings, cfg)
    assert _cls(rg, "Woods Path") == {-1}


def _fc(*feats):
    return {"type": "FeatureCollection", "features": list(feats), "quietloops": {"sources": {}}}


def test_agency_no_closes_a_path(settings, cfg):
    fc = _fc(feature_m(settings, [(0, -10), (0, 410)], bike_use="no", park="Test Forest"))
    rg = _two_roads_and_a_path(400, {"surface": "asphalt", "bicycle": "yes"}, settings, cfg, fc)
    assert _cls(rg, "Woods Path") == {-2}
    i = next(i for i in range(rg.n_edges) if rg.edge_data(i).get("name") == "Woods Path")
    assert rg.closed[i] and rg.banned[i]
    assert rg.closed_reason[i] == "Test Forest: no bikes"


def test_agency_feature_covering_40_percent_is_not_applied(settings, cfg):
    fc = _fc(feature_m(settings, [(0, 0), (0, 160)], bike_use="no"))
    rg = _two_roads_and_a_path(400, {"surface": "asphalt", "bicycle": "yes"}, settings, cfg, fc)
    assert _cls(rg, "Woods Path") == {2}


def test_agency_no_never_closes_a_road(settings, cfg):
    fc = _fc(feature_m(settings, [(-410, 0), (10, 0)], bike_use="no"))
    rg = _two_roads_and_a_path(400, {"surface": "asphalt", "bicycle": "yes"}, settings, cfg, fc)
    assert _cls(rg, "South Road") == {0}


def test_restricted_beats_yes(settings, cfg):
    fc = _fc(
        feature_m(settings, [(0, -10), (0, 410)], bike_use="yes"),
        feature_m(settings, [(0, -10), (0, 410)], bike_use="restricted", park="Watershed"),
    )
    rg = _two_roads_and_a_path(400, {"surface": "asphalt", "bicycle": "yes"}, settings, cfg, fc)
    assert _cls(rg, "Woods Path") == {-2}


def test_pieces_of_one_agency_trail_count_together(settings, cfg):
    """Agency data splits a trail into short pieces; together they cover the edge."""
    fc = _fc(
        feature_m(settings, [(0, -10), (0, 140)], bike_use="no"),
        feature_m(settings, [(0, 140), (0, 280)], bike_use="no"),
        feature_m(settings, [(0, 280), (0, 410)], bike_use="no"),
    )
    rg = _two_roads_and_a_path(400, {"surface": "asphalt", "bicycle": "yes"}, settings, cfg, fc)
    assert _cls(rg, "Woods Path") == {-2}


def test_designated_cycleway_on_a_bike_route_yields(settings, cfg):
    cyc = {"highway": "cycleway", "bicycle": "designated", "surface": "asphalt"}
    no = feature_m(settings, [(0, -10), (0, 410)], bike_use="no", source="mcpc")
    lcn = feature_m(
        settings,
        [(0, -10), (0, 410)],
        source="osm_routes",
        kind="designated_route",
        route_tag="bicycle",
        network="lcn",
    )
    rg = _two_roads_and_a_path(400, cyc, settings, cfg, _fc(no, lcn))
    assert _cls(rg, "Woods Path") == {1}
    rg = _two_roads_and_a_path(400, cyc, settings, cfg, _fc(no))
    assert _cls(rg, "Woods Path") == {-2}


@pytest.mark.parametrize(("road_lts", "cls", "side"), [(2, 3, True), (3, 3, True), (1, 1, False)])
def test_sidepath_is_demoted_and_flagged(settings, cfg, road_lts, cls, side):
    """A path 15 m beside a road with traffic is a sidepath (class 3, flagged); beside a
    quiet LTS 1 street (a rail-trail next to a residential lane) it stays a bike path."""
    nodes = {1: (0.0, 0.0), 2: (600.0, 0.0), 3: (0.0, 15.0), 4: (600.0, 15.0)}
    edges = [
        {"u": 1, "v": 2, "name": "Main Road", "lts": road_lts},
        {"u": 1, "v": 3, "name": "Link A"},
        {"u": 2, "v": 4, "name": "Link B"},
        {"u": 3, "v": 4, "highway": "cycleway", "surface": "asphalt", "name": "Side Path"},
    ]
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    i = next(i for i in range(rg.n_edges) if rg.edge_data(i).get("name") == "Side Path")
    assert (int(rg.cf_cls[i]), bool(rg.cf_sidepath[i])) == (cls, side)


def test_component_without_road_access_is_not_indexed(settings, cfg):
    """A cycleway reached only over woods trails (Jungle Habitat) is not suggested."""
    nodes = {1: (0.0, 0.0), 2: (500.0, 0.0), 3: (500.0, 300.0), 4: (500.0, 1300.0)}
    edges = [
        {"u": 1, "v": 2, "name": "Road"},
        {"u": 2, "v": 3, "highway": "path", "surface": "dirt", "name": "Woods"},
        {"u": 3, "v": 4, "highway": "cycleway", "surface": "asphalt", "name": "Island Path"},
    ]
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    island = {rg.node_index[3], rg.node_index[4]}
    for c in rg.cf_components:
        assert not island & set(c.nodes.tolist())
    assert not island & set(rg.cf_tree_nodes.tolist())


def test_classify_graph_without_layers_uses_osm_only(settings, cfg, caplog):
    rg = _two_roads_and_a_path(400, {"surface": "asphalt", "bicycle": "yes"}, settings, cfg)
    with caplog.at_level("WARNING"):
        out = classify_graph(rg.G, settings, None, cfg)
    assert any(e.cls == 2 for e in out.values())
    assert "OSM tags only" in caplog.text


# ---------------------------------------------------------------- weights
@pytest.fixture(scope="module")
def mixed(settings, cfg):
    """A road loop with one edge of every car-free kind."""
    nodes = {i: (300.0 * i, 0.0) for i in range(1, 9)}
    nodes.update({100 + i: (300.0 * i, 400.0) for i in range(1, 9)})
    edges = [{"u": 100 + i, "v": 101 + i, "name": f"North {i}"} for i in range(1, 8)]
    edges += [{"u": i, "v": 100 + i, "name": f"Cross {i}"} for i in range(1, 9)]
    kinds = [
        {"highway": "cycleway", "surface": "asphalt", "name": "Bike Path"},  # 1
        {"highway": "path", "surface": "gravel", "bicycle": "yes", "name": "Gravel Path"},  # 2
        {"highway": "path", "surface": "gravel", "name": "Unverified Path"},  # 3 unverified
        {"highway": "path", "surface": "dirt", "name": "Woods Path"},  # -1
        {"highway": "path", "access": "permit", "surface": "asphalt", "name": "Permit Path"},
        {"highway": "cycleway", "surface": "asphalt", "name": "Banned Path", "banned": True},
        {"highway": "cycleway", "surface": "asphalt", "name": "My Banned Path"},
    ]
    for i, k in enumerate(kinds, start=1):
        edges.append({"u": i, "v": i + 1, **k})
    return build_graph(settings, nodes, edges, home=1, cfg=cfg)


def _idx(rg, name):
    return [i for i in range(rg.n_edges) if rg.edge_data(i).get("name") == name]


def test_carfree_zero_only_adds_the_woods_penalty(settings, cfg, mixed):
    c1 = copy.deepcopy(cfg)
    c1["routing"]["excluded_mult"] = 1.0
    plain = build_graph(settings, _nodes_of(mixed), _edges_of(mixed), home=1, cfg=c1)
    w, w0 = mixed.weights(Prefs()), plain.weights(Prefs())
    pos = {k: i for i, k in enumerate(plain.edge_keys)}
    ratio = w / w0[[pos[k] for k in mixed.edge_keys]]
    woods = mixed.cf_cls == -1
    assert np.allclose(ratio[woods], 10.0)
    assert np.allclose(ratio[~woods], 1.0)


def _nodes_of(rg):
    from pyproj import Transformer

    to_m = Transformer.from_crs("EPSG:4326", "EPSG:32618", always_xy=True)
    hx, hy = to_m.transform(rg.settings.home_lon, rg.settings.home_lat)
    out = {}
    for n, d in rg.G.nodes(data=True):
        x, y = to_m.transform(d["x"], d["y"])
        out[n] = (x - hx, y - hy)
    return out


def _edges_of(rg):
    keys = "highway surface name bicycle access banned".split()
    seen, out = set(), []
    for u, v, d in rg.G.edges(data=True):
        if d["eid"] in seen:
            continue
        seen.add(d["eid"])
        spec = {"u": u, "v": v}
        for k in keys:
            if k == "banned":
                spec["banned"] = bool(d["ban_ids"])
            elif d.get(k) is not None:
                spec[k] = d[k]
        out.append(spec)
    return out


def test_closed_edge_is_banned_and_costs_x1000(mixed):
    (i, *_r) = _idx(mixed, "Permit Path")
    assert mixed.cf_cls[i] == -2 and mixed.banned[i]
    assert mixed.base[i] == pytest.approx(mixed.length[i] * mixed.lts_mult[i] * 1000.0)


def test_discount_rules(mixed):
    rg = mixed
    me = str(rg.eid[_idx(rg, "My Banned Path")[0]])
    p0, p1 = Prefs(banned_eids={me}), Prefs(carfree=1.0, banned_eids={me})
    r = rg.weights(p1) / rg.weights(p0)
    bike, grav = _idx(rg, "Bike Path"), _idx(rg, "Gravel Path")
    assert np.allclose(r[bike], 0.5)
    # packed + carfree: the unpaved surcharge and LTS bump are undone, then x0.6
    g = grav[0]
    assert r[g] == pytest.approx(rg.cf_base[g] / rg.base[g] * 0.6)
    for name in ("Unverified Path", "Woods Path", "Permit Path", "Banned Path", "My Banned Path"):
        assert np.allclose(r[_idx(rg, name)], 1.0), name
    # Prefer (0.5) is half way: 1 - 0.5 * (1 - 0.5)
    rp = rg.weights(Prefs(carfree=0.5)) / rg.weights(Prefs())
    assert np.allclose(rp[bike], 0.75)


def test_avoid_unpaved_keeps_x4_on_packed_carfree(mixed):
    rg = mixed
    g = _idx(rg, "Gravel Path")[0]
    a = rg.weights(Prefs(carfree=1.0, avoid_unpaved=True))[g]
    b = rg.weights(Prefs(avoid_unpaved=True))[g]
    assert a / b == pytest.approx(0.6)  # discounted, but the x4 surcharge stays
    assert b / rg.weights(Prefs())[g] == pytest.approx(4.0)


def test_preferred_and_carfree_take_the_min(mixed):
    rg = mixed
    i = _idx(rg, "Bike Path")[0]
    eid = str(rg.eid[i])
    w = rg.weights(Prefs(carfree=1.0, preferred_eids={eid}))[i]
    assert w / rg.weights(Prefs())[i] == pytest.approx(min(0.6, 0.5))
    w = rg.weights(Prefs(carfree=0.2, preferred_eids={eid}))[i]
    assert w / rg.weights(Prefs())[i] == pytest.approx(0.6)


def test_discount_floor(settings, cfg, mixed):
    c2 = copy.deepcopy(cfg)
    c2["routing"]["discount"] = {1: 0.1, 2: 0.1, 3: 0.1}
    rg = build_graph(settings, _nodes_of(mixed), _edges_of(mixed), home=1, cfg=c2)
    r = rg.weights(Prefs(carfree=1.0)) / rg.weights(Prefs())
    assert r[_idx(rg, "Bike Path")].min() == pytest.approx(0.5)


def test_good_vias_skip_woods_only_nodes(settings, cfg):
    """A node whose quiet degree comes only from woods trails is never a via-point."""
    from conftest import make_grid_graph

    def star(path):
        nodes = {8000: (1200.0, 1200.0)}
        nodes.update(
            {
                8001 + i: (1200.0 + dx, 1200.0 + dy)
                for i, (dx, dy) in enumerate([(300, 0), (0, 300), (300, 300)])
            }
        )
        edges = [{"u": 202, "v": 8000, "name": "Spur"}]
        edges += [{"u": 8000, "v": 8001 + i, "name": f"W{i}", **path} for i in range(3)]
        return make_grid_graph(settings, n=5, extra_nodes=nodes, extra_edges=edges, cfg=cfg)

    woods = star({"highway": "path", "surface": "dirt"})
    assert len(woods.good_idx) >= 10  # not the all-nodes fallback
    assert woods.node_index[8000] not in set(woods.good_idx.tolist())
    paved = star({"highway": "cycleway", "surface": "asphalt"})
    assert paved.node_index[8000] in set(paved.good_idx.tolist())


def test_closed_violation_and_explain_wording(settings, cfg):
    fc = _fc(feature_m(settings, [(0, -10), (0, 410)], bike_use="no", park="Test Forest"))
    rg = _two_roads_and_a_path(400, {"surface": "asphalt", "bicycle": "yes"}, settings, cfg, fc)
    path = [rg.pair_index[(rg.node_index[2], rg.node_index[3])]]
    r = build_route(rg, path, Prefs())
    assert r.violations == [
        {"ban": "no_bikes", "reason": "Test Forest: no bikes", "road": "Woods Path", "miles": 0.25}
    ]
    assert r.extra["closed_miles"] == pytest.approx(0.249, abs=0.002)
    assert r.banned_miles == pytest.approx(r.extra["closed_miles"], abs=0.002)
    ex = explain_route(rg, r, Prefs())
    kinds = [n["kind"] for n in ex["notes"]]
    assert "closed" in kinds and "banned" not in kinds
    note = next(n for n in ex["notes"] if n["kind"] == "closed")
    assert "a trail closed to bikes: Woods Path (Test Forest: no bikes)" in note["text"]
    assert note["severity"] == "high"


def test_woods_and_carfree_notes_and_stats(settings, cfg):
    nodes = {1: (0.0, 0.0), 2: (500.0, 0.0), 3: (1000.0, 0.0), 4: (1500.0, 0.0)}
    nodes.update({11: (0.0, 300.0), 14: (1500.0, 300.0)})
    edges = [
        {"u": 1, "v": 2, "name": "Road"},
        {"u": 2, "v": 3, "highway": "cycleway", "surface": "asphalt", "name": "Test Rail Trail"},
        {"u": 3, "v": 4, "highway": "path", "surface": "dirt", "name": "Woods Trail"},
        {"u": 1, "v": 11},
        {"u": 11, "v": 14},
        {"u": 14, "v": 4},
    ]
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    path = [
        rg.pair_index[(rg.node_index[a], rg.node_index[b])] for a, b in ((1, 2), (2, 3), (3, 4))
    ]
    r = build_route(rg, path, Prefs())
    d = r.to_dict()
    assert d["carfree_miles"] == pytest.approx(500 / 1609.344, abs=0.002)
    assert d["carfree_by_class"]["1"] == pytest.approx(d["carfree_miles"], abs=0.001)
    assert d["excluded_trail_miles"] == pytest.approx(500 / 1609.344, abs=0.002)
    assert d["trails"][0]["name"] == "Test Rail Trail" and d["trails"][0]["cls"] == 1
    assert d["path"] == [1, 2, 3, 4]
    ex = explain_route(rg, r, Prefs())
    cf = next(n for n in ex["notes"] if n["kind"] == "carfree")
    assert "Test Rail Trail: bike path, no cars" in cf["text"]
    woods = next(n for n in ex["notes"] if n["kind"] == "woods")
    assert "Woods Trail, a woods trail" in woods["text"] and woods["severity"] == "medium"
    assert ex["summary"].endswith("· 0.3 mi car-free")
    assert [n["kind"] for n in ex["notes"]].index("woods") < [n["kind"] for n in ex["notes"]].index(
        "carfree"
    ) or cf["from_m"] < woods["from_m"]


# ---------------------------------------------------------------- review fixes (DECISIONS 66+)
def test_rough_agency_surface_beats_osm_gravel_off_corridors(cfg):
    dirt = {"bike_use": "yes", "surface": "Dirt", "source": "mcpc"}
    # a gravel-tagged park track that the county says is dirt (Yellow Trail, Tourne Park)
    e = cls_of({"highway": "track", "surface": "gravel", "tracktype": "grade2"}, cfg, agency=dirt)
    assert (e.cls, e.surface, e.surface_src) == (-1, "rough", "agency")
    # a rail-trail name or a cycleway vouches for the path: OSM stays
    e = cls_of({"highway": "path", "surface": "gravel", "name": "Old Rail Trail"}, cfg, agency=dirt)
    assert e.cls == 2 and e.surface == "packed"
    assert cls_of({"highway": "cycleway", "surface": "gravel"}, cfg, agency=dirt).cls == 1
    # OSM cobblestone (old unhewn park roads, White's Road) is rough
    paved = {"bike_use": "yes", "surface": "Paved", "source": "njsp"}
    assert cls_of({"highway": "track", "surface": "cobblestone"}, cfg, agency=paved).cls == -1


@pytest.mark.parametrize(("second_road", "indexed"), [(False, False), (True, True)])
def test_dead_end_firm_track_into_the_woods_is_not_indexed(settings, cfg, second_road, indexed):
    """A class-3 track with one road access whose far end only meets woods trails (Rye Cliff
    Road, Old Jungle Habitat Entrance) is not offered; with a road at both ends it is."""
    nodes = {1: (0.0, 0.0), 2: (500.0, 0.0), 3: (500.0, 800.0), 4: (900.0, 1200.0)}
    nodes[5] = (1500.0, 800.0)
    edges = [
        {"u": 1, "v": 2, "name": "Road"},
        {"u": 2, "v": 3, "highway": "track", "tracktype": "grade1", "name": "Park Track"},
        {"u": 3, "v": 4, "highway": "path", "surface": "dirt", "name": "Woods"},
    ]
    if second_road:
        edges.append({"u": 3, "v": 5, "name": "Far Road"})
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    i = next(i for i in range(rg.n_edges) if rg.edge_data(i).get("name") == "Park Track")
    assert rg.cf_cls[i] == 3
    comp = rg.cf_components[int(rg.cf_comp_of_node[rg.eu[i]])]
    assert comp.indexed is indexed
    assert (rg.node_index[3] in set(rg.cf_tree_nodes.tolist())) is indexed
