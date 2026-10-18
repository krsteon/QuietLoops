"""Tile computation and gain/grade math (no data needed)."""

import numpy as np

from quietloops.config import bbox_around, load_settings
from quietloops.elevation import gain_and_grades, tiles_for_bbox


def test_home_bbox_needs_two_tiles():
    s = load_settings()
    tiles = tiles_for_bbox(*s.bbox(10))
    assert tiles == ["n41w075", "n42w075"]


def test_bbox_around_is_symmetric():
    s = load_settings()
    minx, miny, maxx, maxy = bbox_around(s.home_lat, s.home_lon, 10)
    assert abs((maxx + minx) / 2 - s.home_lon) < 1e-9
    assert abs((maxy + miny) / 2 - s.home_lat) < 1e-9
    assert 0.28 < maxy - miny < 0.30  # 20 miles of latitude ~ 0.289 deg


def test_tiles_cross_boundaries():
    # bbox spanning two longitudes and two latitudes -> four tiles
    tiles = tiles_for_bbox(-74.9, 40.9, -73.9, 41.1)
    assert tiles == ["n41w074", "n41w075", "n42w074", "n42w075"]


def test_tiles_single():
    assert tiles_for_bbox(-74.5, 40.5, -74.4, 40.6) == ["n41w075"]


def test_gain_and_grades():
    d = np.array([0, 100, 200, 300])
    e = np.array([100, 110, 105, 120])
    fwd, rev, mx = gain_and_grades(d, e)
    assert fwd == 25
    assert rev == 5
    assert abs(mx - 0.15) < 1e-9


def test_gain_handles_nan():
    d = np.array([0, 100, 200])
    e = np.array([100, np.nan, 120])
    fwd, rev, mx = gain_and_grades(d, e)
    assert fwd == 20 and rev == 0
