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


# ---------------------------------------------------------------- review fixes (DECISIONS 66+)
def _on_path(rg, o, latlon):
    nodes = {
        (round(float(rg.lat[rg.node_index[n]]), 6), round(float(rg.lon[rg.node_index[n]]), 6))
        for n in o["path"]
    }
    return tuple(latlon) in nodes


def test_tap_entry_and_turnaround_lie_on_the_option_path(parallel, dead_end):
    for rg in (parallel, dead_end):
        route = _route(rg, [1, 2, 3, 4, 5])
        opts = trail_options(rg, route, Prefs(carfree=0.5))["options"]
        assert opts
        for o in opts:
            assert _on_path(rg, o, o["tap"]) and _on_path(rg, o, o["entry"]), o["text"]
            if o["turnaround"]:
                assert _on_path(rg, o, o["turnaround"]), o["text"]


def test_tap_is_where_the_variant_leaves_the_route_and_entry_is_recomputed(settings, cfg):
    """The route already rides the first stretch of the trail; the option's marker is where
    the variant leaves the route, its entry is on the trail, and 'near' is measured on the
    variant (never a fallback 'right here' for a node the variant does not visit)."""
    nodes = {i + 1: xy for i, xy in enumerate(ROAD)}
    nodes.update({21: (1000.0, 300.0), 22: (1000.0, 1300.0), 23: (500.0, 300.0)})
    edges = [
        {"u": 1, "v": 2},
        {"u": 2, "v": 3},
        {"u": 3, "v": 4},
        {"u": 4, "v": 5},
        {"u": 2, "v": 23},
        {"u": 23, "v": 21, "highway": "cycleway", "surface": "asphalt", "name": "North Path"},
        {"u": 21, "v": 22, "highway": "cycleway", "surface": "asphalt", "name": "North Path"},
        {"u": 21, "v": 3, "name": "Link"},
    ]
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 23, 21, 3, 4, 5])  # rides 23 -> 21 on the trail already
    for o in trail_options(rg, route, Prefs(carfree=1.0))["options"]:
        assert _on_path(rg, o, o["tap"]) and _on_path(rg, o, o["entry"])
        if o["near"] == "right here":
            assert o["tap"] == o["entry"]


def test_option_note_reads_cleanly(dead_end):
    from quietloops.explain import explain_route

    rg = dead_end
    route = _route(rg, [1, 2, 3, 4, 5])
    opts = trail_options(rg, route, Prefs(carfree=0.5))["options"]
    notes = explain_route(rg, route, Prefs(), options=opts)["notes"]
    texts = [n["text"] for n in notes if n["kind"] == "trail_option"]
    assert len(texts) == 1 and texts[0].endswith(
        "Car-free option: the Spur Trail is right here; see Car-free options"
    )
    assert "here here" not in texts[0]


def _spur(settings, cfg, surface="asphalt", **extra):
    nodes, edges = _line(
        {21: (1000.0, 700.0)},
        [{"u": 3, "v": 21, "highway": "cycleway", "surface": surface, "name": "Spur", **extra}],
        busy=False,
    )
    return build_graph(settings, nodes, edges, home=1, cfg=cfg)


def test_avoid_unpaved_drops_gravel_tap_ins(settings, cfg):
    rg = _spur(settings, cfg, surface="gravel")
    route = _route(rg, [1, 2, 3, 4, 5])
    plain = trail_options(rg, route, Prefs(carfree=0.5))["options"]
    assert plain and plain[0]["unpaved_added_mi"] > 0.5
    assert "mi unpaved" in plain[0]["text"]
    avoid = trail_options(rg, route, Prefs(carfree=0.5, avoid_unpaved=True))
    assert avoid["options"] == []


def test_stress_cap_rejects_a_tap_in_that_adds_busy_road(settings, cfg):
    nodes, edges = _line(
        {11: (500.0, 100.0), 13: (1500.0, 100.0)},
        [
            {"u": 2, "v": 11, "name": "Busy Link", "lts": 3},
            {"u": 4, "v": 13, "name": "Link 3"},
            {"u": 11, "v": 13, "highway": "cycleway", "surface": "asphalt", "name": "River Path"},
        ],
        busy=False,
    )
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 3, 4, 5])
    opts = trail_options(rg, route, Prefs(carfree=0.5))["options"]
    thru = [o for o in opts if o["kind"] == "through"]
    assert thru and thru[0]["lts34_net_mi"] > 0
    assert "adds 0.1 mi of busy road (LTS 3-4)" in thru[0]["text"]
    capped = trail_options(rg, route, Prefs(carfree=0.5, stress_cap=2))["options"]
    assert not [o for o in capped if "Busy Link" in str(o["path"]) or o["lts34_net_mi"] > 0]


def test_a_little_unverified_access_is_flagged(settings, cfg):
    nodes, edges = _line(
        {11: (500.0, 100.0), 12: (1350.0, 100.0), 13: (1500.0, 100.0)},
        [
            {"u": 2, "v": 11, "name": "Link 1"},
            {"u": 4, "v": 13, "name": "Link 3"},
            {"u": 11, "v": 12, "highway": "cycleway", "surface": "asphalt", "name": "River Path"},
            {"u": 12, "v": 13, "highway": "path", "surface": "gravel", "name": "River Path"},
        ],
    )
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    route = _route(rg, [1, 2, 3, 4, 5])
    o = next(o for o in trail_options(rg, route, Prefs(carfree=0.5))["options"])
    assert o["unverified"] and o["unverified_mi"] == pytest.approx(150 / MILE_M, abs=0.01)
    assert "0.1 mi with bike access not confirmed" in o["text"]


def test_out_and_back_on_a_sidepath_is_not_offered(settings, cfg):
    def graph(dy):
        nodes = {1: (0.0, 0.0), 2: (500.0, 0.0), 3: (1000.0, 0.0), 4: (2000.0, 0.0)}
        nodes.update({31: (1000.0, dy), 32: (1500.0, dy)})
        edges = [
            {"u": 1, "v": 2, "lts": 2},
            {"u": 2, "v": 3, "lts": 2},
            {"u": 3, "v": 4, "lts": 2, "name": "Main Road"},
            {"u": 3, "v": 31, "highway": "cycleway", "surface": "asphalt", "name": "Walk Path"},
            {"u": 31, "v": 32, "highway": "cycleway", "surface": "asphalt", "name": "Walk Path"},
        ]
        return build_graph(settings, nodes, edges, home=1, cfg=cfg)

    for dy, offered in ((15.0, False), (300.0, True)):
        rg = graph(dy)
        route = _route(rg, [1, 2, 3, 4])
        opts = trail_options(rg, route, Prefs(carfree=1.0))["options"]
        assert bool([o for o in opts if o["kind"] == "out_and_back"]) is offered, (dy, opts)


def test_time_cap_hit_says_not_finished_instead_of_nearest(parallel, cfg):
    import copy

    rg = parallel
    route = _route(rg, [1, 2, 3, 4, 5])
    c2 = copy.deepcopy(cfg)
    c2["suggest"]["time_cap_s"] = -1.0
    res = trail_options(rg, route, Prefs(carfree=0.5), cfg=c2)
    assert res["partial"] and res["options"] == [] and res["nearest"] is None
    assert "not finished" in res["note"]
    assert "partial" not in trail_options(rg, route, Prefs(carfree=0.5))


def test_nearest_never_names_a_path_the_route_touches(settings, cfg):
    nodes, edges = _line(
        {21: (500.0, 450.0)},
        [{"u": 2, "v": 21, "highway": "cycleway", "surface": "asphalt", "name": "Stub Path"}],
        busy=False,
    )
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    res = trail_options(rg, _route(rg, [1, 2, 3, 4, 5]), Prefs(carfree=0.5))
    assert res["options"] == []
    assert res["nearest"] is None or res["nearest"]["trail"] != "Stub Path"


def test_turnaround_note_on_a_short_differently_named_end_edge(settings, cfg):
    from quietloops.explain import explain_route

    nodes, edges = _line(
        {21: (1000.0, 700.0), 22: (1000.0, 714.0)},
        [
            {"u": 3, "v": 21, "highway": "cycleway", "surface": "asphalt", "name": "Spur Trail"},
            {
                "u": 21,
                "v": 22,
                "highway": "cycleway",
                "surface": "asphalt",
                "name": "Spur Trail Phase 1",
            },
        ],
        busy=False,
    )
    rg = build_graph(settings, nodes, edges, home=1, cfg=cfg)
    r = _route(rg, [1, 2, 3, 21, 22, 21, 3, 4, 5])
    runs = r.extra["trails"]
    assert len(runs) == 1 and runs[0]["miles"] == pytest.approx(1428 / MILE_M, abs=0.01)
    notes = [n for n in explain_route(rg, r, Prefs())["notes"] if n["kind"] == "carfree"]
    assert len(notes) == 1 and "turn around at the end" in notes[0]["text"]


def test_credit_counts_a_path_at_most_twice(dead_end):
    from quietloops.carfree import credit_miles

    rg = dead_end
    once = _route(rg, [1, 2, 3, 21, 3, 4, 5])
    twice = _route(rg, [1, 2, 3, 21, 3, 21, 3, 4, 5])
    assert twice.extra["carfree_miles"] == pytest.approx(2 * once.extra["carfree_miles"])
    assert twice.extra["carfree_distinct_miles"] == pytest.approx(700 / MILE_M, abs=0.001)
    assert twice.extra["carfree_max_passes"] == 4
    assert credit_miles(rg, twice.edges) == pytest.approx(credit_miles(rg, once.edges))


def test_trail_loops_follow_the_chosen_direction(grid):
    """The grid's only car-free path is south of home: asked for north, no trail loop."""
    rg = grid
    north = generate(rg, LoopRequest(distance_mi=5.5, n=5, bearing=0.0), Prefs(carfree=1.0))
    for c in north:
        assert not c.get("trail"), c["name"]
        assert abs(((c["bearing"] - 0.0 + 180) % 360) - 180) <= 60, c["name"]
    south = generate(rg, LoopRequest(distance_mi=5.5, n=5, bearing=180.0), Prefs(carfree=1.0))
    assert max(c["carfree_miles"] for c in south) > 1.0


def test_reserved_slot_skips_woods_and_stressful_loops():
    lc = {"reserve_slot": {"min_pref": 1.0, "min_carfree_mi": 0.25}}
    chosen = [_cand(1.0, 10, 0.0), _cand(2.0, 10, 0.0)]
    woods = _cand(5.0, 10.2, 1.0)
    woods[2].extra["excluded_trail_miles"] = 0.2
    pool = chosen + [woods]

    def ok(c):
        return float(c[2].extra.get("excluded_trail_miles") or 0.0) <= 0.0

    assert _reserve_carfree_slot(chosen, pool, 10 * MILE_M, 1.0, lc, ok) == chosen
    # distinct verified miles when the route has them: 1.0 counted but 0.2 distinct
    twice = _cand(5.0, 10.2, 1.0)
    twice[2].extra["carfree_distinct_verified_miles"] = 0.2
    assert _reserve_carfree_slot(chosen, chosen + [twice], 10 * MILE_M, 1.0, lc) == chosen
