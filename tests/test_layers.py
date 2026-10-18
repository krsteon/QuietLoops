"""Trail/route browse layers: fetch paging, field mapping, KML, dedupe, build, /browse API.

No network: every fetch goes through a fake fetcher, and the build runs in a temp root.
"""

import dataclasses
import json

import pytest
import yaml
from fastapi.testclient import TestClient
from pyproj import Transformer
from shapely.geometry import LineString

from quietloops import layers
from quietloops.layers import (
    LayerFeature,
    build_layers,
    dedupe,
    fetch_arcgis,
    map_bike_use,
    parse_kml,
)

NULLS = {"", "Unknown"}
NJDEP_FIELDS = {
    "bike": {"field": "BIKING", "map": {"Y": "yes", "N": "no", "U": "unverified"}},
    "mtb": {"field": "MOUNTAIN_BIKING", "map": {"Y": "yes", "N": "no", "U": "unverified"}},
}
USGS_FIELDS = {
    "bike": {"field": "bicycle", "map": {"Y": "yes", "Yes": "yes", "N": "no", "No": "no"}}
}


def line_feature(lon0, lat0, lon1, lat1, **props):
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": [[lon0, lat0], [lon1, lat1]]},
        "properties": props,
    }


class FakeFetcher:
    """Serves canned ArcGIS pages / KML bytes and records every request."""

    def __init__(self, pages=None, kml=None, fail=False):
        self.pages = pages or {}
        self.kml = kml or {}
        self.fail = fail
        self.calls = []

    def get_json(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if self.fail:
            raise ConnectionError("offline")
        pages = self.pages[url]
        n = int(params["resultRecordCount"])
        start = int(params["resultOffset"])
        return {"type": "FeatureCollection", "features": pages[start : start + n]}

    def get_bytes(self, url):
        self.calls.append((url, {}))
        if self.fail:
            raise ConnectionError("offline")
        return self.kml[url]


# ---------- fetching ----------
def test_arcgis_paging_and_params():
    url = "https://example.test/arcgis/rest/services/T/FeatureServer/0"
    feats = [line_feature(-74.3, 41.0, -74.29, 41.0, OBJECTID=i) for i in range(5)]
    f = FakeFetcher(pages={url + "/query": feats})
    got = fetch_arcgis(url, (-74.5, 40.9, -74.1, 41.1), f, page_size=2)
    assert [g["properties"]["OBJECTID"] for g in got] == [0, 1, 2, 3, 4]
    offsets = [c[1]["resultOffset"] for c in f.calls]
    assert offsets == [0, 2, 4]  # third page is short -> stop
    p = f.calls[0][1]
    assert p["inSR"] == 4326 and p["outSR"] == 4326 and p["f"] == "geojson"
    assert p["geometryType"] == "esriGeometryEnvelope" and p["outFields"] == "*"


def test_arcgis_keeps_paging_while_transfer_limit_exceeded():
    calls = []

    class Short:
        def get_json(self, url, params=None):
            calls.append(params["resultOffset"])
            # the server caps pages below the requested size but flags the overflow
            if params["resultOffset"] == 0:
                feats = [line_feature(0, 0, 1, 1)] * 3
                return {"features": feats, "properties": {"exceededTransferLimit": True}}
            return {"features": [line_feature(0, 0, 1, 1)]}

    got = fetch_arcgis("https://x.test/0", (0, 0, 1, 1), Short(), page_size=10)
    assert len(got) == 4 and calls == [0, 3]


def test_arcgis_error_payload_raises():
    class Err:
        def get_json(self, url, params=None):
            return {"error": {"code": 400, "message": "bad"}}

    with pytest.raises(RuntimeError):
        fetch_arcgis("https://x.test/0", (0, 0, 1, 1), Err())


# ---------- field mapping ----------
@pytest.mark.parametrize(
    "props,use,mtb",
    [
        ({"BIKING": "Y", "MOUNTAIN_BIKING": "N"}, "yes", "no"),
        ({"BIKING": "N", "MOUNTAIN_BIKING": "N"}, "no", "no"),
        # 'U' is "the agency did not say": unverified, never "no"
        ({"BIKING": "U", "MOUNTAIN_BIKING": "U"}, "unverified", "unverified"),
        # an explicit general "no" is not undone by an unknown MTB flag
        ({"BIKING": "N", "MOUNTAIN_BIKING": "U"}, "no", "unverified"),
        # "no mountain bikes" says nothing about bikes in general
        ({"BIKING": "U", "MOUNTAIN_BIKING": "N"}, "unverified", "no"),
        # mountain-bike-only trails still count as rideable
        ({"BIKING": "N", "MOUNTAIN_BIKING": "Y"}, "yes", "yes"),
        ({"BIKING": None, "MOUNTAIN_BIKING": "Unknown"}, "unverified", "unverified"),
        ({"BIKING": "maybe", "MOUNTAIN_BIKING": "N"}, "unverified", "no"),
    ],
)
def test_njdep_bike_use_mapping(props, use, mtb):
    assert map_bike_use(NJDEP_FIELDS, props, NULLS, "unverified") == {"bike_use": use, "mtb": mtb}


@pytest.mark.parametrize(
    "raw,use", [("Y", "yes"), ("Yes", "yes"), ("N", "no"), ("No", "no"), (None, "unverified")]
)
def test_usgs_inconsistent_values(raw, use):
    assert map_bike_use(USGS_FIELDS, {"bicycle": raw}, NULLS, "unverified")["bike_use"] == use


def test_restricted_rule_and_default():
    fields = {
        "bike": {"field": "UseBike", "map": {"Y": "yes", "N": "no"}},
        "restricted": {"field": "Access", "values": ["restricted", "employee"]},
    }
    assert map_bike_use(fields, {"UseBike": "Y", "Access": "Employee"}, NULLS, "x")["bike_use"] == (
        "restricted"
    )
    assert (
        map_bike_use(fields, {"UseBike": "Y", "Access": "public"}, NULLS, "x")["bike_use"] == "yes"
    )
    # no bike fields at all (KML tours, OSM routes): the source default applies
    assert map_bike_use({}, {}, NULLS, "yes") == {"bike_use": "yes", "mtb": None}


def test_overrides_match_case_insensitively():
    props = {"source": "njdep", "park": "Pequannock Watershed", "bike_use": "unverified"}
    rules = [
        {"match": {"park": "pequannock watershed"}, "bike_use": "restricted", "note": "permit"}
    ]
    layers.apply_overrides(props, rules)
    assert props["bike_use"] == "restricted" and props["note"] == "permit"
    other = {"source": "njdep", "park": "Tourne County Park", "bike_use": "yes"}
    layers.apply_overrides(other, rules)
    assert other["bike_use"] == "yes"


def test_repo_overrides_cover_pequannock(settings):
    cfg = yaml.safe_load((settings.config_dir / "layer_overrides.yaml").read_text("utf-8"))
    hits = [r for r in cfg["overrides"] if r["match"].get("park") == "Pequannock Watershed"]
    assert hits and hits[0]["bike_use"] == "restricted"


# ---------- KML ----------
KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://earth.google.com/kml/2.2">
<Document>
  <name>Greenwood Lake Loop</name>
  <description><![CDATA[Loops around the lake.]]></description>
  <Placemark>
    <name>route</name>
    <LineString><tessellate>1</tessellate><coordinates>
      -74.348122,41.152210,0.000000
      -74.351334,41.153439,0.000000
      -74.351334,41.153439,0.000000
      -74.351067,41.153809,0.000000
    </coordinates></LineString>
  </Placemark>
  <Placemark><name>Start</name><Point><coordinates>-74.348,41.152,0</coordinates></Point></Placemark>
</Document>
</kml>"""


def test_parse_kml_linestrings_only():
    k = parse_kml(KML)
    assert k["name"] == "Greenwood Lake Loop"
    assert k["description"] == "Loops around the lake."
    assert len(k["lines"]) == 1  # the Point placemark is ignored
    line = k["lines"][0]
    assert line[0] == (-74.348122, 41.15221)
    assert len(line) == 3  # the repeated vertex is dropped


# ---------- dedupe ----------
def _feat(source, prio, coords, kind="trail"):
    to_m = Transformer.from_crs("EPSG:4326", "EPSG:32618", always_xy=True)
    g = LineString(coords)
    gm = LineString([to_m.transform(x, y) for x, y in coords])
    props = {"id": f"{source}:{len(coords)}", "source": source, "kind": kind}
    return LayerFeature(props, g, gm, prio)


DLAT_PER_M = 1 / 111_320.0


def test_dedupe_in_metric_crs():
    base = [(-74.34, 41.0), (-74.33, 41.0)]  # ~840 m east-west line
    near = [(x, y + 10 * DLAT_PER_M) for x, y in base]  # 10 m north: inside a 15 m buffer
    far = [(x, y + 30 * DLAT_PER_M) for x, y in base]  # 30 m north: outside
    feats = [
        _feat("mcpc", 10, base),
        _feat("njdep", 30, near),
        _feat("usgs", 40, far),
        _feat("same_prio", 10, near),  # equal priority never dedupes
        _feat("osm", 40, near, kind="designated_route"),  # other kinds never dedupe trails
    ]
    kept, stats = dedupe(feats, buffer_m=15, min_inside=0.8)
    kept_src = sorted(f.props["source"] for f in kept)
    assert kept_src == ["mcpc", "osm", "same_prio", "usgs"]
    assert stats["njdep"] == {"kept": 0, "dropped": 1}
    assert stats["usgs"] == {"kept": 1, "dropped": 0}


def test_dedupe_records_bike_use_conflict():
    # NJSP says "no" (priority 20), the NJDEP copy of the same trail says "yes" (30): the
    # NJSP line is kept and carries the disagreement instead of silently losing it
    base = [(-74.34, 41.0), (-74.33, 41.0)]
    near = [(x, y + 5 * DLAT_PER_M) for x, y in base]
    sp = _feat("njsp", 20, base)
    sp.props.update(bike_use="no", name="Monks Trail")
    dep = _feat("njdep", 30, near)
    dep.props.update(bike_use="yes", name="Monks Trail")
    dep_u = _feat("usgs", 40, near)
    dep_u.props.update(bike_use="unverified", name="Monks")  # says nothing: not a conflict
    same = _feat("other", 40, near)
    same.props.update(bike_use="no", name="Monks")  # agrees: not a conflict
    kept, stats = dedupe([sp, dep, dep_u, same], 15, 0.8)
    assert [f.props["source"] for f in kept] == ["njsp"]
    assert kept[0].props["bike_use_conflicts"] == [
        {"source": "njdep", "bike_use": "yes", "name": "Monks Trail"}
    ]
    assert stats["njdep"]["dropped"] == 1


def test_notes_by_bike_use():
    to_m = Transformer.from_crs("EPSG:4326", "EPSG:32618", always_xy=True)
    src = {
        "id": "sp",
        "kind": "trail",
        "fetch": "arcgis",
        "fields": {"bike": {"field": "b", "map": {"Yes": "yes", "No": "no"}}},
        "notes_by_bike_use": {"no": "foot only"},
    }
    fc = {
        "features": [
            line_feature(-74.34, 41.0, -74.33, 41.0, b="No"),
            line_feature(-74.34, 41.01, -74.33, 41.01, b="Yes"),
        ]
    }
    got = layers.normalize(src, fc, (-74.5, 40.9, -74.1, 41.1), to_m, NULLS, [])
    assert [(f.props["bike_use"], f.props["note"]) for f in got] == [
        ("no", "foot only"),
        ("yes", None),
    ]


def test_repo_njsp_no_is_a_ban_only_on_state_land(settings):
    # NJSP biking_trl "No" = not designated; that closes the trail to bikes only where the
    # State Park Service rules apply, and the card says why instead of a bare "No bikes"
    cfg = layers.load_layers_config(settings.root)
    src = next(s for s in cfg["sources"] if s["id"] == "njsp")
    nulls = {str(x) for x in cfg["null_values"]}
    to_m = Transformer.from_crs("EPSG:4326", "EPSG:32618", always_xy=True)
    rows = [
        ("Yes", "State"),
        ("No", "State"),
        ("No", "County"),
        ("No", "Non Profit"),
        ("No", None),
        ("Yes", "County"),
    ]
    fc = {
        "features": [
            line_feature(
                -74.34, 41.0 + i * 0.001, -74.33, 41.0 + i * 0.001, biking_trl=b, ownership=o
            )
            for i, (b, o) in enumerate(rows)
        ]
    }
    got = layers.normalize(src, fc, (-74.5, 40.9, -74.1, 41.1), to_m, nulls, [])
    uses = [f.props["bike_use"] for f in got]
    assert uses == ["yes", "no", "unverified", "unverified", "unverified", "yes"]
    assert "N.J.A.C." in got[1].props["note"]
    assert all(f.props["note"] is None for i, f in enumerate(got) if i != 1)


def test_no_only_if_keeps_yes_everywhere():
    spec = {
        "field": "b",
        "map": {"Y": "yes", "N": "no"},
        "no_only_if": {"field": "own", "values": ["state"]},
    }
    flag = layers._map_flag
    assert flag(spec, {"b": "N", "own": "State"}, NULLS) == "no"  # case-insensitive
    assert flag(spec, {"b": "N", "own": "Private"}, NULLS) == "unverified"
    assert flag(spec, {"b": "Y", "own": "Private"}, NULLS) == "yes"


@pytest.mark.parametrize(
    "tag,want",
    [
        ("bicycle", ["bicycle"]),
        ("mtb", ["mtb"]),
        # shared trails carry several uses in one route tag; these were all missed before
        ("hiking;mtb", ["mtb"]),
        ("hiking;horse;bicycle", ["bicycle"]),
        ("hiking;bicycle,horse", ["bicycle"]),
        ("mtb;hiking;bicycle", ["mtb", "bicycle"]),
        ("hiking;horse;biking", ["bicycle"]),  # alias
        ("hiking;horse", []),
        ("bus", []),
        (None, []),
    ],
)
def test_bike_route_values(tag, want):
    aliases = {"biking": "bicycle", "bike": "bicycle"}
    assert layers.bike_route_values(tag, ["bicycle", "mtb"], aliases) == want


def test_osm_relations_multi_use_and_excluded(settings, tmp_path, monkeypatch):
    # pyrosm is replaced by a stub: no PBF parsing, only the matching / clipping / exclusion
    import pyrosm

    line = LineString([(-74.34, 41.0), (-74.33, 41.0)])
    rows = [
        {"id": 1, "route": "hiking;horse;bicycle", "tags": '{"name": "Laurel Pond Trail"}'},
        {"id": 2, "route": "hiking;mtb", "name": "Anomaly Trail", "tags": None},
        {"id": 3, "route": "hiking", "name": "Foot only", "tags": None},
        {"id": 4, "route": "bicycle", "name": "Planned", "tags": '{"state": "proposed"}'},
        {"id": 5, "route": "bicycle", "name": "Far", "tags": None},
    ]
    for r in rows:
        r["geometry"] = line if r["id"] != 5 else LineString([(-80, 35), (-79.9, 35)])

    class FakeGdf:
        empty = False

        def to_dict(self, orient):
            return rows

    class FakeOSM:
        def __init__(self, path):
            pass

        def get_data_by_custom_criteria(self, custom_filter, **kw):
            assert custom_filter == {"route": True}  # exact values would miss "hiking;mtb"
            return FakeGdf()

    monkeypatch.setattr(pyrosm, "OSM", FakeOSM)
    s = dataclasses.replace(settings, raw_dir=tmp_path, pbf_file="x.osm.pbf")
    s.pbf_path.write_bytes(b"")
    src = {"id": "osm", "routes": ["bicycle", "mtb"], "exclude": {"state": ["proposed"]}}
    fc = layers.load_osm_relations(src, s, (-74.5, 40.9, -74.1, 41.1))
    got = [
        (p["source_id"], p["name"], p["route"]) for p in (f["properties"] for f in fc["features"])
    ]
    assert got == [("r1", "Laurel Pond Trail", "bicycle"), ("r2", "Anomaly Trail", "mtb")]


def test_njdot_page_and_kml_names_can_differ(settings, tmp_path):
    s = dataclasses.replace(settings, root=tmp_path, raw_dir=tmp_path / "raw")
    src = {
        "id": "tours",
        "url": "https://example.test/kml/{kml}.kml",
        "page_url": "https://example.test/html/{page}.html",
        "tours": ["Same", {"page": "BrickSandyHook", "kml": "bricksandyhook"}],
    }
    f = FakeFetcher(
        kml={
            "https://example.test/kml/Same.kml": KML.encode(),
            "https://example.test/kml/bricksandyhook.kml": KML.encode(),
        }
    )
    fc = layers.load_njdot_source(src, s, (-75, 40, -74, 42), f, refresh=False)
    got = {p["source_id"]: p["url"] for p in (x["properties"] for x in fc["features"])}
    assert got == {
        "Same": "https://example.test/html/Same.html",
        "BrickSandyHook": "https://example.test/html/BrickSandyHook.html",
    }
    assert (s.layers_raw_dir / "tours" / "bricksandyhook.kml").exists()


def test_repo_njdot_tours_cover_the_index(settings):
    # every tour with a KML on NJDOT's list (application3/html/state.html, 2026-10): 25 of 27
    cfg = layers.load_layers_config(settings.root)
    src = next(s for s in cfg["sources"] if s["id"] == "njdot_tours")
    pages = [t["page"] if isinstance(t, dict) else t for t in src["tours"]]
    assert len(pages) == len(set(pages)) == 25
    assert {"GreatSwampRide", "CampgawCaper", "TheNorthShoreandMore", "JerseyCityHoboken"} <= set(
        pages
    )
    assert "{kml}" in src["url"] and "{page}" in src["page_url"]


def test_dedupe_partial_overlap_is_kept():
    # lower-priority line that only half follows the higher-priority one stays
    base = [(-74.34, 41.0), (-74.33, 41.0)]
    half = [(-74.335, 41.0 + 5 * DLAT_PER_M), (-74.325, 41.0 + 5 * DLAT_PER_M)]
    kept, stats = dedupe([_feat("a", 1, base), _feat("b", 2, half)], 15, 0.8)
    assert len(kept) == 2 and stats["b"]["kept"] == 1


# ---------- build in a temp root ----------
ARC_URL = "https://example.test/arcgis/rest/services/Trails/FeatureServer/0"
BAD_URL = "https://down.test/arcgis/rest/services/Gone/FeatureServer/0"
KML_URL = "https://example.test/kml/{tour}.kml"


@pytest.fixture
def tmp_settings(settings, tmp_path):
    cfg = {
        "user_agent": "test",
        "null_values": ["", "Unknown"],
        "dedupe": {"buffer_m": 15, "min_inside_fraction": 0.8},
        "overrides_file": "layer_overrides.yaml",
        "sources": [
            {
                "id": "arc",
                "label": "Test trails",
                "kind": "trail",
                "fetch": "arcgis",
                "url": ARC_URL,
                "priority": 10,
                "attribution": "Test",
                "fields": {
                    "source_id": "GID",
                    "name": ["NAME", "LONG_NAME"],
                    "park": "PARK",
                    "surface": "SURFACE",
                    **NJDEP_FIELDS,
                },
            },
            {"id": "down", "kind": "trail", "fetch": "arcgis", "url": BAD_URL, "priority": 20},
            {
                "id": "tours",
                "kind": "tour",
                "fetch": "njdot_kml",
                "url": KML_URL,
                "tours": ["Loop", "Missing"],
                "default_bike_use": "yes",
                "priority": 10,
            },
            {"id": "osm", "kind": "designated_route", "fetch": "osm_relations", "priority": 10},
            {"id": "off", "kind": "trail", "fetch": "arcgis", "url": ARC_URL, "enabled": False},
        ],
        "overlays": [{"id": "ov", "label": "Overlay", "type": "raster", "tiles": ["x"]}],
    }
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "layers.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (tmp_path / "config" / "layer_overrides.yaml").write_text(
        yaml.safe_dump({"overrides": [{"match": {"park": "Watershed"}, "bike_use": "restricted"}]}),
        encoding="utf-8",
    )
    return dataclasses.replace(
        settings,
        root=tmp_path,
        raw_dir=tmp_path / "raw",
        derived_dir=tmp_path / "derived",
        pbf_file="missing.osm.pbf",  # osm_relations must skip, not fail
    )


def _arc_pages(settings):
    lat, lon = settings.home_lat, settings.home_lon
    return [
        line_feature(
            lon,
            lat,
            lon + 0.01,
            lat,
            GID="a1",
            NAME="Quiet Path",
            BIKING="Y",
            MOUNTAIN_BIKING="N",
            SURFACE="Paved",
        ),
        line_feature(
            lon,
            lat + 0.01,
            lon + 0.01,
            lat + 0.01,
            GID="a2",
            NAME=None,
            LONG_NAME="Ridge Trail",
            BIKING="U",
            MOUNTAIN_BIKING="U",
            SURFACE="Unknown",
        ),
        line_feature(
            lon,
            lat + 0.02,
            lon + 0.01,
            lat + 0.02,
            GID="a3",
            NAME=None,
            PARK="Watershed",
            BIKING="U",
            MOUNTAIN_BIKING="U",
        ),
        # far outside the area: dropped by the clip
        line_feature(-80.0, 35.0, -79.9, 35.0, GID="far", NAME="Elsewhere", BIKING="Y"),
    ]


def test_build_layers_fake_fetcher_and_cache(tmp_settings):
    s = tmp_settings
    lat, lon = s.home_lat, s.home_lon
    kml = (
        KML.replace("-74.348122,41.152210", f"{lon},{lat}")
        .replace("-74.351334,41.153439", f"{lon - 0.01},{lat + 0.005}")
        .replace("-74.351067,41.153809", f"{lon - 0.02},{lat + 0.01}")
    )
    fetcher = FakeFetcher(
        pages={ARC_URL + "/query": _arc_pages(s)},
        kml={KML_URL.format(tour="Loop"): kml.encode()},
    )
    # BAD_URL is not in pages -> KeyError inside the fetcher -> source skipped with a warning
    res = build_layers(s, fetcher=fetcher)
    src = res["sources"]
    assert src["arc"]["kept"] == 3 and src["arc"]["status"] == "ok"
    assert src["down"]["status"].startswith("skipped")
    assert src["osm"]["status"].startswith("skipped")
    assert src["off"]["status"] == "disabled"
    assert src["tours"]["kept"] == 1
    fc = json.loads(s.layers_geojson_path.read_text("utf-8"))
    by_id = {f["properties"]["id"]: f["properties"] for f in fc["features"]}
    a1 = by_id["arc:a1"]
    assert a1["bike_use"] == "yes" and a1["surface"] == "Paved" and a1["kind"] == "trail"
    # 0.01 deg of longitude at 41 N is ~840 m; measured in EPSG:32618, not degrees
    assert 820 < a1["length_m"] < 860
    assert by_id["arc:a2"]["name"] == "Ridge Trail" and by_id["arc:a2"]["surface"] is None
    assert by_id["arc:a2"]["bike_use"] == "unverified"
    assert by_id["arc:a3"]["bike_use"] == "restricted"  # override by park
    assert by_id["arc:a3"]["name"] == "Unnamed trail (Watershed)"
    tour = by_id["tours:Loop"]
    assert (
        tour["kind"] == "tour"
        and tour["bike_use"] == "yes"
        and tour["name"] == "Greenwood Lake Loop"
    )
    for f in fc["features"]:
        g = f["geometry"]
        parts = g["coordinates"] if g["type"] == "MultiLineString" else [g["coordinates"]]
        for x, y in (pt for part in parts for pt in part):
            assert round(x, 6) == x and round(y, 6) == y
    # cached under data/raw/layers; a second build never touches the network
    assert (s.layers_raw_dir / "arc.geojson").exists()
    assert (s.layers_raw_dir / "tours" / "Loop.kml").exists()
    offline = FakeFetcher(fail=True)
    res2 = build_layers(s, fetcher=offline)
    assert res2["sources"]["arc"]["kept"] == 3 and res2["sources"]["tours"]["kept"] == 1
    assert all(BAD_URL in c[0] or "Missing" in c[0] for c in offline.calls)


def test_refresh_redownloads(tmp_settings):
    s = tmp_settings
    f1 = FakeFetcher(pages={ARC_URL + "/query": _arc_pages(s)[:1]})
    build_layers(s, fetcher=f1)
    f2 = FakeFetcher(pages={ARC_URL + "/query": _arc_pages(s)})
    assert build_layers(s, fetcher=f2)["sources"]["arc"]["kept"] == 1  # cache wins
    assert build_layers(s, fetcher=f2, refresh=True)["sources"]["arc"]["kept"] == 3


def test_failed_refresh_keeps_cached_data(tmp_settings):
    # `make layers REFRESH=1` during an outage must not wipe the browse layers
    s = tmp_settings
    lat, lon = s.home_lat, s.home_lon
    kml = KML.replace("-74.348122,41.152210", f"{lon},{lat}").replace(
        "-74.351334,41.153439", f"{lon - 0.01},{lat + 0.005}"
    )
    good = FakeFetcher(
        pages={ARC_URL + "/query": _arc_pages(s)},
        kml={KML_URL.format(tour="Loop"): kml.encode()},
    )
    first = build_layers(s, fetcher=good)["sources"]
    assert first["arc"]["kept"] == 3 and first["tours"]["kept"] == 1
    again = build_layers(s, fetcher=FakeFetcher(fail=True), refresh=True)["sources"]
    assert again["arc"]["kept"] == 3 and again["arc"]["status"] == "ok"
    assert again["tours"]["kept"] == 1
    fc = json.loads(s.layers_geojson_path.read_text("utf-8"))
    assert len([f for f in fc["features"] if f["properties"]["source"] == "arc"]) == 3
    # with no cache a failed fetch still skips the source (and never fails the build)
    assert again["down"]["status"].startswith("skipped")


# ---------- API ----------
@pytest.fixture
def browse_client(tmp_settings, monkeypatch):
    from quietloops import api

    monkeypatch.setattr(api, "load_settings", lambda: tmp_settings)
    monkeypatch.setattr(api, "_layers_cache", {"key": None, "index": None})

    def no_graph():
        raise AssertionError("browse endpoints must not load the routing graph")

    monkeypatch.setattr(api, "get_graph", no_graph)
    return TestClient(api.app)


def test_browse_empty_when_missing(browse_client):
    r = browse_client.get("/browse", params={"bbox": "-74.5,40.9,-74.1,41.1"})
    assert r.status_code == 200
    d = r.json()
    assert d["features"] == [] and "make layers" in d["hint"]
    s = browse_client.get("/browse/sources").json()
    assert s["built"] is False and {x["id"] for x in s["sources"]} >= {"arc", "tours"}


@pytest.mark.parametrize(
    "bbox",
    [
        "1,2,3",
        "a,b,c,d",
        "-74.1,40.9,-74.5,41.1",
        "-74.5,41.1,-74.1,40.9",
        "-200,0,10,10",
        "0,-95,10,10",
        "nan,0,1,1",
    ],
)
def test_browse_bbox_validation(browse_client, bbox):
    assert browse_client.get("/browse", params={"bbox": bbox}).status_code == 422


def test_browse_filters_and_sources(browse_client, tmp_settings):
    s = tmp_settings
    lat, lon = s.home_lat, s.home_lon
    kml = (
        KML.replace("-74.348122,41.152210", f"{lon - 0.05},{lat - 0.05}")
        .replace("-74.351334,41.153439", f"{lon - 0.06},{lat - 0.05}")
        .replace("-74.351067,41.153809", f"{lon - 0.07},{lat - 0.05}")
    )
    build_layers(
        s,
        fetcher=FakeFetcher(
            pages={ARC_URL + "/query": _arc_pages(s)},
            kml={KML_URL.format(tour="Loop"): kml.encode()},
        ),
    )
    around_home = f"{lon - 0.001},{lat - 0.001},{lon + 0.02},{lat + 0.03}"
    d = browse_client.get("/browse", params={"bbox": around_home}).json()
    assert {f["properties"]["id"] for f in d["features"]} == {"arc:a1", "arc:a2", "arc:a3"}
    # only the first trail line reaches this thin box
    thin = f"{lon - 0.001},{lat - 0.001},{lon + 0.02},{lat + 0.001}"
    assert [
        f["properties"]["id"]
        for f in browse_client.get("/browse", params={"bbox": thin}).json()["features"]
    ] == ["arc:a1"]
    wide = f"{lon - 0.1},{lat - 0.1},{lon + 0.1},{lat + 0.1}"
    tours = browse_client.get("/browse", params={"bbox": wide, "kinds": "tour"}).json()
    assert [f["properties"]["kind"] for f in tours["features"]] == ["tour"]
    arc = browse_client.get("/browse", params={"bbox": wide, "sources": "arc", "zoom": 12}).json()
    assert len(arc["features"]) == 3
    lim = browse_client.get("/browse", params={"bbox": wide, "limit": 2}).json()
    assert len(lim["features"]) == 2 and lim["truncated"] and lim["total"] == 4
    assert browse_client.get("/browse", params={"bbox": wide, "limit": 0}).status_code == 422
    src = browse_client.get("/browse/sources").json()
    assert src["built"] is True
    counts = {x["id"]: x["count"] for x in src["sources"]}
    assert counts["arc"] == 3 and counts["tours"] == 1 and counts["down"] == 0
    assert src["overlays"][0]["id"] == "ov"
    assert "trail" in src["kinds"] and "unverified" in src["bike_uses"]


def test_linkouts_config(settings):
    cfg = yaml.safe_load((settings.config_dir / "linkouts.yaml").read_text("utf-8"))
    ids = {x["id"] for x in cfg["linkouts"]}
    assert {"strava_heatmap", "trailforks", "osm_traces", "brouter"} <= ids
    for x in cfg["linkouts"]:
        assert x["url"].startswith("https://") and isinstance(x["verified"], bool)
    tf = next(x for x in cfg["linkouts"] if x["id"] == "trailforks")
    assert tf["url"] == "https://www.trailforks.com/map/?activitytype=1&z={z}&lat={lat}&lon={lon}"
