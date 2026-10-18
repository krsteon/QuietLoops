"""Real-graph acceptance for car-free routing, trail-seeking loops and tap-in suggestions.

They skip without data/derived/graph.pkl (the `rg` fixture) or layers.geojson. Trail names
below are test data (what the rider's area looks like today), never used by the code.
"""

import time

import numpy as np
import pytest

from quietloops.carfree import trail_options
from quietloops.config import MILE_M
from quietloops.graph import Prefs
from quietloops.loops import LoopRequest, carfree_hint, generate
from quietloops.routing import route_points, snap_points

pytestmark = pytest.mark.slow

HRT_ACCESS = (41.0224, -74.2988)  # Highlands Rail Trail, Union Avenue end
MTB_NAMES = [
    "Jungle Junction",
    "Otter Slide",
    "Stags",
    "Top Quad",
    "Safari 1",
    "Safari 2",
    "Safari 3",
    "Cresent",
]  # Jungle Habitat singletrack
MANUAL = [(40.965, -74.30), (40.975, -74.28)]  # the Pompton Valley Rail Trail pocket


@pytest.fixture(scope="module")
def crg(rg, settings):
    if not settings.layers_geojson_path.exists():
        pytest.skip("no layers.geojson (run `make layers`)")
    return rg


_LOOPS: dict = {}


def loops(rg, miles, carfree):
    key = (miles, carfree)
    if key not in _LOOPS:
        t0 = time.time()
        cands = generate(rg, LoopRequest(distance_mi=miles, n=5), Prefs(carfree=carfree))
        _LOOPS[key] = (cands, time.time() - t0)
    return _LOOPS[key]


def _inside(c, target):
    return abs(c["distance_mi"] - target) <= 0.10 * target


def _verified(c):
    return c["carfree_miles"] - c["carfree_unverified_miles"]


def _miles(rg, name, cls):
    seen, m = set(), 0.0
    for i in range(rg.n_edges):
        d = rg.edge_data(i)
        if d.get("name") == name and rg.cf_cls[i] == cls and d["eid"] not in seen:
            seen.add(d["eid"])
            m += rg.length[i]
    return m / MILE_M


@pytest.mark.parametrize("miles", [5, 10, 15])
def test_default_loops_never_use_closed_or_woods_trails(crg, miles):
    cands, _dt = loops(crg, miles, 0.5)
    assert cands
    for c in cands:
        assert c["closed_miles"] == 0.0, (c["name"], c["violations"])
        assert c["excluded_trail_miles"] < 0.1, c["name"]


def test_stress_cap_2_route_to_the_rail_trail_stays_off_hiking_trails(crg, settings):
    home = (settings.home_lat, settings.home_lon)
    r = route_points(crg, [home, HRT_ACCESS], Prefs(stress_cap=2, carfree=0.5))
    assert r is not None
    assert r.extra["closed_miles"] == 0.0
    assert r.extra["excluded_trail_miles"] < 0.1


def test_norvin_green_hiking_trails_are_closed_or_woods(crg):
    hits = [i for i in range(crg.n_edges) if crg.edge_data(i).get("name") == "Posts Brook Trail"]
    assert hits
    assert {int(crg.cf_cls[i]) for i in hits} <= {-2, -1}


def test_rail_trails_are_bike_paths(crg):
    assert _miles(crg, "Highlands Rail Trail", 1) >= 1.5
    assert _miles(crg, "Pompton Valley Rail Trail", 1) >= 4.5


def test_mtb_singletrack_is_never_indexed(crg):
    indexed = set(crg.cf_tree_nodes.tolist())
    for i in range(crg.n_edges):
        name = str(crg.edge_data(i).get("name") or "")
        if any(n in name for n in MTB_NAMES):
            assert crg.cf_cls[i] < 1 or not ({int(crg.eu[i]), int(crg.ev[i])} <= indexed), name


def _lts4(c):
    return float(c["miles_by_lts"].get("4", c["miles_by_lts"].get(4, 0.0)))


def test_fifteen_mile_loops_find_the_rail_trail(crg):
    seek, _ = loops(crg, 15, 1.0)
    # out and back on the Highlands Rail Trail (1.17 mi of path, ridden twice; DECISIONS 67)
    assert max(_verified(c) for c in seek if _inside(c, 15)) >= 2.0
    for c in seek:
        if c.get("trail"):
            assert c["carfree_max_passes"] <= 2 and c["excluded_trail_miles"] <= 0.05, c["name"]
    # Prefer (the default) does not buy the trail with 40-45 mph county road: a trail loop
    # carries at most 0.5 mi more LTS 4 than the quietest plain loop in the window
    prefer, _ = loops(crg, 15, 0.5)
    plain = [_lts4(c) for c in prefer if not c.get("trail") and _inside(c, 15)]
    for c in prefer:
        if c.get("trail") and plain:
            assert _lts4(c) <= min(plain) + 0.5 + 1e-6, c["name"]


@pytest.mark.parametrize(("miles", "bearing", "carfree"), [(15, 270, 0.5), (22, 270, 1.0)])
def test_trail_loops_follow_the_chosen_direction(crg, miles, bearing, carfree):
    cands = generate(
        crg, LoopRequest(distance_mi=miles, bearing=bearing, n=5), Prefs(carfree=carfree)
    )
    for c in cands:
        assert abs(((c["bearing"] - bearing + 180) % 360) - 180) <= 60, c["name"]


def test_trail_loops_never_ride_woods_trails(crg):
    """18 mi east, Seek out: the Highlands Rail Trail loops used to cut through Posts Brook
    Trail (Norvin Green, no bikes) on the stretch leg."""
    cands = generate(crg, LoopRequest(distance_mi=18, bearing=90, n=5), Prefs(carfree=1.0))
    assert any(c.get("trail") for c in cands)
    for c in cands:
        if c.get("trail") or c["carfree_miles"] >= 0.25:
            assert c["excluded_trail_miles"] <= 0.05 and c["closed_miles"] == 0.0, c["name"]


def test_ten_mile_seek_out(crg):
    seek, dt = loops(crg, 10, 1.0)
    assert dt <= 15.0
    assert sum(1 for c in seek if _inside(c, 10)) >= 3
    best = max((c["carfree_miles"] for c in seek if _inside(c, 10)), default=0.0)
    if best >= 0.25:
        return
    # no car-free path fits a 10-mile loop from home today: the honest hint instead
    # (measured 4.89 mi by quiet roads, DECISIONS.md 65)
    hint = carfree_hint(crg, seek)
    assert hint is not None and "Highlands Rail Trail" in hint["trail"]
    assert 3.5 <= hint["by_road_mi"] <= 6.5


def test_five_mile_loop_points_to_the_nearest_path(crg):
    cands, _ = loops(crg, 5, 0.5)
    first = cands[0]["trail_options"]
    assert first["options"] == []
    assert "Highlands Rail Trail" in first["nearest"]["trail"]
    assert 3.5 <= first["nearest"]["by_road_mi"] <= 6.5
    # the way there includes Union Avenue (LTS 4): never "by quiet roads"
    assert first["nearest"]["lts34_mi"] >= 0.1
    assert "quiet" not in first["nearest"]["text"] and "on busy roads" in first["nearest"]["text"]


def _manual(crg, settings):
    home = (settings.home_lat, settings.home_lon)
    pts = [home, *MANUAL, home]
    prefs = Prefs(carfree=0.5)
    r = route_points(crg, pts, prefs)
    return r, prefs, set(snap_points(crg, pts)[1:-1])


def test_manual_route_gets_a_pompton_valley_option(crg, settings):
    r, prefs, vias = _manual(crg, settings)
    t0 = time.time()
    res = trail_options(crg, r, prefs, vias)
    assert time.time() - t0 <= 0.5
    pv = [o for o in res["options"] if "Pompton Valley" in o["trail"]]
    assert pv, [o["text"] for o in res["options"]]
    o = pv[0]
    assert o["added_mi"] <= 3.0 and o["carfree_gain_mi"] >= 1.0
    assert o["closed_miles"] == 0.0
    for o in res["options"]:  # the marker, the entry and the turnaround are on the variant
        idx = [crg.node_index[n] for n in o["path"]]
        ll = {(round(float(crg.lat[i]), 6), round(float(crg.lon[i]), 6)) for i in idx}
        for k in ("tap", "entry", "turnaround"):
            assert o[k] is None or tuple(o[k]) in ll, (k, o["text"])


def test_applying_an_option_through_the_api(crg, settings):
    from fastapi.testclient import TestClient

    from quietloops import api

    api._rg = crg
    client = TestClient(api.app)
    r, _prefs, vias = _manual(crg, settings)
    res = trail_options(crg, r, Prefs(carfree=0.5), vias)
    o = next(o for o in res["options"] if "Pompton Valley" in o["trail"])
    got = client.post(
        "/route", json={"path": o["path"], "protect": o["protect"], "name": "Manual + PV"}
    )
    assert got.status_code == 200, got.text
    d = got.json()
    assert d["name"] == "Manual + PV"
    assert d["distance_mi"] == pytest.approx(o["distance_mi"], abs=0.01)
    assert d["carfree_miles"] == pytest.approx(o["carfree_total_mi"], abs=0.01)
    assert d["closed_miles"] == 0.0 and d["path"] == o["path"]


def test_trail_options_are_fast(crg):
    for miles in (5, 10, 15):
        cands, _ = loops(crg, miles, 0.5)
        for c in cands[:2]:
            from quietloops.routing import build_route

            idx = [crg.node_index[n] for n in c["path"]]
            edges = [crg._best[(a, b)] for a, b in zip(idx, idx[1:], strict=False)]
            route = build_route(crg, edges, Prefs(carfree=0.5))
            t0 = time.time()
            trail_options(crg, route, Prefs(carfree=0.5))
            assert time.time() - t0 <= 0.5


def test_gpx_rematch_gives_the_same_option_trails(crg):
    from quietloops.gpx import route_to_gpx
    from quietloops.library import load_library_config, parse_gpx_bytes
    from quietloops.matching import match_track

    seek, _ = loops(crg, 15, 1.0)
    cand = max(seek, key=lambda c: len(c["trail_options"]["options"]))
    want = {o["trail"] for o in cand["trail_options"]["options"]}
    gpx = route_to_gpx(cand, cand["name"])
    lines = parse_gpx_bytes(gpx.encode() if isinstance(gpx, str) else gpx).lines
    m = match_track(crg, lines, Prefs(carfree=1.0), load_library_config())
    assert m.quality > 0.95
    got = {o["trail"] for o in trail_options(crg, m.route, Prefs(carfree=1.0))["options"]}
    assert got == want
    assert np.isclose(m.route.distance_mi, cand["distance_mi"], rtol=0.02)
