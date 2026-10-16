# QuietLoops — overnight build brief

You are building **QuietLoops**, a personal cycling route planner for one rider who lives in Butler, NJ. It maps every road within a radius of home, scores each road for car-traffic stress, and generates ride loops from the front door that stay on low-stress roads, honoring the rider's own bans, preferences and waypoints. It is a local web app (Python backend + browser map) that will later be opened from an iPhone over the rider's Tailscale network, so everything must work as a plain web page, no native code.

This is an unattended overnight run. Work autonomously, decide things yourself, and leave a clear trail. Nobody will answer questions until morning.

## Operating rules

1. **Never stop to ask.** When something is ambiguous, pick the option that keeps the prototype moving, write the decision and the reason in `DECISIONS.md`, and continue.
2. **Commit early and often** (`git commit` only; never push). Small commits with real messages. The repo must be in a working, committed state at the end of every phase.
3. **Keep `PROGRESS.md` current**: what works, how to run it, what is missing, what you would do next. Update it at the end of every phase and whenever you change direction.
4. **No paid APIs, no API keys, no accounts.** Everything must run from downloaded open data and free, keyless services. Cache every download under `data/raw/` and never re-download if the file exists.
5. **Do not depend on the Overpass API** for the core pipeline (it was down for hours today). Use the Geofabrik PBF extract. Overpass may only be an optional convenience.
6. **Fallbacks beat perfection.** If a library or data source fails after two honest attempts, use the listed fallback, note it in `DECISIONS.md`, and move on.
7. **Verify with evidence.** Every phase ends with a check you ran and whose output you can show: tests, a CLI command, a screenshot. "Looks done" is not done.
8. **Stay in scope.** No auth, no multi-user, no deployment, no native app, no Strava/Garmin integration beyond GPX export in this run.
9. **Use subagents for research or long file reads** so the main context stays clean. Before declaring the prototype complete, have a fresh subagent review the diff against this brief and fix real gaps (not style).
10. Prefer `uv` for Python environments if available, otherwise `python -m venv`. Pin dependencies in `pyproject.toml`.

## The rider's constraints (these are product requirements)

- Home is at `HOME_LAT=40.9944`, `HOME_LON=-74.3350` (Butler, NJ). Put it in `config/settings.toml`, never hardcode it elsewhere. Default radius 10 miles; must work up to 25.
- Banned by default (ship these in `config/bans.geojson` as polygons or named-road rules):
  - Paterson-Hamburg Turnpike (CR 694) between Bloomingdale center (around 41.0078, -74.3380) and Riverdale (around 40.9900, -74.3030). Crossing it is fine; riding along it is not.
  - Riding *along* NJ 23 anywhere. Crossing it at an intersection is fine.
- Tolerated in short doses: Main St / CR 511 through Butler and Bloomingdale, Boonton Ave near the Route 23 crossing, Kiel Ave. The scoring must express "short stretch OK, long stretch bad", so penalties should scale with length on a stressful road, and the UI must report how many miles of each stress class a route uses.
- Climbs are fine. Hills are a preference slider, not a ban.
- Rides are loops or out-and-backs starting and ending at home: typical targets 5, 10, 15 miles.
- Known-good reference rides exist as GPX in `fixtures/` (seven files named `butler-loop-*.gpx`, copied from `~/Downloads/butler-loops/` if present; if the folder is missing, skip the fixture-based tests and note it). Your router, with default settings, should be able to reproduce routes of similar character: none of them use the banned Hamburg stretch, none ride along NJ 23, and all are 5–13 miles.

## Architecture (decide details yourself, keep this shape)

```
quietloops/
  config/            settings.toml, bans.geojson, lts_rules.yaml
  data/raw/          downloaded PBF + elevation tiles (gitignored, cached)
  data/derived/      graph.pkl / parquet, stress.geojson, elevation cache (gitignored, rebuildable)
  src/quietloops/
    ingest.py        PBF -> cycling network edges (pyrosm; fallback osmnx graph_from_xml)
    stress.py        per-edge Level of Traffic Stress (LTS 1-4) + penalty weights
    elevation.py     sample elevation for nodes, cumulative gain, grades
    graph.py         networkx/igraph graph with per-edge cost = f(length, stress, grade, bans, user prefs)
    routing.py       point-to-point quiet routing; via-points; U-turn/backtrack handling
    loops.py         loop generator (see below)
    gpx.py           GPX 1.1 export with elevation
    api.py           FastAPI app: /stress.geojson, /route, /loops, /gpx, /prefs, /bans
    cli.py           `quietloops build`, `quietloops loops --distance 10`, `quietloops route ...`
  web/               index.html + app.js (MapLibre GL or Leaflet), no build step required
  tests/             pytest
  fixtures/          reference GPX
  docs/screenshots/  Playwright captures of the running UI
  PROGRESS.md  DECISIONS.md  CLAUDE.md  Makefile
```

Keep the frontend a static page served by FastAPI. No bundler. Phone-friendly layout from the start (large tap targets, map fills the screen, controls in a drawer).

## Phase 1 — data and stress map (do this first, make it solid)

1. Download `https://download.geofabrik.de/north-america/us/new-jersey-latest.osm.pbf` into `data/raw/`. Read it with **pyrosm** using a bounding box = home ± radius (compute it; don't hardcode). Build the cycling network (`network_type="cycling"` plus residential/unclassified/tertiary/secondary/primary/cycleway/track with `bicycle!=no`; exclude motorway/trunk for riding, but keep trunk/primary geometry available for drawing and for crossing detection). Fallback: osmnx `graph_from_xml` on an osmium-clipped file, or Overpass as last resort.
2. Compute **Level of Traffic Stress (1–4)** per edge from OSM tags, following the Bike Ottawa / PeopleForBikes BNA approach: highway class, `maxspeed` (default by class when missing: residential 25 mph, tertiary 35, secondary 40, primary 45 in NJ suburbs), `lanes` (default 2), `cycleway*`, `shoulder`, `surface`, `oneway`, `parking`. Put the rules in `config/lts_rules.yaml` so they can be tuned without code changes. Separated paths/cycleways = LTS 1. Residential = LTS 1–2. Tertiary two-lane 35 mph without shoulder = LTS 3. Secondary/primary multi-lane or ≥40 mph = LTS 4.
3. Add a **per-edge penalty weight** = length × multiplier(LTS) × multiplier(bans) × multiplier(user prefs). Default multipliers: LTS1 ×1.0, LTS2 ×1.15, LTS3 ×2.5, LTS4 ×6. A ban is ×1000 (effectively impassable but still routable if literally nothing else exists, so the router never returns "no route"; instead it reports the violation loudly).
4. Elevation: sample node elevations from USGS 3DEP 1/3 arc-second GeoTIFFs. Compute which 1°×1° tiles cover the bbox (home needs both `n41w075` and `n42w075`); the staged-product URL pattern is `https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/13/TIFF/current/{tile}/USGS_13_{tile}.tif` — verify the URL responds before relying on it. Each tile is a few hundred MB; cache them. Fallback: the `elevation` package (SRTM 30 m) or the public Valhalla `height` endpoint at `https://valhalla1.openstreetmap.de/height` in batches. Store node elevation in the graph; compute edge grade.
5. Export `data/derived/stress.geojson` (edges with lts, weight multiplier, name, class, maxspeed, surface, grade) and a `make build` target that rebuilds everything from cache.
6. Tests: LTS rule table on a dozen synthetic edges; bbox tile computation; graph connectivity (home node is in the largest component); the banned Hamburg stretch edges exist and carry the ban multiplier.

**Phase 1 acceptance:** `make build` completes from a clean `data/derived/`, `pytest tests/test_stress.py tests/test_ingest.py` passes, and a quick CLI (`quietloops stats`) prints edge counts by LTS class for the 10-mile radius. Commit.

## Phase 2 — routing and loop generation

1. Point-to-point quiet routing with Dijkstra/A* on the penalized weights, with optional **via-points** (ordered), returning geometry, distance, gain, per-LTS mileage, list of banned-road violations, and a merged turn list (street name, distance). Snap input coordinates to the nearest routable edge.
2. **Loop generator** (`loops.py`), the core feature. Implement a deterministic, explainable method rather than something clever:
   - Input: target distance D, hill tolerance (0–1), stress cap (max LTS allowed without heavy penalty), optional preferred bearing, optional must-visit points, optional "avoid repeating roads" strength.
   - Method: pick K candidate bearings (e.g., every 30°). For each, place two or three via-points at roughly D/3 and 2D/3 along a rough triangle/arc, snapped to LTS≤2 edges where possible; route home → via1 → via2 → home with the penalized graph; add a **re-use penalty** on edges already in the outbound leg so the return leg differs (loops, not out-and-backs) unless the user asked for out-and-back; dedupe candidates by edge-set Jaccard similarity.
   - Score candidates: distance error vs D, weighted stress miles, climbing vs tolerance, fraction of repeated edges, number of trunk/primary crossings. Return the top N (default 5) with all stats and the reasons they scored as they did.
   - Also implement **out-and-back** mode (home → far point → home on the same roads) because some of the best quiet roads here are dead-end valleys.
3. Performance target: a 10-mile loop request returns ≤ 5 candidates in under 10 seconds on a laptop for the 10-mile radius graph. If Python is too slow, switch the core to `igraph` or `scipy.sparse.csgraph`; do not reach for Docker/GraphHopper in this run (log it as a future option in `PROGRESS.md`).
4. GPX export (track with elevation, plus the turn list as waypoints), file named after the loop.
5. Tests: routes respect bans (a route from Bloomingdale to Riverdale reports a violation and the UI label says so); via-point ordering; loop generator returns ≥3 candidates within ±10% of D for D = 5, 10, 15; no candidate rides along NJ 23; fixture check: for each `fixtures/*.gpx`, map-match the track to graph edges and assert zero banned-edge miles (this validates the ban geometry, not the generator).

**Phase 2 acceptance:** `quietloops loops --distance 10` prints ≥3 ranked candidates with distance, gain, LTS mileage breakdown and turn count; `pytest` passes; GPX files open in a GPX validator (`gpxpy` round-trip). Commit.

## Phase 3 — the web UI (phone-first)

Screens, all on one page:
- **Map** (MapLibre GL or Leaflet; OSM raster tiles are fine for the prototype) with the stress layer colored by LTS (1 green → 4 red), home marker, bans drawn hatched red.
- **Loop panel**: distance slider (3–30 mi), hill tolerance, stress cap, loop vs out-and-back, bearing wheel (optional), "Generate" → candidates list with stats and a mini elevation profile; tap a candidate to draw it; "Export GPX".
- **Manual mode**: tap the map to add ordered via-points; the route re-routes through them on quiet roads; drag to move; long-press to delete. Tap a road segment to **ban it** or **prefer it** (persisted to `config/user_prefs.json` through `/prefs`), with the route recomputing live. This is the "autorouter + user input" hybrid the rider asked for.
- **Route card**: distance, gain, max grade, miles by LTS class, banned-road violations in red, turn list, elevation profile with hover.
- Everything must work with touch at 390 px width. No horizontal scroll.

Verification: write a Playwright script (`make screenshot`) that starts the server, loads the page at 390×844 and 1280×800, generates a 10-mile loop, selects the first candidate and saves screenshots to `docs/screenshots/`. Look at the screenshots yourself and fix what is broken (overlaps, empty map, unreadable labels) before calling the phase done.

**Phase 3 acceptance:** screenshots show the stress map and a drawn loop with its stats; the manual via-point flow works in Playwright (click adds a point, route updates); `make check` (pytest + ruff) exits 0. Commit.

## Phase 4 — if there is time (in this order)

1. Join NJDOT AADT volumes onto edges (NJDOT publishes an AADT ArcGIS feature service; FHWA HPMS has the same statewide) and add AADT as an optional stress input with a toggle. Keep it off by default if the join is noisy.
2. Hour-of-day awareness: a "morning commute" toggle that raises the multiplier on LTS 3–4 county roads.
3. "Roads I know" layer: import the rider's past rides (GPX folder) and show ridden edges; option to treat ridden roads as trusted.
4. Protomaps PMTiles basemap for offline use.

## Done means

- `make build`, `make check`, `make demo` (prints 10-mile loop candidates) and `make screenshot` all work from a fresh clone with cached data.
- `PROGRESS.md` explains how to run it in under 10 lines, lists what works, what is stubbed, and the top five things to do next.
- `DECISIONS.md` lists every judgment call you made.
- Everything is committed. Nothing is pushed.

## Hints

- pyrosm: `OSM(pbf_path, bounding_box=[minx, miny, maxx, maxy])`, then `get_network(network_type="cycling", nodes=True)` and `to_graph(...)`. Keep the raw tags.
- Use projected coordinates (EPSG:32618, UTM 18N) for lengths and buffers; WGS84 only for display and GPX.
- Snap bans by geometry (buffer the ban polyline 15 m and mark intersecting edges) and by name/ref as a second check; log how many edges each ban matched so a typo doesn't silently ban nothing.
- Turn lists: merge consecutive edges with the same name; drop sub-30 m stubs.
- When the loop generator produces ugly shapes, the usual culprits are via-points snapped onto dead ends or onto LTS 4 roads; prefer snapping to LTS≤2 edges with degree ≥ 2.
