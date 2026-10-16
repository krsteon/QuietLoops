"""LTS rule table on synthetic edges (no data needed)."""

import pytest

from quietloops.config import load_lts_rules
from quietloops.stress import (
    classify_lts,
    is_display_only,
    is_routable,
    lts_multiplier,
    parse_lanes,
    parse_maxspeed,
)


@pytest.fixture(scope="module")
def rules():
    return load_lts_rules()


CASES = [
    # (tags, expected LTS)
    ({"highway": "cycleway"}, 1),
    ({"highway": "path", "bicycle": "designated"}, 1),
    ({"highway": "residential"}, 1),  # default 25 mph
    ({"highway": "residential", "maxspeed": "25 mph"}, 1),
    ({"highway": "residential", "maxspeed": "30 mph"}, 2),
    ({"highway": "residential", "maxspeed": "35 mph"}, 3),
    ({"highway": "unclassified"}, 2),  # default 30 mph
    ({"highway": "tertiary"}, 3),  # default 35, 2 lanes, no shoulder
    ({"highway": "tertiary", "maxspeed": "35 mph", "lanes": "2"}, 3),
    ({"highway": "tertiary", "maxspeed": "35 mph", "shoulder": "yes"}, 2),
    ({"highway": "tertiary", "maxspeed": "25 mph"}, 2),
    ({"highway": "tertiary", "cycleway": "lane"}, 2),
    ({"highway": "tertiary", "lanes": "4"}, 4),
    ({"highway": "tertiary", "maxspeed": "45 mph"}, 4),
    ({"highway": "secondary"}, 4),  # default 40 mph
    ({"highway": "secondary", "maxspeed": "30 mph", "lanes": "2"}, 3),
    ({"highway": "secondary", "maxspeed": "45 mph"}, 4),
    ({"highway": "primary"}, 4),
    ({"highway": "primary", "lanes": "4", "maxspeed": "35 mph"}, 4),
    ({"highway": "secondary", "cycleway": "track"}, 1),
    ({"highway": "residential", "surface": "gravel"}, 2),  # unpaved bump
    ({"highway": "living_street"}, 1),
    ({"highway": "service"}, 1),
]


@pytest.mark.parametrize("tags,expected", CASES)
def test_lts_table(rules, tags, expected):
    lts, rule = classify_lts(tags, rules)
    assert lts == expected, f"{tags} -> {lts} via {rule!r}, expected {expected}"


def test_parse_maxspeed():
    assert parse_maxspeed("25 mph") == 25
    assert parse_maxspeed("40") == 40
    assert parse_maxspeed(["30 mph", "35 mph"]) == 30
    assert abs(parse_maxspeed("50 km/h") - 31.07) < 0.01
    assert parse_maxspeed(None) is None
    assert parse_maxspeed(float("nan")) is None
    assert parse_maxspeed("signals") is None


def test_parse_lanes():
    assert parse_lanes("2") == 2
    assert parse_lanes("3;4") == 3
    assert parse_lanes(None) is None


def test_multipliers(rules):
    assert lts_multiplier(1, rules) == 1.0
    assert lts_multiplier(2, rules) == pytest.approx(1.15)
    assert lts_multiplier(3, rules) == pytest.approx(2.5)
    assert lts_multiplier(4, rules) == pytest.approx(6.0)
    assert rules["multipliers"]["ban"] >= 1000


def test_routable(rules):
    assert is_routable({"highway": "residential"}, rules)
    assert not is_routable({"highway": "residential", "bicycle": "no"}, rules)
    assert not is_routable({"highway": "motorway"}, rules)
    assert not is_routable({"highway": "trunk"}, rules)
    assert is_display_only({"highway": "trunk"}, rules)
    assert not is_routable({"highway": "footway"}, rules)
    assert is_routable({"highway": "footway", "bicycle": "yes"}, rules)
    assert not is_routable({"highway": "service", "service": "driveway"}, rules)
    assert is_routable({"highway": "service"}, rules)
    assert not is_routable({"highway": "residential", "access": "private"}, rules)
