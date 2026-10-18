"""FastAPI endpoints through the test client (uses the built graph)."""

import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client(rg):
    from quietloops import api

    api._rg = rg  # reuse the session graph instead of loading the pickle again
    return TestClient(api.app)


@pytest.fixture
def prefs_file(settings, monkeypatch):
    """Isolate config/user_prefs.json so tests never persist into the repo copy."""
    path = settings.user_prefs_path
    backup = path.read_text(encoding="utf-8") if path.exists() else None
    yield path
    if backup is None:
        if path.exists():
            path.unlink()
    else:
        path.write_text(backup, encoding="utf-8")


def test_index_and_static(client):
    r = client.get("/")
    assert r.status_code == 200 and "<html" in r.text.lower()
    assert client.get("/static/app.js").status_code == 200


def test_config(client, settings):
    c = client.get("/api/config").json()
    assert c["home"]["lat"] == pytest.approx(settings.home_lat)
    assert c["edges"] > 1000


def test_stress_geojson(client):
    r = client.get("/stress.geojson")
    assert r.status_code == 200
    fc = r.json()
    assert fc["type"] == "FeatureCollection" and len(fc["features"]) > 1000
    p = fc["features"][0]["properties"]
    keys = ("eid", "lts", "mult", "name", "class", "maxspeed", "maxspeed_tagged", "surface")
    for key in (*keys, "grade"):
        assert key in p


def test_bans(client):
    b = client.get("/bans").json()
    ids = {f["properties"]["id"] for f in b["features"]}
    assert "hamburg-tpk-bloomingdale-riverdale" in ids and "nj-23-along" in ids
    for f in b["features"]:
        assert f["properties"]["matched_edges"] > 0
        assert f["matched_geometry"]["coordinates"]


def test_route_and_gpx(client, settings):
    home = [settings.home_lat, settings.home_lon]
    body = {"points": [home, [41.0078, -74.3380]], "close_loop": True}
    r = client.post("/route", json=body)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["distance_mi"] > 1
    assert d["geometry"][0] == d["geometry"][-1]
    assert "violations" in d and "miles_by_lts" in d and d["turns"]
    g = client.post("/gpx", json={"route": d, "name": "api test"})
    assert g.status_code == 200
    assert g.headers["content-disposition"].endswith('api-test.gpx"')
    assert "<trk>" in g.text


def test_loops_endpoint(client):
    r = client.post("/loops", json={"distance_mi": 5, "n": 3})
    assert r.status_code == 200, r.text
    cands = r.json()["candidates"]
    assert len(cands) >= 1
    assert cands[0]["rank"] == 1 and "reasons" in cands[0] and "profile" in cands[0]


def test_prefs_roundtrip(client, prefs_file):
    r = client.post("/prefs", json={"banned": ["1-2"], "preferred": ["3-4"]})
    assert r.json() == {"banned": ["1-2"], "preferred": ["3-4"]}
    assert json.loads(prefs_file.read_text(encoding="utf-8"))["banned"] == ["1-2"]
    r = client.post("/prefs/toggle", json={"eid": "1-2", "action": "prefer"})
    assert r.json() == {"banned": [], "preferred": ["1-2", "3-4"]}
    r = client.post("/prefs/toggle", json={"eid": "3-4", "action": "clear"})
    assert r.json()["preferred"] == ["1-2"]
    assert client.get("/prefs").json()["preferred"] == ["1-2"]
    assert client.post("/prefs/toggle", json={"eid": "x", "action": "bogus"}).status_code == 400


def test_edge_info(client, rg):
    eid = str(rg.eid[0])
    r = client.get(f"/edge/{eid}")
    assert r.status_code == 200
    assert r.json()["lts"] in (1, 2, 3, 4)
    assert client.get("/edge/nope").status_code == 404


def test_route_and_loops_are_explained(client, settings):
    home = [settings.home_lat, settings.home_lon]
    body = {"points": [home, [41.0078, -74.3380]], "close_loop": True}
    ex = client.post("/route", json=body).json()["explain"]
    assert ex["summary"] and isinstance(ex["notes"], list)
    for n in ex["notes"]:
        assert n["text"].startswith("Mile ") and n["from_m"] <= n["to_m"]
    cand = client.post("/loops", json={"distance_mi": 5, "n": 1}).json()["candidates"][0]
    assert "LTS 1–2" in cand["explain"]["summary"]
