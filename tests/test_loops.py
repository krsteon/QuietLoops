"""Loop generator: candidate count, distance window, bans, out-and-back, speed."""

import time

import pytest

from quietloops.graph import Prefs
from quietloops.loops import LoopRequest, generate


def _within(c: dict, target: float, tol: float = 0.10) -> bool:
    return abs(c["distance_mi"] - target) <= tol * target


@pytest.mark.parametrize("target", [5, 10, 15])
def test_loops_return_three_candidates_within_ten_percent(rg, target):
    cands = generate(rg, LoopRequest(distance_mi=target, n=5), Prefs())
    assert len(cands) >= 3, f"only {len(cands)} candidates for {target} mi"
    good = [c for c in cands if _within(c, target)]
    assert len(good) >= 3, [c["distance_mi"] for c in cands]
    for c in cands:
        assert c["banned_miles"] == 0, c["violations"]
        assert c["violations"] == []
        assert sum(c["miles_by_lts"].values()) == pytest.approx(c["distance_mi"], abs=0.05)
        assert c["geometry"][0] == c["geometry"][-1]  # starts and ends at home
        assert c["reasons"] and c["name"]


def test_no_candidate_rides_along_nj23(rg):
    cands = generate(rg, LoopRequest(distance_mi=10, n=5), Prefs())
    for c in cands:
        for e in c["eids"]:
            for idx in rg.eid_to_edges[e]:
                assert "nj-23-along" not in rg.edge_data(idx)["ban_ids"]


def test_ten_mile_loops_under_ten_seconds(rg):
    t0 = time.time()
    cands = generate(rg, LoopRequest(distance_mi=10, n=5), Prefs())
    dt = time.time() - t0
    assert len(cands) >= 3
    assert dt < 10, f"took {dt:.1f}s"


def test_out_and_back(rg):
    cands = generate(rg, LoopRequest(distance_mi=8, mode="out_and_back", n=3), Prefs())
    assert len(cands) >= 1
    c = cands[0]
    assert _within(c, 8, 0.15)
    # the return leg repeats the outbound leg -> about half the distance is repeated
    assert c["repeated_fraction"] > 0.4
    assert c["banned_miles"] == 0


def test_candidates_are_distinct(rg):
    cands = generate(rg, LoopRequest(distance_mi=10, n=5), Prefs())
    sets = [set(c["eids"]) for c in cands]
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            j_sim = len(sets[i] & sets[j]) / len(sets[i] | sets[j])
            assert j_sim <= rg.settings.loops.get("jaccard_dedupe", 0.6) + 1e-9


def test_preferred_bearing_and_must_visit(rg):
    must = (41.0078, -74.3380)  # Bloomingdale center
    cands = generate(rg, LoopRequest(distance_mi=10, bearing=0, must_visit=[must], n=3), Prefs())
    assert cands
    node = rg.snap(*must)
    lat, lon = float(rg.lat[node]), float(rg.lon[node])
    for c in cands:
        assert any(abs(p[0] - lon) < 1e-5 and abs(p[1] - lat) < 1e-5 for p in c["geometry"])
