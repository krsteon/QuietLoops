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

Another machine (macOS): `python3.12 -m venv .venv && make install`, then `make build` (re-downloads
`data/raw`, which is not in git). Claude Code chat history for this project lives in `claude-sync/project`:
`bash claude-sync/sync.sh import` after pulling, `bash claude-sync/sync.sh export` before committing.

## What works

- **Phase 1 — data + stress map**: pyrosm reads the Geofabrik NJ extract inside home ± 10 mi
  (works up to 25), osmnx simplification, LTS 1–4 per edge from a YAML rule table, penalty
  weights (LTS ×1/1.15/2.5/6, bans ×1000), bans matched by polygon + name (Hamburg Tpk,
  42 directed edges) and by ref (NJ 23, 490 edges), elevation from USGS 3DEP 1/3" tiles
  (per-vertex, gain/loss/max grade per edge, geometry oriented u->v), one-way streets
  honoured (`oneway`, `oneway:bicycle`), few-metre banned stubs at intersections kept as
  crossings, `data/derived/stress.geojson` export, `quietloops stats`. 10-mile radius:
  45.5k nodes, 104.6k routable directed edges, build ~2.3 min.
- **Phase 2 — routing + loops**: Dijkstra on scipy CSR with per-request weights (hill
  tolerance, stress cap, user bans/preferences, re-use penalty); input points snap to the
  nearest routable edge; ordered via-points; route
  stats (distance, gain, max grade, miles per LTS, banned-road violations, unpaved miles,
  major-road crossings, repeated fraction), merged turn list (same-name merge, <30 m stubs
  dropped, u-turn entry at out-and-back turnarounds). Loop generator: 12 bearings ×
  (lollipop + 3 triangle shapes) with rescaling, then k-nearest-via refinement, shape
  diversity (asymmetric triangles, re-use variants) and a stretch pass, all until N
  Jaccard-distinct candidates sit inside ±10 %; scored and explained; also out-and-back
  mode (avoids one-way roads outbound), preferred bearing and must-visit points. 10-mile
  requests return 5 candidates in ~3.5 s; 15-mile ~5 s; 5-mile needs every pass and takes
  ~13 s because the quiet network near home is thin. GPX 1.1 export with elevation + turn
  waypoints.
- **Phase 3 — web UI** (`web/`, MapLibre GL, OSM raster tiles, no build step): LTS-colored
  stress layer, home marker, hatched-red bans, loop panel (distance/hills/stress cap/shape/
  direction, candidates with LTS bars, mini profiles, reasons), route card (stats, violations
  in red, elevation profile with hover + map marker, turn list, GPX export); the drawn
  route is coloured by LTS class per segment (banned stretches dashed), road names labelled
  along roads above the route from zoom 13.5, manual mode
  (tap to add via-points, drag to move, long-press/right-click to delete, live re-route),
  tap a road to ban/prefer it or add a via-point there (persisted via `/prefs`). Bottom
  sheet on phones, side panel on desktop; map recentres on the configured home. The stress
  layer is fetched once and served gzip-compressed. Playwright script captures both sizes
  and asserts the manual route is a new route through the clicked points.
- **Tests** (`make check`, 71 passed): LTS table, tile math, graph connectivity, ban edges,
  one-way directedness, geometry orientation, mirrored gain, crossing connectors, routing
  (crossing without violation, via order, stats, user bans, stress cap), loops (count/window/
  bans/speed/out-and-back/dedupe/must-visit), GPX round-trip, track matcher, API endpoints
  (incl. 422 on bad input). Fixture map-match tests skip because `fixtures/` is empty here.
- **Review**: a fresh subagent reviewed the build against the brief; its three high-severity
  findings (one-way streets, reversed edge geometry, crossing connectors banned) and five
  medium/low ones were fixed and adversarially re-verified (see DECISIONS.md 20–22).

## What is missing / stubbed

- No reference GPX rides were available (`~/Downloads/butler-loops` absent), so the ban
  geometry has not been validated against real rides; the matcher and the test exist.
- Phase 4 items not started: NJDOT AADT join, hour-of-day toggle (a `morning_commute` pref
  exists in the weights but has no UI control), "roads I know" layer, PMTiles basemap.
- `stress.geojson` is ~24 MB; fine on desktop, slow first load on a phone.
- Elevation sampling is nearest-cell (10 m); max-grade values are noisy on short edges.
- Crossing count treats any node shared with a trunk/primary way as a crossing (includes
  T-junctions where the route only touches the major road).
- 5-mile loop requests take ~13 s (10-mile: ~3.5 s); the short-loop passes could stop
  earlier with a smarter distance model.
- 25-mile radius: the pipeline handles it (4 elevation tiles, `make build --radius`), but the
  single-file stress layer would be ~6× larger; not exercised in this run.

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
