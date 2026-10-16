"""GPX export round-trips through gpxpy with elevation and turn waypoints."""

import gpxpy

from quietloops.gpx import route_to_gpx, safe_filename, write_gpx
from quietloops.graph import Prefs
from quietloops.routing import route_points


def test_gpx_roundtrip(rg, tmp_path):
    home = (rg.settings.home_lat, rg.settings.home_lon)
    r = route_points(rg, [home, (41.0078, -74.3380), home], Prefs())
    d = r.to_dict()
    d["name"] = "Test loop via Bloomingdale"
    xml = route_to_gpx(d)
    g = gpxpy.parse(xml)
    assert g.creator == "QuietLoops"
    assert len(g.tracks) == 1
    pts = g.tracks[0].segments[0].points
    assert len(pts) == len(d["geometry"])
    assert all(p.elevation is not None for p in pts)
    assert pts[0].latitude == d["geometry"][0][1]
    assert len(g.waypoints) == len(d["turns"])
    assert g.waypoints[0].name == "Start" and g.waypoints[-1].name == "Finish"
    # length agrees with the router within a few percent
    assert abs(g.length_2d() - r.distance_m) / r.distance_m < 0.05

    path = write_gpx(d, tmp_path)
    assert path.name == "Test-loop-via-Bloomingdale.gpx"
    assert gpxpy.parse(path.read_text(encoding="utf-8")).tracks


def test_safe_filename():
    assert (
        safe_filename("NE 10.3 mi loop via Kakeout Road") == "NE-10.3-mi-loop-via-Kakeout-Road.gpx"
    )
    assert safe_filename("///") == "route.gpx"
