# QuietLoops — progress

Personal low-stress cycling loop planner for one rider in Butler, NJ. Brief: `docs/BRIEF.md`.

## How to run (Windows: GnuWin32 make on PATH; macOS/Linux: GNU make)

```
py -3.12 -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"   # once
.venv/Scripts/python -m playwright install chromium                           # once, for screenshots
make build        # downloads NJ PBF + two USGS 3DEP tiles into data/raw (cached), builds data/derived (~2.5 min),
                  # then the trail/route layers (a layers failure only logs a warning)
make layers       # rebuild data/derived/layers.geojson only (~6 s cached); REFRESH=1 re-downloads sources
                  # (build and layers also write data/derived/carfree.json, the car-free classes)
make carfree      # car-free report: miles by class / reason within 5 and 10 mi, top networks,
                  # closed miles by reason, agency "no" that yielded to OSM
make check        # pytest + ruff, must exit 0
make demo         # ranked 10-mile loop candidates from home (car-free miles + trail options per
                  # candidate; `quietloops loops --carfree 0|0.5|1`, default 0.5 = Prefer)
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
Car-free classes, routing discounts, loop bonus and tap-in thresholds / wording:
`config/carfree.yaml` (per-way fixes go in its `overrides`).
Optional Ride with GPS connector: copy `config/secrets.example.toml` to `config/secrets.toml`
(gitignored) and add your own API key + auth token; without it RWGPS links become bookmarks.

Another machine (macOS): `python3.12 -m venv .venv && make install`, then `make build` (re-downloads
`data/raw`, which is not in git). Claude Code chat history for this project lives in `claude-sync/project`:
`bash claude-sync/sync.sh import` after pulling, `bash claude-sync/sync.sh export` before committing.

## What works

- **Phase 1 — data + stress map**: pyrosm reads the Geofabrik NJ extract inside home ± 10 mi
  (works up to 25), osmnx simplification (access, MTB / hiking grade and trail-state tags
  kept and split on, so a rail-trail never merges into singletrack), LTS 1–4 per edge from a YAML rule table, penalty
  weights (LTS ×1/1.15/2.5/6, bans ×1000), bans matched by polygon + name (Hamburg Tpk,
  42 directed edges) and by ref (NJ 23, 490 edges), elevation from USGS 3DEP 1/3" tiles
  (per-vertex, gain/loss/max grade per edge, geometry oriented u->v), one-way streets
  honoured (`oneway`, `oneway:bicycle`), few-metre banned stubs at intersections kept as
  crossings, `data/derived/stress.geojson` export, `quietloops stats`. 10-mile radius:
  45,564 nodes, 110,585 edges (104,675 routable directed), `make build` ~1 min here with
  cached elevation (48 s graph + 6 s layers).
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
- **Car-free paths** (`carfree.py`, `config/carfree.yaml`, DECISIONS 56–71): every routable
  edge is classed from OSM tags plus agency trail data (12 m conflation, pieces of a trail
  counted together): -2 closed to bikes (agency no / permit, access=permit: x1000, reported as
  "no_bikes" violations and a red "closed" note; 107.8 mi within 10 mi, e.g. the Norvin Green
  hiking trails the old 15-mi loop rode), -1 woods / MTB / hiking singletrack (always x10,
  never a via, "woods trail" note), 1 bike path, 2 shared bikes + walking, 3 other car-free
  (firm tracks, park roads closed to cars, sidepaths beside roads with traffic). Unverified
  bike access is flagged and never rewarded. Within 10 mi: 8.5 / 8.4 / 10.5 mi of class 1 / 2
  / 3. Route stats carry closed / woods / car-free miles, car-free runs ("Highlands Rail
  Trail: bike path, no cars" notes) and the node path. Loop panel "Car-free paths: Off /
  Prefer / Seek out" (default Prefer): discounts verified car-free paths, rewards car-free
  miles in the ranking (each path credited for at most two passes) and routes trail-anchored
  loops (through and out and back along the trail; within 60 deg of a chosen direction, no
  woods trails, no third pass, LTS 4 guarded on its own, stricter at Prefer); 15-mi Seek
  out finds "NE 14.5 mi loop via Highlands Rail Trail" with 2.35 mi car-free (1.17 mi of
  path out and back); at Prefer that loop's 3.3 mi of LTS 4 keeps it out. Every route (generated, manual, matched library track, an
  applied variant) gets **car-free options**: through or out-and-back variants onto a nearby
  network, judged by net stress ("At mile 12.0 the Pompton Valley Rail Trail (bike path) is
  right here: this version adds 2.1 mi and rides 2.1 mi more car-free (out and back on the
  trail)"), shown above What to expect with lettered teal map markers (where the variant
  leaves the route), a dashed preview and
  "Use this version" (POST /route with the exact node path, re-validated: 409 when stale;
  "Back to original" restores the route without a request). Tap-ins honour avoid-unpaved and
  the stress cap, skip out-and-backs on sidepaths, flag >= 100 m of unverified access with
  its miles and name added busy road. Without options: the nearest network by road ("4.9 mi
  away by road (1.8 mi on busy roads, mostly Union Avenue (CR 511))", "by quiet roads" only
  when it is) and "Plan a loop that rides it" (Seek out, a long-enough distance, the access
  point as must-visit: 14 mi gives "NE 14.0 mi loop via Highlands Rail Trail", 1.4 mi
  car-free); /loops shows the same hint above the candidates when none rides a car-free
  path (5 and 10 mi today). 170-180 ms for a 30-mile route, work-bounded (a 2 s safety cap
  returns "not finished"). Dead-end class-3 tracks into the woods are not offered.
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
- **Tests** (`make check`, 261 passed, 1 skipped): car-free review round (tap / entry /
  turnaround on the path, avoid-unpaved, stress cap, unverified flag, sidepath out-and-back,
  time-cap "not finished", nearest never a touched network, turnaround note on a renamed end
  edge, two-pass credit, loop direction, reserved slot guard, agency-rough and cobblestone,
  dead-end class-3 not indexed, long /route names cut, real-graph direction / woods / Prefer
  LTS 4 guard / busy nearest wording); car-free classifier table, conflation
  (40 % cover, roads never closed, restricted beats yes, split agency pieces, yield rule),
  sidepaths, components without road access, weights (woods x10 only at carfree 0, closed
  x1000, no discount for banned / user-banned / unverified, avoid-unpaved x4, prefer = min,
  0.5 floor, good vias), closed / woods / car-free notes; suggestions on synthetic graphs
  (through numbers, dead-end out-and-back with u-turn, prune guard, no new banned / closed /
  woods edge, protected vias, gaps note, -15 % cap, net LTS 4 rejected, dedupe, nearest by
  network distance); generator on a synthetic grid (Seek uses the path, Off does not, woods /
  closed paths never used, reserved slot); API (/route by path, 409 / 422, carfree range,
  /loops fields, /edge carfree); real-graph acceptance (`slow` marker: 0 closed miles in
  default loops, Posts Brook Trail closed or woods, rail-trails class 1, Jungle Habitat never
  indexed, 15-mi Seek / Prefer car-free, 10-mi hint, 5-mi nearest, Pompton Valley option and
  its /route round trip, speed, GPX re-match keeps the option trails). Earlier: library parsers (GPX segments, TCX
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
- **Screenshots** (`make screenshot`): 10-carfree-option (phone + desktop: the manual route
  above with its options block, lettered markers and dashed preview; asserts >= 1 option, a
  marker above the phone sheet, no marker under a map control), 13-carfree-hint-plan (phone +
  desktop: the 10-mile hint is above the candidates and its button gives a loop that rides
  the path), 11-carfree-applied (desktop: distance changes, "Back to
  original" restores it), 12-carfree-seek (desktop: 15 mi Seek out shows a "mi car-free"
  chip); the trail card's close button is hit-tested clear of the map buttons and the phone
  legend clear of them; 01-04 as before, plus 05 trails browse, 06 trail card,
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

- Car-free generator only reaches a trail from about 15 mi (Seek out): nothing everyday fits
  a 5- or 10-mile loop from home (Highlands Rail Trail 4.9 mi by road with 1.8 mi on Union
  Avenue / Main Street, Pompton Valley Rail Trail 11.6 mi); those requests show the hint.
- Plain (non-trail) loops can still carry short woods-trail stretches at 25-35 mi (Stonybrook
  Road 0.23 mi, Glenwild Avenue 0.69 mi), as with Off; option markers can still sit under a
  via-point marker (letters vs digits tell them apart).
- Tap-in options are not offered on imported tracks with match gaps (v1), and agency-only
  trail pieces (not in OSM) are never routed on.
- The stress map still draws closed and woods trails as green LTS 1 lines; the route card
  and What to expect say what they are.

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

1. Ride the car-free options with the rider (Pompton Valley out-and-back, the 15-mile
   Highlands Rail Trail loop) and tune `config/carfree.yaml` (`rank_bonus`, discounts, the
   tap-in caps); add `overrides` for any trail the classes get wrong.
2. Stress-map styling for closed (-2) and woods (-1) trails so the map agrees with the route
   card (today they draw as green LTS 1).
3. "Roads I know": mark edges ridden in `own_ride` library entries (the matcher already gives
   them) as a layer and an optional routing preference; name the car-free paths an imported
   track uses in What to expect; geometric near-duplicate detection on import.
4. Serve the stress layer as vector tiles (tippecanoe/PMTiles) or split by zoom so the phone
   loads in <2 s; add Protomaps PMTiles basemap for offline use (and local glyphs).
5. Copy the seven `butler-loop-*.gpx` rides into `fixtures/` and run `make check`; tune
   `config/lts_rules.yaml` / `bans.geojson` from any failures; loop generator: honour far
   must-visit points closer to the target distance.

Later (listed, nothing built):

- **MTB destinations**: a separate drive-to feature reusing the excluded clusters (Jungle
  Habitat, Ramapo, Wawayanda); mountain-bike singletrack stays out of routing and the loop UI.
- Stress map styling for excluded and closed trails (today they draw as green LTS 1).
- Safe snapping of agency-only everyday pieces: Morris Canal Greenway (1.06 + 0.58 mi), West
  Morris Greenway (2.24 mi), Franklin Lakes Park paths, Rocky Mountain Connector.
- Per-way override UI (Oreland Rail Trail, Former Wharton & Northern, Pequannock Aquatic Park
  Trail); `config/carfree.yaml` overrides work today.
- Trail options on routes with match gaps; a `POST /route/trail-options` re-query endpoint.
- Counting driveways on sidepaths.
- 20-mile-plus out-and-backs to the Pompton Valley Rail Trail.
- Check whether the River Drive pocket (40.9814, -74.2987) is an OSM connectivity gap.
- Patriots' Path and the West Essex Trail (outside the 10-mile radius).
- Tuning `rank_bonus` and the discounts from the rider's feedback.

Future option (logged, not planned for this run): GraphHopper/Docker for routing.
