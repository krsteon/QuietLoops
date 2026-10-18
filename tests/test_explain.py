"""What to expect: notes, grouping, thresholds, mile markers and the summary on a synthetic
road; ordered map-matching onto that road (no built graph needed)."""

import copy

import pytest
from conftest import forward_edges, make_line_graph

from quietloops.config import MILE_M
from quietloops.explain import explain_route, load_explain_config
from quietloops.graph import Prefs
from quietloops.library import load_library_config
from quietloops.matching import match_track
from quietloops.routing import build_route

SPECS = [
    {"length_m": 400, "name": "Quiet Lane"},
    {"length_m": 300, "name": "Main Street", "lts": 3, "maxspeed": 35},
    {"length_m": 100, "name": "Main Street", "lts": 2},  # short quiet bit: same stretch
    {"length_m": 200, "name": "Main Street", "lts": 3, "maxspeed": 30},
    {"length_m": 100, "name": "Busy Road", "lts": 4, "maxspeed": 45},  # too short to call out
    {"length_m": 300, "name": "Quiet Lane"},
    {"length_m": 400, "name": "Gravel Path", "unpaved": True, "surface": "gravel"},
    {"length_m": 600, "name": "Hill Road", "rise_m": 60},
    {"length_m": 300, "name": "Banned Pike", "lts": 4, "banned": True, "lanes": 4},
    {"length_m": 300, "name": "Quiet Lane"},
]
# the major road crosses at the node where the second Quiet Lane edge starts (1100 m)
CROSS = {6: {"name": "Big Highway", "ref": "NJ 99"}}


@pytest.fixture(scope="module")
def line(settings):
    rg = make_line_graph(settings, SPECS, CROSS)
    route = build_route(rg, forward_edges(rg, len(SPECS)), Prefs())
    return rg, route


def _by_kind(ex, kind):
    return [n for n in ex["notes"] if n["kind"] == kind]


def test_notes_grouping_and_markers(line):
    rg, route = line
    ex = explain_route(rg, route, Prefs())
    starts = [0.0]
    for e in route.edges:
        starts.append(starts[-1] + float(rg.length[e]))
    busy = _by_kind(ex, "busy")
    # Main Street: 300 + 100 (quiet, merged) + 200 m, LTS 3, fastest 35 mph; Busy Road is
    # under min_length_m; Banned Pike is busy too (LTS 4, 4 lanes)
    assert [n["text"].split(": ", 1)[1] for n in busy] == [
        "0.4 mi on Main Street (LTS 3, 35 mph)",
        # no maxspeed on the edge: the class default is not presented as a posted limit
        "0.2 mi on Banned Pike (LTS 4, ~25 mph assumed for a residential road, 4 lanes)",
    ]
    main = busy[0]
    assert main["from_m"] == pytest.approx(starts[1], abs=0.5)
    assert main["to_m"] == pytest.approx(starts[4], abs=0.5)
    assert main["text"].startswith(f"Mile {starts[1] / MILE_M:.1f}–{starts[4] / MILE_M:.1f}:")
    assert main["severity"] == "medium" and busy[1]["severity"] == "high"

    (cross,) = _by_kind(ex, "crossing")
    assert cross["text"] == (
        f"Mile {starts[5] / MILE_M:.1f}: crosses Big Highway (NJ 99) at Quiet Lane "
        "(major road crossing)"
    )
    (unpaved,) = _by_kind(ex, "unpaved")
    assert unpaved["text"].endswith("unpaved (gravel) on Gravel Path")
    (banned,) = _by_kind(ex, "banned")
    assert banned["text"].endswith("uses 0.2 mi of a banned road: Banned Pike")
    assert banned["severity"] == "high"
    (climb,) = _by_kind(ex, "climb")
    assert "main climb" in climb["text"] and "at 10% avg" in climb["text"]
    assert climb["severity"] == "high"
    # the climb sits on Hill Road (edge 7)
    assert starts[7] - 60 <= climb["from_m"] and climb["to_m"] <= starts[8] + 60
    # ordered by mile marker
    assert [n["from_m"] for n in ex["notes"]] == sorted(n["from_m"] for n in ex["notes"])


def test_summary(line):
    rg, route = line
    ex = explain_route(rg, route, Prefs())
    s = ex["summary"]
    quiet = (route.miles_by_lts[1] + route.miles_by_lts[2]) / route.distance_mi
    assert s.startswith("Fairly quiet: " if quiet >= 0.695 else "Mixed: ")
    assert f"{round(quiet * 100)}% LTS 1–2" in s
    assert "uses 0.2 mi of banned road" in s
    assert "two busy stretches totalling 0.6 mi" in s
    assert "one major crossing" in s
    assert f"{route.gain_m * 3.28084:.0f} ft of climbing" in s
    assert "0.2 mi unpaved" in s


def test_thresholds_come_from_config(line):
    rg, route = line
    cfg = copy.deepcopy(load_explain_config())
    cfg["busy"]["min_length_m"] = 50  # Busy Road (100 m) now counts
    cfg["climbs"]["min_gain_m"] = 100  # the 60 m climb no longer does
    ex = explain_route(rg, route, Prefs(), cfg)
    assert any("Busy Road" in n["text"] for n in _by_kind(ex, "busy"))
    assert not _by_kind(ex, "climb")
    cfg["busy"]["merge_gap_m"] = 50  # the 100 m quiet bit now splits Main Street
    ex = explain_route(rg, route, Prefs(), cfg)
    assert sum("Main Street" in n["text"] for n in _by_kind(ex, "busy")) == 2


def test_user_ban_and_quiet_route(settings):
    rg = make_line_graph(settings, [{"length_m": 500, "name": "Elm Street"}] * 3)
    edges = forward_edges(rg, 3)
    prefs = Prefs(banned_eids={str(rg.eid[edges[1]])})
    ex = explain_route(rg, build_route(rg, edges, prefs), prefs)
    (b,) = _by_kind(ex, "banned")
    assert b["text"].endswith("Elm Street (banned by you)")
    ex = explain_route(rg, build_route(rg, edges, Prefs()), Prefs())
    assert ex["notes"] == []
    assert ex["summary"].startswith("Mostly quiet: 100% LTS 1–2; no busy stretches")


# ---------- ordered matching on the synthetic road ----------
def _line_coords(rg, edges):
    out = []
    for e in edges:
        c = list(rg.edge_data(e)["geometry"].coords)
        out += c if not out else c[1:]
    return out


def test_match_follows_the_road(line):
    rg, route = line
    track = _line_coords(rg, route.edges)
    m = match_track(rg, [track], Prefs(), load_library_config())
    assert m.route is not None and m.route.edges == route.edges
    assert m.quality == pytest.approx(1.0) and m.gaps == [] and m.pieces == 1
    # backwards along the same road
    back = match_track(rg, [track[::-1]], Prefs(), load_library_config())
    assert [int(rg.reverse[e]) for e in back.route.edges[::-1]] == route.edges


def test_match_with_gap_off_the_network(line):
    rg, route = line
    track = _line_coords(rg, route.edges)
    k = len(track) // 2
    # the middle of the ride goes 2 km north of the road (a trail not in the map) as its own
    # segment: the matched route has two pieces and a gap, with continuous mile markers
    off = [(lon, lat + 0.018) for lon, lat in track[k - 6 : k + 6]]
    m = match_track(rg, [track[: k - 5], off, track[k + 5 :]], Prefs(), load_library_config())
    assert m.pieces == 2 and len(m.gaps) == 1
    g = m.gaps[0]
    assert g["where"] == "middle" and not g["outside"] and g["length_m"] > 400
    assert 0.6 < m.quality < 0.95
    turns = m.route.to_dict()["turns"]
    assert [t["type"] for t in turns].count("gap") == 1
    assert [t["type"] for t in turns].count("start") == 1
    d = m.route.profile
    assert all(b[0] >= a[0] for a, b in zip(d, d[1:], strict=False))
    ex = explain_route(rg, m.route, Prefs(), match=m.to_dict())
    (gap,) = _by_kind(ex, "gap")
    assert "leaves the mapped roads" in gap["text"] and "not in the map" in gap["text"]
    assert "% of the track matched" in ex["summary"]


def test_match_nothing_on_the_network(line):
    rg, _route = line
    far = [(-74.0 + i * 0.001, 41.5) for i in range(30)]
    m = match_track(rg, [far], Prefs(), load_library_config())
    assert m.route is None and m.on_network == 0.0


def _drive_and_ride(settings):
    """A 60 m driveway, a 2.5 km road, then six 300 m edges: a road to ride after a jump."""
    specs = [{"length_m": 60, "name": "Driveway"}, {"length_m": 2500, "name": "Long Road"}]
    specs += [{"length_m": 300, "name": "Ride Road"}] * 6
    rg = make_line_graph(settings, specs)
    return rg, forward_edges(rg, len(specs))


def test_match_drops_a_short_out_and_back_piece(settings):
    # a driveway roll-out recorded as its own segment, then the ride 2.5 km away: the
    # out-and-back prunes to nothing and must not knock the pieces and gaps out of step
    rg, edges = _drive_and_ride(settings)
    stub = _line_coords(rg, edges[:1])
    ride = _line_coords(rg, edges[2:])
    m = match_track(rg, [stub + stub[::-1][1:], ride], Prefs(), load_library_config())
    assert m.route is not None and m.pieces == 1
    assert m.route.edges == edges[2:]
    (g,) = m.gaps
    assert g["where"] == "start" and g["length_m"] > 2000 and g["dropout"]


def test_gap_between_track_lines_has_its_length_and_its_own_gpx_segment(settings):
    from quietloops.gpx import parse_gpx, route_to_gpx

    rg, edges = _drive_and_ride(settings)
    first, second = _line_coords(rg, edges[2:4]), _line_coords(rg, edges[6:])
    m = match_track(rg, [first, second], Prefs(), load_library_config())
    assert m.pieces == 2
    (g,) = m.gaps
    # the two lines are ~600 m apart with no points in between: the jump is the gap length
    assert g["where"] == "middle" and g["dropout"] and 550 < g["length_m"] < 650
    ex = explain_route(rg, m.route, Prefs(), match=m.to_dict())
    (note,) = _by_kind(ex, "gap")
    assert "jumps 0.4 mi with no GPS points" in note["text"]
    d = m.route.to_dict()
    gap_turn = next(t for t in d["turns"] if t["type"] == "gap")
    assert "after 0.4 mi with no GPS points" in gap_turn["name"]
    lines = parse_gpx(route_to_gpx(d, "two pieces"))["lines"]
    assert len(lines) == 2 and sum(len(x) for x in lines) == len(d["geometry"])
