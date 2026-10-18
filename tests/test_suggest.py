"""Car-free tap-in suggestions (carfree.trail_options) and the trail-seeking loop generator on
synthetic graphs (no built data needed)."""

import pytest
from conftest import build_graph, make_grid_graph

from quietloops.carfree import load_carfree_config, trail_options
from quietloops.config import MILE_M
from quietloops.graph import Prefs
from quietloops.loops import LoopRequest, _reserve_carfree_slot, generate
from quietloops.routing import Route, build_route, prune_spurs


@pytest.fixture(scope="module")
def cfg(settings):
    return load_carfree_config(settings.root)


ROAD = [(0.0, 0.0), (500.0, 0.0), (1000.0, 0.0), (1500.0, 0.0), (2000.0, 0.0)]


def _line(extra_nodes=None, extra_edges=None, busy=True):
    """Road R0..R4 (ids 1..5) west to east; R1-R2 is a busy LTS 3 street when busy."""
    nodes = {i + 1: xy for i, xy in enumerate(ROAD)}
    nodes.update(extra_nodes or {})
    edges = [
        {"u": 1, "v": 2, "name": "Quiet A"},
        {"u": 2, "v": 3, "name": "Busy Street", "lts": 3 if busy else 1},
        {"u": 3, "v": 4, "name": "Quiet B"},
        {"u": 4, "v": 5, "name": "Quiet C"},
    ]
    return nodes, edges + list(extra_edges or [])


def _route(rg, ids):
    edges = [
        rg.pair_index[(rg.node_index[a], rg.node_index[b])]
        for a, b in zip(ids, ids[1:], strict=False)
    ]
    return build_route(rg, edges, Prefs())


PARALLEL = (
    {11: (500.0, 100.0), 13: (1500.0, 100.0)},
    [
        {"u": 2, "v": 11, "name": "Link 1"},
        {"u": 4, "v": 13, "name": "Link 3"},
        {"u": 11, "v": 13, "highway": "cycleway", "surface": "asphalt", "name": "River Path"},
    ],
)


@pytest.fixture(scope="module")
def parallel(settings, cfg):
    nodes, edges = _line(*PARALLEL)
    return build_graph(settings, nodes, edges, home=1, cfg=cfg)


def test_through_variant_numbers(parallel):
    rg = parallel
    route = _route(rg, [1, 2, 3, 4, 5])
    res = trail_options(rg, route, Prefs(carfree=0.5))
    through = [o for o in res["options"] if o["kind"] == "through"]
    assert through, res
    o = through[0]
    assert o["trail"] == "River Path" and o["cls"] == 1 and o["label"] == "bike path"
    # R1 -> P1 -> P3 -> R3 (100 + 1000 + 100 m) replaces R1 -> R2 -> R3 (1000 m)
    assert o["added_mi"] == pytest.approx(200 / MILE_M, abs=0.01)
    assert o["carfree_gain_mi"] == pytest.approx(1000 / MILE_M, abs=0.01)
    assert o["lts34_removed_mi"] == pytest.approx(500 / MILE_M, abs=0.01)
    assert o["replaced_road"] == "Busy Street"
    assert o["at_mi"] == pytest.approx(500 / MILE_M, abs=0.01)
    assert "skips 0.3 mi of busy road (LTS 3-4) on Busy Street" in o["text"]
    assert "all car-free" not in o["text"]
    assert o["path"][0] == 1 and o["path"][-1] == 5 and 11 in o["path"] and 13 in o["path"]
    assert o["preview"] and o["tap"]


def test_windows_never_skip_a_protected_via(parallel):
    rg = parallel
    route = _route(rg, [1, 2, 3, 4, 5])
    res = trail_options(rg, route, Prefs(carfree=0.5), protect_nodes={rg.node_index[3]})
    for o in res["options"]:
        assert 3 in o["path"], o["text"]


def test_route_with_match_gaps_gets_the_v1_note(parallel):
    rg = parallel
    route = _route(rg, [1, 2, 3, 4, 5])
    route.extra["piece_starts"] = [2]
    res = trail_options(rg, route, Prefs())
    assert res == {
        "options": [],
        "nearest": None,
        "note": "needs a track fully on the mapped roads",
    }


@pytest.fixture(scope="module")
def dead_end(settings, cfg):
    nodes, edges = _line(
        {21: (1000.0, 700.0)},
        [{"u": 3, "v": 21, "highway": "cycleway", "surface": "asphalt", "name": "Spur Trail"}],
        busy=False,
    )
    return build_graph(settings, nodes, edges, home=1, cfg=cfg)


def test_dead_end_trail_gives_an_out_and_back_with_a_u_turn(dead_end):
    rg = dead_end
    route = _route(rg, [1, 2, 3, 4, 5])
    res = trail_options(rg, route, Prefs(carfree=0.5))
    oab = [o for o in res["options"] if o["kind"] == "out_and_back"]
    assert oab, res
    o = oab[0]
    assert o["path"] == [1, 2, 3, 21, 3, 4, 5]
    assert o["turnaround"] == pytest.approx(
        [float(rg.lat[rg.node_index[21]]), float(rg.lon[rg.node_index[21]])], abs=1e-5
    )
    assert o["carfree_gain_mi"] == pytest.approx(1400 / MILE_M, abs=0.01)
    assert "(out and back on the trail)" in o["text"] and "is right here" in o["text"]
    # the applied variant keeps the spur and its turn list has the turnaround
    idx = [rg.node_index[n] for n in o["path"]]
    edges = [rg._best[(a, b)] for a, b in zip(idx, idx[1:], strict=False)]
    applied = build_route(rg, edges, Prefs())
    assert any(t["type"] == "u-turn" for t in applied.turns)


def test_pruning_an_out_and_back_without_its_turnaround_deletes_it(dead_end):
    """Regression guard: prune_spurs must be told about the turnaround F."""
    rg = dead_end
    idx = [rg.node_index[n] for n in [1, 2, 3, 21, 3, 4, 5]]
    edges = [rg._best[(a, b)] for a, b in zip(idx, idx[1:], strict=False)]
    assert len(prune_spurs(rg, edges)) == 4  # spur gone
    assert prune_spurs(rg, edges, protect={rg.node_index[21]}) == edges


def test_no_variant_adds_a_banned_closed_or_woods_edge(settings, cfg):
    nodes, edges = _line(
        {11: (500.0, 100.0), 13: (1500.0, 100.0), 14: (1000.0, 100.0)},
        [
            {"u": 2, "v": 11, "name": "Link 1"},
            {"u": 4, "v": 13, "name": "Link 3"},
            {"u": 11, "v": 14, "highway": "cycleway", "surface": "asphalt", "name": "Path W"},
            {
                "u": 14,
                "v": 13,
                "highway": "path",
                "access": "permit",
                "surface": "asphalt",
                "name": "Permit Bit",
            },
            {"u": 3, "v": 14, "highway": "path", "surface": "dirt", "name": "Woods Bit"},
            {"u": 11, "v": 13, "name": "Banned Lane", "banned": True, "via": [(1000.0, 150.0)]},
        ],
    )
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 3, 4, 5])
    res = trail_options(rg, route, Prefs(carfree=1.0))
    orig = set(route.extra["eids"])
    for o in res["options"]:
        idx = [rg.node_index[n] for n in o["path"]]
        for a, b in zip(idx, idx[1:], strict=False):
            e = rg._best[(a, b)]
            if str(rg.eid[e]) in orig:
                continue
            assert not rg.banned[e] and not rg.closed[e] and rg.cf_cls[e] != -1, o["text"]


def test_big_shortcuts_are_rejected(settings, cfg):
    """A trail that cuts most of the route off is not a car-free 'version' of it."""
    nodes = {
        1: (0.0, 0.0),
        2: (500.0, 0.0),
        3: (500.0, 1500.0),
        4: (1500.0, 1500.0),
        5: (1500.0, 0.0),
        6: (2000.0, 0.0),
    }
    edges = [
        {"u": 1, "v": 2},
        {"u": 2, "v": 3},
        {"u": 3, "v": 4},
        {"u": 4, "v": 5},
        {"u": 5, "v": 6},
        {"u": 2, "v": 5, "highway": "cycleway", "surface": "asphalt", "name": "Cutoff Path"},
    ]
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 3, 4, 5, 6])
    res = trail_options(rg, route, Prefs(carfree=1.0))
    for o in res["options"]:
        assert o["added_mi"] >= -0.15 * route.distance_mi - 1e-6, o


def test_variant_that_adds_net_lts4_is_rejected(settings, cfg):
    nodes, edges = _line(
        {11: (500.0, 600.0), 13: (1500.0, 600.0)},
        [
            {"u": 2, "v": 11, "name": "Fast Road", "lts": 4},
            {"u": 4, "v": 13, "name": "Fast Road", "lts": 4},
            {"u": 11, "v": 13, "highway": "cycleway", "surface": "asphalt", "name": "Far Path"},
        ],
        busy=False,
    )
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 3, 4, 5])
    res = trail_options(rg, route, Prefs(carfree=1.0))
    assert res["options"] == []
    near = res["nearest"]
    assert near["trail"] == "Far Path" and near["via_road"] == "Fast Road"
    assert near["lts34_mi"] == pytest.approx(600 / MILE_M, abs=0.01)


def test_dedupe_keeps_one_per_network_and_kind(settings, cfg):
    """The route passes the same trail twice (two windows): one option per kind."""
    nodes = {i + 1: xy for i, xy in enumerate(ROAD)}
    nodes.update(
        {
            6: (4000.0, 0.0),
            7: (4000.0, 200.0),
            8: (2000.0, 200.0),
            9: (1500.0, 200.0),
            10: (500.0, 200.0),
            15: (0.0, 200.0),
            11: (500.0, 100.0),
            13: (1500.0, 100.0),
        }
    )
    edges = [
        {"u": 1, "v": 2},
        {"u": 2, "v": 3, "lts": 3, "name": "Busy South"},
        {"u": 3, "v": 4},
        {"u": 4, "v": 5},
        {"u": 5, "v": 6},
        {"u": 6, "v": 7},
        {"u": 7, "v": 8},
        {"u": 8, "v": 9},
        {"u": 9, "v": 10, "lts": 3, "name": "Busy North"},
        {"u": 10, "v": 15},
        {"u": 15, "v": 1},
        {"u": 2, "v": 11},
        {"u": 4, "v": 13},
        {"u": 10, "v": 11},
        {"u": 9, "v": 13},
        {"u": 11, "v": 13, "highway": "cycleway", "surface": "asphalt", "name": "Middle Path"},
    ]
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 1])
    res = trail_options(rg, route, Prefs(carfree=1.0))
    kinds = [(o["trail"], o["kind"]) for o in res["options"]]
    assert kinds and len(kinds) == len(set(kinds)), kinds


def test_empty_state_nearest_uses_network_distance(settings, cfg):
    nodes, edges = _line(
        {31: (2000.0, 1500.0), 32: (1000.0, 1500.0), 33: (0.0, 1500.0)},
        [
            {"u": 5, "v": 31, "name": "North Road"},
            {"u": 31, "v": 32, "highway": "cycleway", "surface": "asphalt", "name": "Hill Path"},
            {"u": 32, "v": 33, "highway": "cycleway", "surface": "asphalt", "name": "Hill Path"},
        ],
        busy=False,
    )
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 3])  # ends 1.8 km straight-line from the path, 2.5 km by road
    res = trail_options(rg, route, Prefs())
    assert res["options"] == []
    near = res["nearest"]
    assert near["trail"] == "Hill Path"
    assert near["by_road_mi"] == pytest.approx(2500 / MILE_M, abs=0.01)
    assert "mi away by quiet roads" in near["text"]


# ---------------------------------------------------------------- generator
@pytest.fixture(scope="module")
def grid(settings, cfg):
    return make_grid_graph(settings, carfree_path={}, cfg=cfg)


def test_seek_out_uses_the_path_and_off_does_not(grid):
    rg = grid
    off = generate(rg, LoopRequest(distance_mi=5.5, n=5), Prefs(carfree=0.0))
    assert all(c["carfree_miles"] == 0 for c in off)
    seek = generate(rg, LoopRequest(distance_mi=5.5, n=5), Prefs(carfree=1.0))
    best = max(seek, key=lambda c: c["carfree_miles"])
    assert best["carfree_miles"] > 1.0
    # the trail candidate is a normal candidate: inside +-10 % of the target
    assert abs(best["distance_mi"] - 5.5) <= 0.55
    assert "Test Rail Trail" in best["name"] or any("car-free" in r for r in best["reasons"])


@pytest.mark.parametrize(
    "path",
    [
        {"highway": "path", "surface": None, "name": "Woods Trail"},
        {"highway": "path", "access": "permit"},
    ],
)
def test_woods_or_closed_path_is_never_used(settings, cfg, path):
    # control: the same straight path as a paved cycleway is ridden
    rg = make_grid_graph(settings, carfree_path={}, cfg=cfg, zigzag=False)
    cands = generate(rg, LoopRequest(distance_mi=5.5, n=5), Prefs(carfree=1.0))
    assert any(c["carfree_miles"] > 1.0 for c in cands)
    rg = make_grid_graph(settings, carfree_path=path, cfg=cfg, zigzag=False)
    for c in generate(rg, LoopRequest(distance_mi=5.5, n=5), Prefs(carfree=1.0)):
        assert c["excluded_trail_miles"] == 0 and c["closed_miles"] == 0, c["name"]


def _cand(score, dist_mi, cf_mi):
    r = Route(edges=[], nodes=[], distance_m=dist_mi * MILE_M)
    r.extra.update({"carfree_miles": cf_mi, "carfree_unverified_miles": 0.0})
    return (score, [], r, {"bearing": 0.0})


def test_reserved_slot_brings_in_a_carfree_loop():
    lc = {"reserve_slot": {"min_pref": 1.0, "min_carfree_mi": 0.25}}
    chosen = [_cand(1.0, 10, 0.0), _cand(2.0, 10, 0.0), _cand(3.0, 10, 0.0)]
    trail = _cand(9.0, 10.5, 1.2)
    pool = chosen + [trail, _cand(8.0, 14.0, 3.0)]  # the 14-mile one is outside +-10 %
    out = _reserve_carfree_slot(chosen, pool, 10 * MILE_M, 1.0, lc)
    assert out[-1] is trail and out[:2] == chosen[:2]
    assert _reserve_carfree_slot(chosen, pool, 10 * MILE_M, 0.5, lc) == chosen  # Prefer only
