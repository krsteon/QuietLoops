# QuietLoops — progress

Personal low-stress cycling loop planner for one rider in Butler, NJ. Brief: `docs/BRIEF.md`.

## How to run (Windows: GnuWin32 make on PATH; macOS/Linux: GNU make)

```
py -3.12 -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"   # once
.venv/Scripts/python -m playwright install chromium                           # once, for screenshots
make build        # downloads NJ PBF + two USGS 3DEP tiles into data/raw (cached), builds data/derived (~2.5 min),
                  # then the trail/route layers (a layers failure only logs a warning)
make layers       # rebuild data/derived/layers.geojson only (~6 s cached); REFRESH=1 re-downloads sources
make check        # pytest + ruff, must exit 0
make demo         # ranked 10-mile loop candidates from home
make serve        # web UI on http://localhost:8000 (open from the phone over Tailscale)
make import FILES="ride.gpx export_123.zip"   # GPX/FIT/TCX/KML, folders, Strava archive -> data/library
make library      # list imported routes; `quietloops explain <id>` prints its What to expect
make screenshot   # Playwright captures into docs/screenshots/
```

Home and radius: `config/settings.toml`. Bans: `config/bans.geojson`. LTS rules: `config/lts_rules.yaml`.
User road bans/preferences from the UI: `config/user_prefs.json`.
Trail/route sources and overlays: `config/layers.yaml`; bike-use overrides:
`config/layer_overrides.yaml`; "Open this view in..." links: `config/linkouts.yaml`.
Route library / matching: `config/library.yaml`; explanation thresholds: `config/explain.yaml`.
Optional Ride with GPS connector: copy `config/secrets.example.toml` to `config/secrets.toml`
(gitignored) and add your own API key + auth token; without it RWGPS links become bookmarks.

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
- **Trails & routes browse layer** (`layers.py`, `make layers`): NJDEP Statewide Trails, NJ
  State Park Service, Morris County Park Commission and USGS trails (ArcGIS, paged, cached in
  `data/raw/layers/`), all 25 NJDOT touring-guide KMLs (3 reach the area) and OSM route
  relations whose route tag includes bicycle or mtb (also shared trails tagged
  hiking;mtb / hiking;horse;bicycle; proposed routes left out) from the cached PBF, normalized to one schema (bike_use yes / unverified / no / restricted, metric
  length), deduped across sources (15 m buffer in EPSG:32618) and written to
  `data/derived/layers.geojson` for home +- 15 mi: MCPC 1870, NJSP 696, NJDEP 922, USGS 546,
  OSM routes 36, NJDOT tours 3 features (5275 duplicates dropped: NJSP 5, NJDEP 1768, USGS
  3502; 4048 is the USGS in-area count). NJSP "No" (not designated for bikes) is "no bikes"
  with the state park rule as the card note on state land only (31 county / private /
  non-profit trails are "not stated"); NJDEP N + MTB U stays "no". When a dropped duplicate
  states a different bike status, the card says "Sources disagree: ...". A refresh whose
  download fails keeps the cached copy. `GET /browse?bbox=` serves
  features in view (zoom-simplified, 6-dp coords, limit cap, 422 on bad bbox, empty + hint
  when not built), `GET /browse/sources` the legend metadata, `GET /linkouts` the link list;
  none of them load the graph. UI "Trails" tab: master toggle, "Also on the other tabs"
  switch (off by default: trails draw in the Trails tab only, and the map legend gains a
  "trails" key whenever they are drawn), per-source chips with counts,
  overlay toggles (Waymarked cycling/MTB, CyclOSM, OSM US trails vector), lines coloured by
  bike status fetched on map move (300 ms debounce); tap a line for a card (source, surface,
  length, bike status, credit) with "Plan a loop through here" (must-visit point for the loop
  generator). "Open this view in..." (map button + Trails tab) opens Strava heatmap, Ride with
  GPS, Trailforks, Komoot, Waymarked, OSM + GPS traces, CyclOSM, Garmin, cycle.travel or
  BRouter at the current view (dialog: close button at the top, Escape closes, footer always
  in view). Map credits follow the layers drawn: a full line on desktop, the (i) button above
  the bottom sheet on phones. The trail card is panned fully into view (edges and sheet);
  "Plan a loop through here" scrolls the Loops sheet to the "Through:" chip and candidates.
- **Route library + "What to expect"** (`library.py`, `matching.py`, `explain.py`): import GPX,
  FIT, TCX, KML/KMZ, .gz, zips and the Strava archive (cycling activity types only) into
  `data/library/` (gitignored, deduped by sha256), from the CLI (`make import`) or the UI
  "Library" tab (routes listed first; a fold-out import form with a file picker that works
  with iPhone Files, drag-and-drop on desktop, paste a link). Damaged files (truncated .gz,
  corrupt zip members, bad KML) are counted skips, never a failed archive. Geometry lives in
  `data/library/lines/<id>.json`, so a 500-ride Strava archive imports in ~15 s; dates are
  local at home (`[home].timezone`). Ride with GPS links import through the official API v1 only with the rider's own key
  in `config/secrets.toml`; every other link is a bookmark with an export hint, never fetched.
  An imported track is map-matched in order onto the graph (~0.2 s per 10 mi; a generated
  loop exported as GPX re-matches 100 %) into the same Route stats as generated loops, with
  match quality and gaps where the track leaves the 10-mile graph. Every route (generated,
  manual, imported) gets a one-line summary and mile-marked notes: busy stretches by road
  and LTS with the posted speed limit (or "~45 mph assumed for a primary road" when OSM has
  no maxspeed tag, which is most county roads), banned roads, major crossings, climbs, unpaved, gaps; shown as
  "What to expect" in the route card (tap a note to highlight the stretch). Matched tracks
  with gaps export one GPX `<trkseg>` per piece. Library tracks are drawn in the Library and
  Trails tabs only ("My tracks on the map" switch = "My library" chip), not over loop
  planning. Endpoints: `POST /library/import`
  (raw body + `?filename=`, 60 MB cap), `POST /library/import-url`, `GET /library`,
  `GET|DELETE /library/{id}`, `POST /library/{id}/match` (503 without a graph); `/route` and
  `/loops` responses carry `explain`.
- **Tests** (`make check`, 162 passed, 1 skipped): library parsers (GPX segments, TCX
  whitespace / missing positions, an in-test FIT encoder, KML/KMZ, gz, zips), dedupe, Strava
  archive filtering, links (RWGPS without a key, with a fake connector, other sites never
  fetched), /library API (size cap, 422, 503 without graph, browse bbox), explain notes on a
  synthetic road (grouping, thresholds from config, mile markers, crossing, summary), ordered
  matching incl. gaps, and a GPX round trip on the real graph; dropped out-and-back pieces,
  recording gaps + GPX segments, damaged archive members, one index write per archive,
  local dates, zoom-simplified / clipped / limited library browse, posted vs assumed speeds; earlier:
  browse layers (ArcGIS paging + field mapping with a
  fake fetcher, NJDEP 'U' -> unverified, overrides, KML parse, metric dedupe, cache-first
  build + refresh, failed refresh keeps the cache, NJSP "No" by ownership, bike vs MTB flag
  precedence, dedupe disagreement notes, multi-use OSM route tags + proposed excluded, NJDOT
  page vs KML names, /browse validation/filtering/empty, /browse/sources, link-out config); LTS table, tile math, graph connectivity, ban edges,
  one-way directedness, geometry orientation, mirrored gain, crossing connectors, routing
  (crossing without violation, via order, stats, user bans, stress cap), loops (count/window/
  bans/speed/out-and-back/dedupe/must-visit), GPX round-trip, track matcher, API endpoints
  (incl. 422 on bad input). Fixture map-match tests skip because `fixtures/` is empty here.
- **Screenshots** (`make screenshot`): 01-04 as before, plus 05 trails browse, 06 trail card,
  07 loop through a tapped trail, 08 "Open this view in..." sheet, phone and desktop; the
  script asserts trail features rendered and every link placeholder was filled, the trail
  card is not clipped, trails are hidden on the Loops tab, the "Through:" chip is in view,
  the dialog's close buttons are visible and Escape closes it, a wrapped world copy gives a
  valid /browse box, credits placement, and overlays draw under the trail highlight. 09 imports a
  GPX of the first 10-mile loop through the Library tab file picker into an empty temporary
  library (`QUIETLOOPS_LIBRARY_DIR`; asserts "imported 1" and that the library layer draws
  it; the entry is deleted after each size, the rider's `data/library` is never used), 10 matches it and shows What to expect with a tapped note
  highlighted (asserts match quality > 0.95).
- **Review**: a fresh subagent reviewed the build against the brief; its three high-severity
  findings (one-way streets, reversed edge geometry, crossing connectors banned) and five
  medium/low ones were fixed and adversarially re-verified (see DECISIONS.md 20–22).

## What is missing / stubbed

- Library dedupe is by file bytes: the same ride exported by two apps is two entries.
- Matching honours one-way streets (riding against one shows as a detour / lower quality) and
  only knows routable graph edges, so rides on trails or paths not in the graph show as gaps.
- Ride with GPS connector is untested against the live API (no key on this machine); the
  request format is from the published OpenAPI spec.
- The library is not yet used to pick "roads I know" for routing (Phase 4 idea).

- Loops through a far must-visit point overshoot the distance (Tourne County Park, 8 mi
  away: first candidate 28.9 mi for a 23-mile target).
- Browse-layer source data is cached forever; `make layers REFRESH=1` is manual (NJDEP edits
  the layer a few times a year). Pequannock override only reaches features with a park field.
- NJDOT tours: only 3 of the 25 KMLs reach home +- 15 mi (Great Swamp Ride is 2 mi south of
  the box); two tours (High Point to Cape May, East Coast Greenway) are PDF only. Six New
  York MTB/hiking relations Waymarked shows near Sterling Forest are not in the NJ extract.
- Ride with GPS and Garmin link-outs open at their own default view (no position parameter);
  the Komoot and cycle.travel position formats are unverified (DECISIONS.md 29).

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

1. "Roads I know": mark edges ridden in `own_ride` library entries (the matcher already gives
   them) as a layer and an optional routing preference; name the browse-layer trails an
   imported track uses in What to expect; geometric near-duplicate detection on import.
2. Serve the stress layer as vector tiles (tippecanoe/PMTiles) or split by zoom so the phone
   loads in <2 s; add Protomaps PMTiles basemap for offline use (and local glyphs).
3. Loop generator: honour far must-visit points closer to the target distance (place the
   other vias relative to the must-visit point rather than home); penalize left turns onto
   LTS 3-4 and count only true major-road crossings.
4. Copy the seven `butler-loop-*.gpx` rides into `fixtures/` and run `make check`; tune
   `config/lts_rules.yaml` / `bans.geojson` from any failures. Expose `morning_commute` and
   `avoid_unpaved` in the UI; NJDOT AADT join (Phase 4.1).
5. Browse layers: snap trail endpoints to the graph so bike-legal trails (yes) can become
   routable connectors, and add a "refresh if older than N days" option for the cached
   sources.

Future option (logged, not planned for this run): GraphHopper/Docker for routing.
