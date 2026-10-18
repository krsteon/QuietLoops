"""Route library: parsers (GPX, TCX, FIT, KML), dedupe, Strava archive filtering, zips,
links (Ride with GPS connector off without a key, bookmarks never fetched) and the /library
API in a temp root. No network: every fixture file is built here."""

import copy
import dataclasses
import gzip
import io
import json
import struct
import zipfile
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from quietloops import library as libmod
from quietloops.config import load_settings
from quietloops.library import Library, UnreadableFile, load_library_config, local_date, sniff

# tracks start at home (config/settings.toml), the only place its coordinates live
LAT, LON = load_settings().home_lat, load_settings().home_lon


def pts(n=20, lat=LAT, lon=LON, step=0.0005):
    return [(lon + i * step, lat + i * step / 2) for i in range(n)]


def gpx(segments, timed=True, name="Morning ride", tracks=1):
    out = [
        '<?xml version="1.0"?>',
        '<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">',
    ]
    for t in range(tracks):
        out.append(f"<trk><name>{name if t == 0 else 'other'}</name>")
        for seg in segments:
            out.append("<trkseg>")
            for i, (lon, lat) in enumerate(seg):
                time = f"<time>2024-05-01T10:{i % 60:02d}:00Z</time>" if timed else ""
                out.append(f'<trkpt lat="{lat}" lon="{lon}"><ele>100</ele>{time}</trkpt>')
            out.append("</trkseg>")
        out.append("</trk>")
    out.append("</gpx>")
    return "\n".join(out).encode()


def tcx(points, course=False, lead="   \n  "):
    tp = "".join(
        f"<Trackpoint><Time>2024-06-0{1}T08:00:{i:02d}Z</Time>"
        + (
            f"<Position><LatitudeDegrees>{lat}</LatitudeDegrees>"
            f"<LongitudeDegrees>{lon}</LongitudeDegrees></Position>"
            if lat is not None
            else ""
        )
        + "</Trackpoint>"
        for i, (lon, lat) in enumerate(points)
    )
    ns = 'xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"'
    if course:
        body = f"<Courses><Course><Name>Club loop</Name><Track>{tp}</Track></Course></Courses>"
    else:
        body = (
            '<Activities><Activity Sport="Biking"><Id>2024-06-01T08:00:00Z</Id>'
            "<Lap><Track>" + tp + "</Track></Lap>"
            "<Creator><Name>Garmin Edge 530</Name></Creator></Activity></Activities>"
        )
    xml = f'<?xml version="1.0"?><TrainingCenterDatabase {ns}>{body}</TrainingCenterDatabase>'
    return (lead + xml).encode()


# ---- a tiny FIT encoder (file_id + record messages, CRCs) ----
_CRC = [0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
        0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400]  # fmt: skip


def _crc(data: bytes, crc: int = 0) -> int:
    for b in data:
        for nib in (b & 0xF, b >> 4):
            tmp = _CRC[crc & 0xF]
            crc = ((crc >> 4) & 0x0FFF) ^ tmp ^ _CRC[nib]
    return crc


def fit(points, file_type=4):
    """FIT activity (type 4) or course (6); points are (lon, lat) or None (no position)."""
    epoch = 631065600  # 1989-12-31T00:00:00Z
    t0 = int(datetime(2024, 7, 1, 9, 0, tzinfo=UTC).timestamp()) - epoch
    recs = bytearray()
    # definition: local 0 = file_id(0): type enum, manufacturer uint16, time_created uint32
    recs += struct.pack("<BBBHB", 0x40, 0, 0, 0, 3) + bytes([0, 1, 0x00, 1, 2, 0x84, 4, 4, 0x86])
    recs += struct.pack("<BBHI", 0x00, file_type, 255, t0)
    # definition: local 1 = record(20): timestamp, position_lat, position_long (sint32)
    recs += struct.pack("<BBBHB", 0x41, 0, 0, 20, 3) + bytes([253, 4, 0x86, 0, 4, 0x85, 1, 4, 0x85])
    semi = 2**31 / 180.0
    for i, p in enumerate(points):
        la, lo = (0x7FFFFFFF, 0x7FFFFFFF) if p is None else (round(p[1] * semi), round(p[0] * semi))
        recs += struct.pack("<BIii", 0x01, t0 + i, la, lo)
    header = struct.pack("<BBHI4s", 14, 0x20, 2132, len(recs), b".FIT")
    header += struct.pack("<H", _crc(header))
    body = header + bytes(recs)
    return body + struct.pack("<H", _crc(body))


KML = (
    '<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
    "<name>Club route</name><Placemark><LineString><coordinates>"
    + " ".join(f"{lon},{lat},0" for lon, lat in pts(10))
    + "</coordinates></LineString></Placemark></Document></kml>"
).encode()


@pytest.fixture
def lib(settings, tmp_path):
    s = dataclasses.replace(settings, root=tmp_path)
    return Library(s, load_library_config())


# ---------- parsers ----------
def test_gpx_segments_stay_separate(lib):
    a, b = pts(10), pts(10, lat=LAT + 0.01)
    rep = lib.import_bytes(gpx([a, b]), "ride.gpx")
    (e,) = rep.imported
    assert len(e["lines"]) == 2  # two segments, never joined by a straight jump
    assert e["kind"] == "own_ride" and e["source"] == "gpx" and e["date"] == "2024-05-01"
    assert e["name"] == "Morning ride"
    # metric length of each ~0.0045 deg x ~0.00225 deg segment (EPSG:32618), both together
    assert 800 < e["length_m"] < 1000
    assert e["bbox"][0] == pytest.approx(LON, abs=1e-6)
    # an untimed GPX (a planned route) is a saved route
    rep = lib.import_bytes(gpx([pts(8)], timed=False, name="Plan"), "plan.gpx")
    assert rep.imported[0]["kind"] == "saved_route"


def test_split_long_jumps(lib):
    line = pts(10) + pts(10, lat=LAT + 0.05)  # ~5.5 km jump in one segment
    (e,) = lib.import_bytes(gpx([line]), "jump.gpx").imported
    assert len(e["lines"]) == 2


def test_tcx_leading_whitespace_and_missing_position(lib):
    p = pts(12)
    p[3] = (None, None)  # a trackpoint without <Position> (e.g. a pause) is skipped
    (e,) = lib.import_bytes(tcx(p), "a.tcx").imported
    assert e["source"] == "tcx" and e["kind"] == "own_ride" and e["n_points"] == 11
    assert e["name"] == "a"  # an activity's Creator/Name is a device, not the ride name
    (c,) = lib.import_bytes(tcx(pts(6, lat=LAT + 0.02), course=True), "c.tcx").imported
    assert c["name"] == "Club loop" and c["kind"] == "saved_route"


def test_fit_activity_and_course(lib):
    p = pts(15)
    data = fit([*p[:5], None, *p[5:]])
    assert sniff(data, "x.bin") == "fit"
    (e,) = lib.import_bytes(data, "ride.fit").imported
    assert e["source"] == "fit" and e["kind"] == "own_ride" and e["n_points"] == 15
    assert e["date"] == "2024-07-01"
    assert e["lines"][0][0] == pytest.approx([p[0][0], p[0][1]], abs=1e-5)
    (c,) = lib.import_bytes(fit(pts(6, lat=LAT + 0.03), file_type=6), "c.fit").imported
    assert c["kind"] == "saved_route"


def test_kml_and_kmz(lib):
    (e,) = lib.import_bytes(KML, "route.kml").imported
    assert e["name"] == "Club route" and e["source"] == "kml" and e["kind"] == "saved_route"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("doc.kml", KML.replace(b"Club route", b"KMZ route").replace(b",0 ", b",1 "))
    (k,) = lib.import_bytes(buf.getvalue(), "route.kmz").imported
    assert k["name"] == "KMZ route"


def test_unreadable_and_empty(lib):
    with pytest.raises(UnreadableFile):
        lib.import_bytes(b"hello, not a track", "notes.txt")
    with pytest.raises(UnreadableFile):
        lib.import_bytes(b"<gpx><trk>", "broken.gpx")
    rep = lib.import_bytes(gpx([[]]), "empty.gpx")
    assert rep.imported == [] and rep.skipped == [
        {"name": "Morning ride", "reason": "no GPS points"}
    ]


def test_dedupe_and_delete(lib):
    data = gpx([pts(10)])
    (e,) = lib.import_bytes(data, "ride.gpx").imported
    rep = lib.import_bytes(data, "copy-of-ride.gpx")
    assert rep.imported == [] and [d["id"] for d in rep.duplicates] == [e["id"]]
    assert len(lib.entries()) == 1
    orig = lib.originals / f"{e['sha256']}.gpx"
    assert orig.read_bytes() == data
    assert "lines" not in lib.entries()[0] and lib.get(e["id"])["lines"]
    assert lib.delete(e["id"]) and not orig.exists() and lib.entries() == []
    assert not lib.delete(e["id"])


def test_gzip_member_and_plain_zip(lib, tmp_path):
    rep = lib.import_bytes(gzip.compress(gpx([pts(10)])), "ride.gpx.gz")
    assert len(rep.imported) == 1
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("rides/a.gpx", gpx([pts(10, lat=LAT + 0.01)]))
        z.writestr("rides/b.tcx", tcx(pts(10, lat=LAT + 0.02)))
        z.writestr("rides/readme.txt", "ignored")
        z.writestr("__MACOSX/rides/._a.gpx", "junk")
    rep = lib.import_bytes(buf.getvalue(), "rides.zip")
    assert sorted(e["source"] for e in rep.imported) == ["gpx", "tcx"]
    # folder import (the CLI path) with the same files is all duplicates
    folder = tmp_path / "rides"
    folder.mkdir()
    (folder / "a.gpx").write_bytes(gpx([pts(10, lat=LAT + 0.01)]))
    (folder / "junk.txt").write_text("x")
    rep = lib.import_path(folder)
    assert len(rep.duplicates) == 1 and rep.skipped[0]["name"] == "junk.txt"


def strava_zip():
    rows = [
        ("1", "May 1, 2024, 10:00:00 AM", "Lunch Ride", "Ride", "activities/1.gpx"),
        ("2", "May 2, 2024, 7:00:00 AM", "Morning Run", "Run", "activities/2.gpx"),
        ("3", "May 3, 2024, 6:00:00 PM", "Zwift", "Virtual Ride", "activities/3.fit.gz"),
        ("4", "May 4, 2024, 9:00:00 AM", "Manual entry", "Ride", ""),
        ("5", "May 5, 2024, 9:00:00 AM", "Gravel day", "Gravel Ride", "activities/5.fit.gz"),
        ("6", "May 6, 2024, 9:00:00 AM", "Club ride", "Ride", "activities/6.tcx.gz"),
        ("7", "May 7, 2024, 9:00:00 AM", "Trainer", "E-Bike Ride", "activities/7.gpx"),
    ]
    csv_text = "Activity ID,Activity Date,Activity Name,Activity Type,Filename\n" + "\n".join(
        ",".join(f'"{v}"' for v in r) for r in rows
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("export_123/activities.csv", csv_text)
        z.writestr("export_123/activities/1.gpx", gpx([pts(10)], name="ignored"))
        z.writestr("export_123/activities/2.gpx", gpx([pts(10, lat=LAT + 0.01)]))
        z.writestr("export_123/activities/3.fit.gz", gzip.compress(fit(pts(5, lat=-11.6))))
        z.writestr("export_123/activities/5.fit.gz", gzip.compress(fit(pts(10, lat=LAT + 0.02))))
        z.writestr("export_123/activities/6.tcx.gz", gzip.compress(tcx(pts(10, lat=LAT + 0.03))))
        z.writestr("export_123/activities/7.gpx", gpx([[]]))
        z.writestr("export_123/media/photo.jpg", b"\xff\xd8")
    return buf.getvalue()


def test_strava_archive(lib):
    rep = lib.import_bytes(strava_zip(), "export_123.zip")
    got = {e["name"]: e for e in rep.imported}
    assert set(got) == {"Lunch Ride", "Gravel day", "Club ride"}
    assert all(e["source"] == "strava" and e["kind"] == "own_ride" for e in got.values())
    assert got["Lunch Ride"]["url"] == "https://www.strava.com/activities/1"
    assert got["Gravel day"]["activity_type"] == "Gravel Ride"
    assert got["Club ride"]["date"] == "2024-06-01"  # from the track, not the CSV
    assert rep.reasons() == {
        "not a cycling activity (Run)": 1,
        "not a cycling activity (Virtual Ride)": 1,
        "no GPS file (manual entry)": 1,
        "no GPS points": 1,
    }
    assert "imported 3, duplicates 0, skipped 4" in rep.summary()
    again = lib.import_bytes(strava_zip(), "export_123.zip")
    assert again.imported == [] and len(again.duplicates) == 3


def test_features_in_bbox(lib):
    lib.import_bytes(gpx([pts(10)]), "near.gpx")
    lib.import_bytes(gpx([pts(10, lat=LAT + 0.2)], timed=False), "far.gpx")
    box = (LON - 0.01, LAT - 0.01, LON + 0.01, LAT + 0.01)
    (f,) = lib.features_in_bbox(box)
    p = f["properties"]
    assert p["source"] == "library" and p["kind"] == "own_ride" and p["id"].startswith("library:")
    assert f["geometry"]["type"] == "MultiLineString"
    assert lib.features_in_bbox(box, {"club_route"}) == []


# ---------- links ----------
def no_network(*_a, **_k):
    raise AssertionError("must not touch the network")


def test_rwgps_without_key_is_a_bookmark(lib, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", no_network)
    res = lib.import_url("https://ridewithgps.com/routes/12345", secrets={})
    assert res["status"] == "needs_key"
    assert "Export" in res["message"] and "GPX" in res["message"]
    assert "secrets.example.toml" in res["message"]
    assert lib.bookmarks()[0]["url"] == "https://ridewithgps.com/routes/12345"
    assert lib.entries() == []


@pytest.mark.parametrize(
    "url, site",
    [
        ("https://www.strava.com/activities/123", "Strava"),
        ("https://www.komoot.com/tour/987", "Komoot"),
        ("https://www.alltrails.com/explore/trail/us/new-jersey/x", "AllTrails"),
        ("https://example.org/my-route", "Web link"),
    ],
)
def test_other_links_are_never_fetched(lib, monkeypatch, url, site):
    import httpx

    monkeypatch.setattr(httpx, "get", no_network)
    monkeypatch.setattr(httpx, "Client", no_network)
    res = lib.import_url(url, secrets={"ridewithgps": {"api_key": "k", "auth_token": "t"}})
    assert res["status"] == "bookmarked" and res["bookmark"]["site"] == site
    assert "GPX" in res["message"]


def test_bad_link(lib):
    with pytest.raises(ValueError):
        lib.import_url("ridewithgps.com/routes/1")


def test_rwgps_connector_with_key(lib):
    calls = []
    track = [{"x": lon, "y": lat, "e": 100, "d": i * 10} for i, (lon, lat) in enumerate(pts(12))]

    def fetch(url, headers, params):
        calls.append((url, headers, params))
        if "/collections/" in url:
            return {"collection": {"name": "Club", "routes": [{"id": 1}], "trips": [{"id": 2}]}}
        if "/routes/" in url:
            return {"route": {"id": 1, "name": "Sunday loop", "track_points": track}}
        return {"trip": {"id": 2, "name": "My ride", "departed_at": "2024-08-01T09:00:00Z",
                         "track_points": track[::-1]}}  # fmt: skip

    creds = {"ridewithgps": {"api_key": "KEY", "auth_token": "TOKEN"}}
    res = lib.import_url(
        "https://ridewithgps.com/routes/1?privacy_code=abc", fetch_json=fetch, secrets=creds
    )
    assert res["status"] == "imported"
    url, headers, params = calls[0]
    assert url == "https://ridewithgps.com/api/v1/routes/1.json"
    assert headers == {"x-rwgps-api-key": "KEY", "x-rwgps-auth-token": "TOKEN"}
    assert params == {"privacy_code": "abc"}
    (e,) = lib.entries()
    assert e["source"] == "rwgps" and e["kind"] == "saved_route" and e["name"] == "Sunday loop"
    assert e["url"] == "https://ridewithgps.com/routes/1"
    res = lib.import_url("https://ridewithgps.com/collections/9", fetch_json=fetch, secrets=creds)
    rep = res["report"]
    assert len(rep["duplicates"]) == 1 and rep["imported"][0]["kind"] == "club_route"
    assert rep["imported"][0]["date"] == "2024-08-01"
    # the route already in the library was not fetched again (no credentials re-sent)
    assert [c[0].rsplit("/", 2)[-2] for c in calls] == ["routes", "collections", "trips"]
    trip = lib.get(rep["imported"][0]["id"])
    assert trip["attribution"] == "Trip on Ride with GPS by user #?"
    assert lib.features_in_bbox((LON - 1, LAT - 1, LON + 1, LAT + 1))[0]["properties"][
        "attribution"
    ].endswith("by user #?")


# ---------- API ----------
@pytest.fixture
def lib_client(settings, tmp_path, monkeypatch):
    from quietloops import api

    s = dataclasses.replace(
        settings, root=tmp_path, raw_dir=tmp_path / "raw", derived_dir=tmp_path / "derived"
    )
    cfg = copy.deepcopy(load_library_config())
    cfg["import"]["max_upload_mb"] = 0.05  # 52 kB
    monkeypatch.setattr(api, "load_settings", lambda: s)
    monkeypatch.setattr(api, "_library", lambda: Library(s, cfg))
    monkeypatch.setattr(libmod, "load_secrets", lambda _root=None: {})
    monkeypatch.setattr(api, "load_secrets", lambda _root=None: {})
    monkeypatch.setattr(api, "_rg", None)  # no graph in this root

    def no_graph():
        raise AssertionError("library endpoints must not load the graph")

    monkeypatch.setattr(api, "get_graph", no_graph)
    return TestClient(api.app)


def test_api_import_list_get_delete(lib_client):
    c = lib_client
    r = c.post("/library/import", params={"filename": "ride.gpx"}, content=gpx([pts(10)]))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["summary"].startswith("imported 1") and "lines" not in d["imported"][0]
    eid = d["imported"][0]["id"]
    again = c.post("/library/import", params={"filename": "ride.gpx"}, content=gpx([pts(10)]))
    assert again.json()["summary"].startswith("imported 0, duplicates 1")
    lst = c.get("/library").json()
    assert [e["id"] for e in lst["entries"]] == [eid] and lst["connectors"] == {"rwgps": False}
    assert c.get(f"/library/{eid}").json()["lines"]
    # library tracks show up when panning, even with no trail layers built
    box = f"{LON - 0.01},{LAT - 0.01},{LON + 0.01},{LAT + 0.01}"
    b = c.get("/browse", params={"bbox": box}).json()
    assert [f["properties"]["library_id"] for f in b["features"]] == [eid]
    assert c.get("/browse", params={"bbox": box, "sources": "njdep"}).json()["features"] == []
    assert c.get("/browse", params={"bbox": box, "kinds": "trail"}).json()["features"] == []
    own = c.get("/browse", params={"bbox": box, "kinds": "own_ride"}).json()["features"]
    assert len(own) == 1
    src = c.get("/browse/sources").json()
    lib_src = next(x for x in src["sources"] if x["id"] == "library")
    assert lib_src["count"] == 1 and src["library_count"] == 1
    assert c.delete(f"/library/{eid}").json() == {"deleted": eid}
    assert c.get(f"/library/{eid}").status_code == 404
    assert c.delete(f"/library/{eid}").status_code == 404


def test_api_import_errors(lib_client):
    c = lib_client
    r = c.post("/library/import", params={"filename": "x.txt"}, content=b"not a track at all")
    assert r.status_code == 422 and "x.txt" in r.json()["detail"]
    assert c.post("/library/import", params={"filename": "x.gpx"}, content=b"").status_code == 422
    big = gpx([pts(2000)])
    assert len(big) > 0.05 * 2**20
    r = c.post("/library/import", params={"filename": "big.gpx"}, content=big)
    assert r.status_code == 413 and "make import" in r.json()["detail"]
    r = c.post(
        "/library/import", params={"filename": "a.gpx", "kind": "bogus"}, content=gpx([pts(5)])
    )
    assert r.status_code == 422


def test_api_match_needs_graph(lib_client):
    c = lib_client
    eid = c.post("/library/import", params={"filename": "r.gpx"}, content=gpx([pts(10)])).json()[
        "imported"
    ][0]["id"]
    r = c.post(f"/library/{eid}/match", json={})
    assert r.status_code == 503 and "make build" in r.json()["detail"]
    assert c.post("/library/nope/match", json={}).status_code == 404


def test_api_import_url(lib_client):
    c = lib_client
    r = c.post("/library/import-url", json={"url": "https://ridewithgps.com/trips/42"})
    assert r.status_code == 200 and r.json()["status"] == "needs_key"
    assert "Export" in r.json()["message"]
    lst = c.get("/library").json()
    assert lst["bookmarks"][0]["site"] == "Ride with GPS"
    bid = lst["bookmarks"][0]["id"]
    assert c.delete(f"/library/{bid}").status_code == 200
    assert c.post("/library/import-url", json={"url": "notalink"}).status_code == 422


def test_index_file_is_json(lib):
    lib.import_bytes(gpx([pts(10)]), "ride.gpx")
    idx = json.loads(lib.index_path.read_text("utf-8"))
    assert idx["version"] == 1 and len(idx["entries"]) == 1


# ---------- with the built graph (skipped without `make build`) ----------
def test_gpx_roundtrip_matches_the_generated_route(rg, settings, tmp_path, monkeypatch):
    """Export a real route as GPX, import it, match it: same roads, same stats, explained."""
    from quietloops import api
    from quietloops.gpx import route_to_gpx
    from quietloops.graph import Prefs
    from quietloops.routing import route_points

    home = (settings.home_lat, settings.home_lon)
    r = route_points(rg, [home, (41.0078, -74.3380), (40.99, -74.303), home], Prefs())
    d = r.to_dict()
    s = dataclasses.replace(settings, root=tmp_path)
    monkeypatch.setattr(api, "_library", lambda: Library(s, load_library_config()))
    monkeypatch.setattr(api, "_rg", rg)
    c = TestClient(api.app)
    up = c.post(
        "/library/import", params={"filename": "loop.gpx"}, content=route_to_gpx(d, "Test loop")
    ).json()
    eid = up["imported"][0]["id"]
    m = c.post(f"/library/{eid}/match", json={"prefs": {}})
    assert m.status_code == 200, m.text
    got = m.json()
    assert got["name"] == "Test loop" and got["library_id"] == eid
    assert got["match"]["quality"] > 0.98 and got["match"]["gaps"] == []
    assert got["distance_mi"] == pytest.approx(d["distance_mi"], rel=0.02)
    assert len(set(got["eids"]) & set(d["eids"])) / len(set(got["eids"]) | set(d["eids"])) > 0.95
    assert got["miles_by_lts"]["1"] == pytest.approx(d["miles_by_lts"]["1"], abs=0.2)
    ex = got["explain"]
    assert ex["summary"].split(":")[0] in {
        "Mostly quiet",
        "Fairly quiet",
        "Mixed",
        "Mostly busy roads",
    }
    assert all(n["text"].startswith("Mile ") for n in ex["notes"])
    for key in ("turns", "profile", "segments", "geometry"):
        assert got[key]
    assert got["violations"] == d["violations"]


# ---------- damaged files, batching, dates, browse ----------
def test_corrupt_members_are_skipped_not_fatal(lib, tmp_path):
    good = gzip.compress(gpx([pts(10, lat=LAT + 0.03)]))
    rows = [
        ("1", "May 1, 2024, 10:00:00 AM", "A", "Ride", "activities/1.gpx.gz"),
        ("2", "May 2, 2024, 10:00:00 AM", "B", "Ride", "activities/2.gpx.gz"),
        ("3", "May 3, 2024, 10:00:00 AM", "C", "Ride", "activities/3.kml"),
        ("4", "May 4, 2024, 10:00:00 AM", "D", "Ride", "activities/4.gpx.gz"),
    ]
    csv_text = "Activity ID,Activity Date,Activity Name,Activity Type,Filename\n" + "\n".join(
        ",".join(f'"{v}"' for v in r) for r in rows
    )
    bad_kml = KML.replace(b"<coordinates>", b"<coordinates>abc,def ")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("activities.csv", csv_text)
        z.writestr("activities/1.gpx.gz", gzip.compress(gpx([pts(10)])))
        z.writestr("activities/2.gpx.gz", good[: len(good) // 2])  # truncated download
        z.writestr("activities/3.kml", bad_kml)  # coordinates that are not numbers
        z.writestr("activities/4.gpx.gz", gzip.compress(gpx([pts(10, lat=LAT + 0.05)])))
    rep = lib.import_bytes(buf.getvalue(), "export.zip")
    assert sorted(e["name"] for e in rep.imported) == ["A", "D"]
    assert sorted(s["name"] for s in rep.skipped) == ["B", "C"]
    # a zip whose member data is damaged (CRC / deflate error) and the same files in a folder
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("x.gpx", gpx([pts(200, lat=LAT + 0.07)]))
        z.writestr("y.gpx", gpx([pts(10, lat=LAT + 0.08)]))
    data = bytearray(raw.getvalue())
    data[60:90] = bytes(30)  # inside x.gpx's compressed data
    rep = lib.import_bytes(bytes(data), "damaged.zip")
    assert [e["filename"] for e in rep.imported] == ["y.gpx"] and rep.skipped[0]["name"] == "x.gpx"
    folder = tmp_path / "rides"
    folder.mkdir()
    (folder / "bad.gpx.gz").write_bytes(good[:40])
    (folder / "bad.kml").write_bytes(bad_kml)
    (folder / "ok.gpx").write_bytes(gpx([pts(10, lat=LAT + 0.09)]))
    rep = lib.import_path(folder)
    assert len(rep.imported) == 1 and len(rep.skipped) == 2
    with pytest.raises(UnreadableFile):
        lib.import_bytes(good[:40], "ride.gpx.gz")


def test_archive_writes_the_index_once(lib, monkeypatch):
    saves = []
    real = Library._save
    monkeypatch.setattr(Library, "_save", lambda self, idx: (saves.append(1), real(self, idx)))
    rep = lib.import_bytes(strava_zip(), "export_123.zip")
    assert len(rep.imported) == 3 and len(saves) == 1
    lib.import_bytes(strava_zip(), "export_123.zip")  # all duplicates: nothing to write
    assert len(saves) == 1


def test_dates_are_local_at_home(lib):
    assert lib.settings.timezone == "America/New_York"
    # 9:30 pm EDT on May 1 is 01:30 UTC on May 2
    assert local_date("2024-05-02T01:30:00+00:00", "America/New_York") == "2024-05-01"
    assert local_date("2024-05-02T01:30:00Z", "America/New_York") == "2024-05-01"
    assert local_date("2024-05-02T01:30:00", "America/New_York") == "2024-05-01"  # naive = UTC
    assert local_date("2024-01-10T23:30:00-05:00", "America/New_York") == "2024-01-10"
    assert local_date(None, "America/New_York") is None
    assert local_date("2024-05-02T01:30:00Z", "Not/AZone") == "2024-05-02"
    line = pts(10)
    data = gpx([line]).replace(b"2024-05-01T10:", b"2024-05-02T01:")
    (e,) = lib.import_bytes(data, "evening.gpx").imported
    assert e["date"] == "2024-05-01" and e["started_at"].startswith("2024-05-02T01:00")


def test_browse_features_are_simplified_for_the_zoom(lib):
    wiggle = [(LON + i * 0.0002, LAT + (0.00003 if i % 2 else 0.0)) for i in range(200)]
    lib.import_bytes(gpx([wiggle]), "wiggle.gpx")
    box = (LON - 0.05, LAT - 0.05, LON + 0.05, LAT + 0.05)
    (full,) = lib.features_in_bbox(box)
    (z11,) = lib.features_in_bbox(box, zoom=11)
    n_full = sum(len(x) for x in full["geometry"]["coordinates"])
    n_z11 = sum(len(x) for x in z11["geometry"]["coordinates"])
    assert n_z11 < n_full / 10 and n_z11 >= 2
    # zoomed in on the start: only the part of the track around the view comes back
    near = (LON - 0.001, LAT - 0.001, LON + 0.002, LAT + 0.001)
    (part,) = lib.features_in_bbox(near, zoom=16)
    xs = [x for line in part["geometry"]["coordinates"] for x, _y in line]
    assert max(xs) <= near[2] + 0.75 * (near[2] - near[0]) + 1e-9 < wiggle[-1][0]
    # the parsed index is shared between reads and reloaded after a write
    first = lib._read()
    assert lib._read() is first
    lib.import_bytes(gpx([pts(10, lat=LAT + 0.01)]), "second.gpx")
    assert lib._read() is not first and len(lib.entries()) == 2


def test_api_browse_counts_library_tracks_toward_the_limit(lib_client):
    c = lib_client
    for i in range(3):
        c.post(
            "/library/import",
            params={"filename": f"r{i}.gpx"},
            content=gpx([pts(10 + 5 * i, lat=LAT + 0.001 * i)]),
        )
    box = f"{LON - 0.05},{LAT - 0.05},{LON + 0.05},{LAT + 0.05}"
    b = c.get("/browse", params={"bbox": box, "limit": 2, "zoom": 12}).json()
    assert len(b["features"]) == 2 and b["total"] == 3 and b["truncated"]
    # longest first when over the limit
    lengths = [f["properties"]["length_m"] for f in b["features"]]
    assert lengths == sorted(lengths, reverse=True)
    r = c.post("/library/import", params={"filename": "junk.gpx"}, content=b"<gpx><trk>")
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail.startswith("junk.gpx couldn't be imported") and "Export it again" in detail
    assert "line 1, column" not in detail  # the parser detail stays in the server log
    gz = gzip.compress(gpx([pts(10)]))
    r = c.post("/library/import", params={"filename": "cut.gpx.gz"}, content=gz[:30])
    assert r.status_code == 422
