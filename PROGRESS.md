# QuietLoops — progress

Personal low-stress cycling loop planner for one rider in Butler, NJ. Brief: `docs/BRIEF.md`.

## How to run (Windows: GnuWin32 make on PATH; macOS/Linux: GNU make)

```
py -3.12 -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"   # once
.venv/Scripts/python -m playwright install chromium                           # once, for screenshots
make build        # downloads NJ PBF + two USGS 3DEP tiles into data/raw (cached), builds data/derived (~2.5 min)
make check        # pytest + ruff, must exit 0
make demo         # ranked 10-mile loop candidates from home
make serve        # web UI on http://localhost:8000 (open from the phone over Tailscale)
make screenshot   # Playwright captures into docs/screenshots/
```

Home and radius: `config/settings.toml`. Bans: `config/bans.geojson`. LTS rules: `config/lts_rules.yaml`.
User road bans/preferences from the UI: `config/user_prefs.json`.

## What works

- **Phase 1 — data + stress map**: pyrosm reads the Geofabrik NJ extract inside home ± 10 mi
  (works up to 25), osmnx simplification, LTS 1–4 per edge from a YAML rule table, penalty
  weights (LTS ×1/1.15/2.5/6, bans ×1000), bans matched by polygon + name (Hamburg Tpk,
  58 directed edges) and by ref (NJ 23, 1068 edges), elevation from USGS 3DEP 1/3" tiles
  (per-vertex, gain/loss/max grade per edge), `data/derived/stress.geojson` export,
  `quietloops stats`. 10-mile radius: 46k nodes, 111k routable directed edges.
- **Phase 2 — routing + loops**: Dijkstra on scipy CSR with per-request weights (hill
  tolerance, stress cap, user bans/preferences, re-use penalty); ordered via-points; route
  stats (distance, gain, max grade, miles per LTS, banned-road violations, unpaved miles,
  major-road crossings, repeated fraction), merged turn list (same-name merge, <30 m stubs
  dropped). Loop generator: 12 bearings × (lollipop + 3 triangle shapes) with rescaling,
  k-nearest-via refinement and a stretch pass, scored and explained, Jaccard-deduped; also
  out-and-back mode, preferred bearing and must-visit points. 5/10/15-mile requests return
  ≥3 candidates within ±10 % in 3–8 s. GPX 1.1 export with elevation + turn waypoints.
- **Phase 3 — web UI** (`web/`, MapLibre GL, OSM raster tiles, no build step): LTS-colored
  stress layer, home marker, hatched-red bans, loop panel (distance/hills/stress cap/shape/
  direction, candidates with LTS bars, mini profiles, reasons), route card (stats, violations
  in red, elevation profile with hover + map marker, turn list, GPX export), manual mode
  (tap to add via-points, drag to move, long-press/right-click to delete, live re-route),
  tap a road to ban/prefer it (persisted via `/prefs`). Bottom sheet on phones, side panel
  on desktop. Playwright script captures both sizes.
- **Tests** (`make check`): LTS table, tile math, graph connectivity, ban edges, routing
  (violations, via order, stats, user bans, stress cap), loops (count/window/bans/speed/
  out-and-back/dedupe/must-visit), GPX round-trip, API endpoints. Fixture map-match tests
  skip because `fixtures/` is empty on this machine.

## What is missing / stubbed

- No reference GPX rides were available (`~/Downloads/butler-loops` absent), so the ban
  geometry has not been validated against real rides; the matcher and the test exist.
- Phase 4 items not started: NJDOT AADT join, hour-of-day toggle (a `morning_commute` pref
  exists in the weights but has no UI control), "roads I know" layer, PMTiles basemap.
- `stress.geojson` is ~24 MB; fine on desktop, slow first load on a phone.
- Elevation sampling is nearest-cell (10 m); max-grade values are noisy on short edges.
- Crossing count treats any node shared with a trunk/primary way as a crossing (includes
  T-junctions where the route only touches the major road).

## Next five steps

1. Serve the stress layer as vector tiles (tippecanoe/PMTiles) or split by zoom so the phone
   loads in <2 s; add Protomaps PMTiles basemap for offline use.
2. Copy the seven `butler-loop-*.gpx` rides into `fixtures/` and run `make check`; tune
   `config/lts_rules.yaml` / `bans.geojson` from any failures.
3. Expose `morning_commute` and `avoid_unpaved` in the UI; add the NJDOT AADT join as an
   optional stress input (Phase 4.1).
4. Smooth the elevation profile (moving average over ~50 m) before computing max grade and
   rendering; show grade coloring on the drawn route.
5. Loop quality: penalize left turns onto LTS 3–4 roads and count only true crossings
   (route continues on the other side of the major road). Consider igraph/contraction if
   the 25-mile radius is used (build is ~2.5 min at 10 mi; routing scales with graph size).

Future option (logged, not planned for this run): GraphHopper/Docker for routing.
