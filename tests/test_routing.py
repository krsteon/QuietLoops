"""Routing: bans are reported, via-points are honored in order, stats add up."""

import pytest

from quietloops.config import MILE_M
from quietloops.graph import Prefs
from quietloops.routing import route_points

BLOOMINGDALE = (41.0078, -74.3380)
RIVERDALE = (40.9900, -74.3030)


@pytest.fixture(scope="module")
def prefs():
    return Prefs()


def test_home_to_bloomingdale_crosses_hamburg_without_violation(rg, prefs):
    """Crossing the banned turnpike at an intersection is fine and must not be reported."""
    home = (rg.settings.home_lat, rg.settings.home_lon)
    r = route_points(rg, [home, BLOOMINGDALE], prefs)
    assert r is not None and r.distance_mi > 1
    assert r.banned_miles == 0, r.violations
    assert r.violations == []


def test_bloomingdale_to_riverdale_avoids_hamburg_when_possible(rg, prefs):
    r = route_points(rg, [BLOOMINGDALE, RIVERDALE], prefs)
    assert r is not None
    assert r.distance_mi > 1.5
    # the direct road is banned; the quiet router must find another way or report it loudly
    if r.banned_miles > 0:
        assert r.violations and any("hamburg" in v["road"].lower() for v in r.violations)
    else:
        assert not any("hamburg" in v["road"].lower() for v in r.violations)


def test_banned_route_reports_violation(rg, prefs):
    """Force a route along the banned stretch by routing between two points on it."""
    hits = [
        i
        for i in range(rg.n_edges)
        if "hamburg-tpk-bloomingdale-riverdale" in rg.edge_data(i)["ban_ids"]
    ]
    assert hits
    # pick the two banned edge endpoints farthest apart
    best = None
    for a in hits:
        for b in hits:
            d = (rg.xm[rg.eu[a]] - rg.xm[rg.ev[b]]) ** 2 + (rg.ym[rg.eu[a]] - rg.ym[rg.ev[b]]) ** 2
            if best is None or d > best[0]:
                best = (d, a, b)
    _d, a, b = best
    pa = (float(rg.lat[rg.eu[a]]), float(rg.lon[rg.eu[a]]))
    pb = (float(rg.lat[rg.ev[b]]), float(rg.lon[rg.ev[b]]))
    r = route_points(rg, [pa, pb], prefs)
    assert r is not None
    d = r.to_dict()
    # either it found a quiet detour or it reports the violation in red in the UI
    if d["banned_miles"] > 0:
        assert d["violations"][0]["ban"] == "hamburg-tpk-bloomingdale-riverdale"
        assert "Hamburg" in d["violations"][0]["road"]


def test_via_points_in_order(rg, prefs):
    home = (rg.settings.home_lat, rg.settings.home_lon)
    via1 = (41.0078, -74.3380)  # Bloomingdale
    via2 = (40.9900, -74.3030)  # Riverdale
    r = route_points(rg, [home, via1, via2, home], prefs)
    assert r is not None
    assert len(r.legs) == 3 and all(n > 0 for n in r.legs)
    # the snapped via nodes appear in the node sequence in the requested order
    snapped = [rg.snap(*p) for p in (via1, via2)]
    i1 = r.nodes.index(snapped[0])
    i2 = r.nodes.index(snapped[1], i1)
    assert i1 < i2
    assert r.nodes[0] == r.nodes[-1] == rg.home


def test_stats_consistency(rg, prefs):
    home = (rg.settings.home_lat, rg.settings.home_lon)
    r = route_points(rg, [home, (41.0078, -74.3380)], prefs)
    d = r.to_dict()
    assert abs(sum(d["miles_by_lts"].values()) - d["distance_mi"]) < 0.05
    assert d["profile"][-1][0] == pytest.approx(r.distance_m, rel=0.02)
    assert len(d["geometry"]) == len(d["profile"])
    assert d["turns"][0]["type"] == "start" and d["turns"][-1]["type"] == "finish"
    assert d["turns"][-1]["at_mi"] == pytest.approx(d["distance_mi"], abs=0.02)
    assert all(
        t["distance_mi"] * MILE_M >= 30 or t["type"] in ("start", "finish") for t in d["turns"]
    )


def test_user_ban_changes_route(rg):
    home = (rg.settings.home_lat, rg.settings.home_lon)
    dest = (41.0078, -74.3380)
    base = route_points(rg, [home, dest], Prefs())
    # ban the longest road segment of the base route and re-route
    longest = max(base.edges, key=lambda e: rg.length[e])
    eid = str(rg.eid[longest])
    alt = route_points(rg, [home, dest], Prefs(banned_eids={eid}))
    assert alt is not None
    if eid in alt.extra["eids"]:
        assert alt.violations and alt.violations[0]["ban"] == "user"
    else:
        assert alt.edges != base.edges


def test_stress_cap_reduces_high_lts_miles(rg):
    home = (rg.settings.home_lat, rg.settings.home_lon)
    dest = (40.9900, -74.3030)
    loose = route_points(rg, [home, dest], Prefs(stress_cap=4))
    strict = route_points(rg, [home, dest], Prefs(stress_cap=2))
    high_loose = loose.miles_by_lts[3] + loose.miles_by_lts[4]
    high_strict = strict.miles_by_lts[3] + strict.miles_by_lts[4]
    assert high_strict <= high_loose + 1e-6


def test_segments_cover_route_by_lts(rg, prefs):
    """Per-LTS segments must tile the route geometry and match the per-class mileage."""
    home = (rg.settings.home_lat, rg.settings.home_lon)
    r = route_points(rg, [home, (41.0078, -74.3380)], prefs)
    d = r.to_dict()
    segs = d["segments"]
    assert segs and all(s["lts"] in (1, 2, 3, 4) for s in segs)
    assert segs[0]["coords"][0] == d["geometry"][0]
    assert segs[-1]["coords"][-1] == d["geometry"][-1]
    for a, b in zip(segs, segs[1:], strict=False):
        assert a["coords"][-1] == b["coords"][0]  # contiguous
        assert (a["lts"], a["banned"]) != (b["lts"], b["banned"])  # merged runs
    joined = [c for s in segs for c in s["coords"]]
    assert len(joined) == len(d["geometry"]) + len(segs) - 1
