"""Reference rides in fixtures/*.gpx must map-match to zero banned-road miles.

This validates the ban geometry, not the generator. Skipped when the folder is empty
(the rider's ~/Downloads/butler-loops folder was not present on the build machine).
"""

from pathlib import Path

import pytest

from quietloops.config import project_root

FIXTURES = sorted(Path(project_root(), "fixtures").glob("*.gpx"))


@pytest.fixture(scope="module")
def matcher(rg):
    from quietloops.gpx import TrackMatcher

    return TrackMatcher(rg)


@pytest.mark.skipif(not FIXTURES, reason="no fixtures/*.gpx reference rides present")
@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_fixture_ride_uses_no_banned_roads(matcher, path):
    from quietloops.gpx import read_gpx_points

    pts = read_gpx_points(path)
    assert len(pts) > 10
    m = matcher.match(pts)
    assert m["matched_fraction"] > 0.8, f"{path.name}: only {m['matched_fraction']:.0%} matched"
    assert 5 <= m["matched_miles"] <= 14, m["matched_miles"]
    assert m["banned_miles"] == 0, f"{path.name} rides banned roads: {m['banned_roads']}"


def test_matcher_on_generated_route(matcher, rg):
    """Sanity check of the matcher itself using a route the router produced."""
    from quietloops.graph import Prefs
    from quietloops.routing import route_points

    home = (rg.settings.home_lat, rg.settings.home_lon)
    r = route_points(rg, [home, (41.0078, -74.3380)], Prefs())
    pts = [(lat, lon) for lon, lat in r.geometry]
    m = matcher.match(pts)
    assert m["matched_fraction"] > 0.95
    assert abs(m["matched_miles"] - r.distance_mi) / r.distance_mi < 0.25
