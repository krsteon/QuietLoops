# Decisions

Judgment calls made during the unattended build, newest at the bottom.

1. **Windows host, not the Mac from the runbook.** The run is on Windows 10 with Python 3.12
   (`py -3.12`), Git Bash available. `uv` is not installed, so `python -m venv .venv` is used.
   GNU make was missing; installed `GnuWin32.Make` (3.81) via winget and added it to the user
   PATH so `make check` etc. work as specified. The Makefile picks `.venv/Scripts/python.exe`
   on Windows and `.venv/bin/python` elsewhere.
2. **No fixture GPX folder.** `~/Downloads/butler-loops/` does not exist on this machine, so
   `fixtures/` is empty and the fixture map-match tests are written to skip when no
   `fixtures/*.gpx` files are present (as the brief allows).
3. **BRIEF.md moved to `docs/BRIEF.md`** to match the path referenced by CLAUDE.md and GOAL.txt.
4. **pyrosm 0.20 works on Python 3.12**, so the primary ingest path is used; no osmnx XML
   fallback. osmnx is still a dependency, used only for `simplify_graph` (merging degree-2
   chains into single edges) instead of hand-writing simplification.
5. **NJ 23 ban is a tag rule, not a polygon.** The ban feature has `geometry: null` and
   matches by `ref` (`NJ 23`) anywhere in the graph, because the rule is "along NJ 23
   anywhere". The Hamburg Turnpike ban is a corridor polyline (buffer + name/ref match).
6. **Elevation from USGS 3DEP tiles** `n41w075` and `n42w075` (HEAD-checked: 200 OK,
   ~496 MB and ~477 MB); cached in `data/raw/`. Only the bbox window is read into memory.
7. **Hamburg Turnpike ban geometry is a padded bounding polygon**, not the rough polyline I
   first drafted (which matched only 2 edges). The polygon spans the two endpoints from the
   brief padded ~300 m; an edge is banned when its name matches and it lies mostly inside
   (>= 50 % of its length or >= 60 m). 58 directed edges match ("Paterson-Hamburg Turnpike"
   with refs CR 694 and CR 511 ALT). **Names take precedence over refs**: matching the ref
   CR 694 alone also caught "Main Street (CR 694)" in Bloomingdale center, which the brief
   lists as tolerated, so refs are only used when a ban lists no names (the NJ 23 rule).
8. **NJ 23 edges are banned by ref anywhere** (1068 directed edges incl. non-routable trunk
   segments, Pompton Avenue and Newark-Pompton Turnpike sections that carry NJ 23).
9. **Geofabrik throttles to ~35 KB/s per connection.** The PBF is fetched with 32 parallel
   HTTP range requests (~1 MB/s total) and reassembled; `ingest.download_pbf` does the same
   and still never re-downloads an existing file.
10. **Pre-filter before simplification.** pyrosm's `to_graph` simplifies by itself (without
    attribute guards), so the pipeline filters non-rideable ways (driveways, footways
    without bicycle access, steps) on the GeoDataFrame first, builds the graph with
    `simplify=False`, then runs osmnx `simplify_graph(edge_attrs_differ=...)` once. 10-mile
    radius: ~46k nodes, ~121k directed edges, build ~130 s.
11. **Routing core = scipy.sparse.csgraph Dijkstra on arrays**, not networkx: a 10-mile loop
    search (100-200 routes) takes 3-8 s on the 46k-node graph. Parallel edges between the
    same node pair keep only the cheapest so COO->CSR never sums weights. A per-leg cost
    cap of 15x the target distance (penalized meters) bounds runaway searches; a tighter cap
    broke legs up Main Street (LTS 4 x6, uphill) that legitimately cost ~15x their length.
12. **Loop shapes.** Triangles (two vias on an arc, half-angles 30/45/60 deg) alone left
    holes in achievable distances near home (nothing between 3.9 and 5.8 mi for a 5-mile
    request), so the generator also tries "lollipops" (one via, re-use penalty forces a
    different way back), refines through the 3 nearest quiet intersections over a radius
    sweep, and "stretches" short loops with a second via offset by the missing distance.
    All passes are time-boxed and stop once N distinct candidates sit inside +-10 %.
13. **Via-points snap to quiet intersections**: nodes with >= 3 incident LTS<=2, non-banned
    edges (per the brief's hint about dead ends and LTS 4 roads).
14. **Repeated-road fraction** = length of edges already ridden (either direction) / total.
    A perfect out-and-back therefore scores 0.5, not 1.0; the test expects > 0.4.
15. **User road preferences are keyed by undirected edge id** (`min(u)-max(v)` of OSM node
    ids), stored in `config/user_prefs.json` as `{"banned": [...], "preferred": [...]}`;
    user bans x1000 like default bans, preferred x0.6. Both directions of a road share an id.
16. **Crossings** = route nodes shared with a trunk/primary way while the route itself is not
    on a major road at that node. Over-counts T-junctions; noted in PROGRESS.md.
17. **Stress layer served as one GeoJSON** (~24 MB after 1.5 m simplification) rather than
    vector tiles, to keep "no build step". MapLibre GL renders it on the GPU; phone first
    load is slow but works. Vector tiles are the first item in PROGRESS.md next steps.
18. **Frontend = MapLibre GL JS 4.7 from unpkg + OSM raster tiles**, single `index.html` +
    `app.js`, no bundler. Bans are drawn as a wide translucent red line under a dashed dark
    red line (MapLibre has no line hatch pattern) to read as "hatched red".
19. **Elevation max grade** uses sub-segments >= 40 m and caps at 25 %; 3DEP nearest-cell
    sampling on 20 m segments produced spurious 18 % grades near home.
20. **Review pass (fresh subagent vs the brief) found three real pipeline bugs, all fixed:**
    (a) pyrosm's `to_graph` forces every edge bidirectional when the network type is "all",
    so one-way streets were rideable both ways; the graph is now built with
    `network_type="cycling"` (honours `oneway`, `oneway=-1`, `oneway:bicycle`) on top of the
    custom "all" filter. (b) ~18 % of edges had their geometry stored v->u (pyrosm's reverse
    copies keep the original coordinate order), so gain/loss and profiles ran backwards on
    them; `annotate` now flips any geometry whose first vertex is nearer node v.
    (c) OSM models an intersection with the banned turnpike as a few-metre stub of the
    turnpike between two cross-street nodes; those stubs were x1000 and reported as
    "violations (0.0 mi)" on every legitimate crossing. Banned-road edges shorter than 30 m
    (`CROSSING_CONNECTOR_M`) are now left unbanned and tagged `crossing_of`.
21. **Snap to edge, not node**: via-points and manual taps snap to the nearest point on a
    routable edge (densified vertex KD-tree) and route from that edge's nearer endpoint.
22. **Smaller review items fixed in the same pass**: u-turn entry at out-and-back turnarounds,
    stress GeoJSON fetched once (and gzip-compressed by the API), map recentres on the home
    from `/api/config`, API input validation (422 instead of 500), Playwright script asserts
    the manual route is really a new "Manual route" through the clicked points.
23. **Road-name labels** are a MapLibre symbol layer over the stress GeoJSON (`name`, falling
    back to `ref`), visible from zoom 13.5, drawn above the route. Glyphs come from the
    keyless MapLibre demo glyph server (`demotiles.maplibre.org/font/...`, "Noto Sans
    Regular"; "Open Sans Regular" is not hosted there). Offline use will need local glyphs
    alongside the PMTiles basemap (already a next step).
24. **Browse layers cover home +- 15 mi** (`[layers].radius_miles` in `config/settings.toml`),
    wider than the 10-mile routing graph, so scrolling a little past the loop radius still
    shows trails (e.g. Greenwood Lake, Ringwood). Trail cards outside the routing radius say
    so and disable "Plan a loop through here".
25. **Trail sources and dedupe order** (`config/layers.yaml`): Morris County Park Commission
    (priority 10, the most detailed and the origin of most NJDEP rows here) > NJ State Park
    Service (20) > NJDEP Statewide Trails (30, a multi-agency compilation) > USGS National
    Digital Trails (40, mostly a copy of the NJ data). A lower-priority feature is dropped when
    >= 80 % of its length lies inside a 15 m buffer (EPSG:32618) of strictly higher-priority
    features of the **same kind**; same-priority sources never dedupe each other, and signed
    routes / tours are never dropped against trails. MCPC rows with `TrailYN = 'N'` (park
    roads, driveways, parking lots) are filtered at query time (`where` in the config). Result
    for the 15-mile area: MCPC 1870, NJSP 696 (5 dropped), NJDEP 922 (1768 dropped), USGS 546
    (3502 dropped), OSM routes 11, NJDOT tours 3.
26. **bike_use** = the more permissive of a source's general-bike and mountain-bike flags
    (yes > unverified > no; superseded by 51: the general flag decides, MTB "yes" wins), so MTB-only park trails show as "bikes allowed (incl. mountain
    bikes)". NJDEP `U`, USGS null and any unmapped raw value become **unverified, never
    "no"** (filtering to Y would drop real paths). MCPC `Access` restricted/employee/private
    -> restricted. NJDEP has 33 segments in the "Pequannock Watershed" (City of Newark
    water-supply land, permit-only, no bikes) all with BIKING=U; `config/layer_overrides.yaml`
    marks them restricted. Overrides match normalized properties (park/name/source/source_id),
    so the USGS copies of those segments (no park field) are not covered; most are deduped.
27. **Features are clipped to the area**; `length_m` is the in-area length in EPSG:32618 and
    `full_length_m` keeps the whole length when clipped (statewide routes like High Point to
    Cape May). OSM relations are read with pyrosm by scanning the whole cached PBF (~3 s) and
    filtering by intersection, because pyrosm's bbox mode returns relations crossing the edge
    with incomplete geometry; no new dependency. Every `type=route` relation with
    `route=bicycle|mtb` is kept whatever its network: 11 reach the 15-mile area (318 in NJ).
    Waymarked Trails lists more because it also shows New York and super-routes, which the
    NJ extract cannot build. (Corrected in 53: most of the gap was multi-use route tags.)
28. **NJDOT tours** (all 25 KMLs since 54): six north-Jersey touring-guide KMLs are listed in the config (fetched from
    `www.nj.gov`; `dot.nj.gov` answers 403) and cached individually; three reach the area
    (Campgaw Caper, Greenwood Lake Loop, Washington Rock and Roll). Their note says they were
    mapped c. 2009-2014. A response that is not XML is never cached.
29. **"Open this view in..." templates** (`config/linkouts.yaml`): verified from site source or
    real shared links: Strava Global Heatmap (`?sport=Ride...#zoom/lat/lon`, from a shared
    link), Trailforks (given), Waymarked Trails (`#?map=z/lat/lon`, from its JS bundle),
    openstreetmap.org (`#map=z/lat/lon&layers=YG`, OSM.parseHash + wiki layer codes), CyclOSM
    and BRouter-web (`#map=z/lat/lon/layer`, leaflet-fullHash source). Unverified, but the page
    opens anyway: Komoot (`/plan/@lat,lon,zz`), cycle.travel (2014 shared links; the site
    blocks scripted requests). No position parameter: Ride with GPS heatmap and planner, Garmin
    course creator. `{z}`/`{zi}` are 256-px-tile zooms (MapLibre zoom + 1); `{zgl}` is the
    GL zoom (Strava). These are plain links, not integrations (brief rule 8): nothing is
    fetched from or sent to those sites.
30. **Tap precedence**: in the Manual tab a tap keeps its meaning (road popup: via-point / ban
    / prefer; otherwise add a via-point), and trail lines are display-only there. In the other
    tabs a tap within 8 px of a trail line opens its card (tours/routes win over trails when
    lines overlap). The master toggle defaults **on** and, like the source chips and overlay
    toggles, is remembered per browser in localStorage (UI convenience only).
31. **"Plan a loop through here"** sets the tapped point as the loop generator's must-visit
    point (shown as a green marker and a "Through: <name>" chip with Clear in the Loops tab),
    raises the distance slider to at least 2.8x the straight-line distance (2 x out, x1.3 road
    detour) and, when Direction is "Any", sends the bearing towards the point. Known gap: the
    generator overshoots on far points (Tourne County Park, 8 mi away: 28.9 mi for a 23-mile
    target).
32. **Layer styling and credits**: trail lines are coloured by bike_use (dark teal = yes,
    dashed amber = unverified, grey = no, dotted red = restricted) on a white casing (tinted
    for signed routes and tours), above the stress/ban layers and under the route. The map's
    attribution control is rebuilt with the credits of the enabled sources and starts
    collapsed; the NJDEP "not verified by NJDEP" disclaimer is shown in the Trails tab.
    Overlays (Waymarked cycling/MTB, OSM US trails vector) draw above the stress map; CyclOSM
    is an opaque basemap, so it goes under the stress lines (`position: below_stress`).

Route import + "What to expect" (entry 33 is left for the uncommitted NJ State Park "No" change
that `config/layers.yaml` already cites):

34. **Personal route library in `data/library/` (gitignored: it is ride history)**: originals
    stored by sha256 (`originals/<sha256>.<ext>`, zip members unpacked), one `index.json` with
    id (sha256[:12]), name, source, kind, date, bbox, length_m (EPSG:32618), simplified WGS84
    lines (3 m Douglas-Peucker in metres). Dedupe is by bytes, so the same ride exported twice
    by different apps is two entries (no geometric near-duplicate check yet). The location is
    `[data].library_dir` in settings, stored root-relative so a test copy of Settings with
    another root gets its own library.
35. **Import rules**: GPX track segments, TCX `<Track>`s and RWGPS / FIT streams stay separate
    lines and any jump > 300 m inside a line starts a new one (never a straight-line edge).
    Kind when not chosen: points with timestamps (GPX), TCX Activities, FIT `activity` and
    RWGPS trips are `own_ride`; untimed GPX, TCX Courses, FIT `course`, KML and RWGPS routes
    are `saved_route`; RWGPS collections are `club_route`. Strava archive: only
    `activities.csv` types in `config/library.yaml` (Ride, E-Bike, Mountain Bike, Gravel,
    Handcycle, Velomobile); Virtual Ride and every non-cycling type are skipped with a counted
    reason, as are manual entries and files without GPS points. A TCX activity's name is not
    read from `<Creator><Name>` (that is the device); the filename or the CSV name is used.
36. **Ride with GPS connector = explicit, opt-in exception to the "no API keys" rule** (brief
    rules 4 and 8). The core pipeline (graph, loops, layers, file imports) stays keyless; the
    connector only runs when the rider puts their own free API key + auth token in
    `config/secrets.toml` (gitignored; `secrets.example.toml` is committed). Verified from
    `https://ridewithgps.com/api/v1/openapi.yaml` (2026-10-17): headers `x-rwgps-api-key` and
    `x-rwgps-auth-token`, `GET /api/v1/routes/{id}.json` -> `{"route": {..., "track_points":
    [{x: lon, y: lat, e, d}]}}`, `trips/{id}.json` -> `{"trip": ...}`, `collections/{id}.json`
    -> `{"collection": {routes, trips}}`, `?privacy_code=` for non-public items (kept from the
    pasted link). Without credentials a RWGPS link becomes a bookmark and the message says to
    use Export > GPX Track. Strava, Komoot, AllTrails, Garmin Connect and any other link are
    only bookmarks with an export hint and are never fetched server-side (their terms).
37. **Ordered map-matching (`matching.py`) instead of extending `gpx.TrackMatcher`**: the old
    matcher returns an unordered edge set (fine for the fixture tests' miles-by-LTS) but no
    order, so no turn list, profile or mile markers. The new one reuses `gpx._densify` and the
    graph's densified edge KD-tree: anchors at the intersections the track passes (within
    20 m, and an end of the point's own nearest edge so parallel side streets never anchor),
    edge between adjacent anchors or corridor-weighted Dijkstra (off-track roads x25), an
    anchor whose hop would be > 2x the track distance + 150 m is skipped (GPS noise behind the
    rider), and small loops < 150 m are cut. Off-network gaps <= 400 m are routed through;
    longer ones (outside the 10-mile graph, or a path not in the map) split the result into
    pieces with a `gap` turn and a note; stats cover the matched part only. Match quality =
    share of the track length within 25 m of the matched roads. One-way streets are honoured,
    so riding against one shows as a detour / lower quality. Check on real data: a generated
    24-mile route re-matched exactly (Jaccard 1.0) with 6 m GPS noise or 60 m point spacing,
    0.97 with 10 m noise; ~0.4 s per 24 miles.
38. **Explanation rules (`config/explain.yaml`)**: busy = LTS >= 3 stretches of one road name
    >= 160 m, keeping quieter bits of the same road shorter than 250 m inside (so "Main Street"
    is not split by a 100 m lane change; the LTS label then shows the range, e.g. LTS 3-4);
    banned = every metre, default bans and the rider's own; unpaved >= 100 m with the main
    surface; crossings use the existing rule (node on a trunk/primary road while the route is
    not on it) but nodes within 80 m are one crossing (dual carriageways), so the "What to
    expect" count can be lower than the route card's crossing stat; unnamed `*_link` roads
    read "a highway ramp". Climbs come from the route profile smoothed over 60 m (end after a
    6 m drop, >= 15 m gain and >= 3 % average); "max" is the steepest edge max_grade inside,
    which is noisy (nearest-cell 3DEP). The summary's lead label is chosen on the rounded
    percentage it shows, so "90 %" never reads "Fairly quiet".
39. **Uploads are a raw request body + `?filename=`** (no python-multipart dependency), capped
    at 60 MB (`max_upload_mb`); bigger Strava archives (with photos) go through
    `make import FILES=...`, which has no cap. Zip members and .gz files are read with a
    per-file 80 MB decompression cap. The file input has no `accept` filter, because iPhone
    Safari greys out .gpx/.fit in the Files picker when it does not know their types; the
    server sniffs the format.
40. **UI**: a "Library" tab (file picker, drag-and-drop anywhere on desktop, paste-a-link box,
    list with What to expect / Delete, saved links). The route card's "What to expect" list
    works for generated, manual and imported routes; tapping a note highlights the stretch
    (sliced from the route geometry by the note's metres, which match `route.profile`) or the
    crossing point and zooms there. Library tracks are also a browse source ("My library"
    chip, indigo / purple / magenta by kind) and win the tap over trails.

Review fixes for the route library / explain round:

41. **Matching pieces and gaps stay paired**: a piece that prunes to nothing (a short
    out-and-back such as a driveway roll-out recorded as its own segment) is dropped together
    with its gap, which is merged into the next kept piece's gap (or into the lead / tail gap).
    It used to raise in `zip(strict=True)` and `/library/{id}/match` returned 500. A gap
    between separate track lines now counts the straight hop between them (it was 0 m); when
    almost nothing was recorded in between (< `min_run_m`) it is a "recording gap" (`dropout`)
    and the note says "the track jumps X mi with no GPS points". Matched routes carry
    `geometry_breaks`, and the GPX export starts a new `<trkseg>` at each piece, so a device
    never follows a straight line across a gap.
42. **Damaged files are skipped, never fatal**: truncated .gz, corrupt zip members (CRC, deflate,
    encrypted) and KML with non-numeric coordinates raise `UnreadableFile`, so one bad Strava
    activity is a counted skip and the rest of the archive / folder imports; a single bad
    upload is a 422 with a plain message ("<file> couldn't be imported (...). Export it again
    as a GPX, FIT or TCX file ...") and the parser detail goes to the server log only.
43. **Library storage for big archives**: geometry moved out of `index.json` into
    `data/library/lines/<id>.json` (an old index with inline lines is migrated on the next
    write); one import call (file, zip, Strava archive, folder) writes the index once; readers
    share a parsed index reloaded when the file changes. `/browse` simplifies library tracks to
    half a pixel per whole zoom level (cached), clips them to the view + 25 % at any zoom, and
    counts them toward `limit` (longest first). Measured with 500 synthetic 25-mile rides:
    archive import 126 s -> 15 s, index 23 MB -> 0.2 MB, `/browse` with all 500 in view
    2.9 s / 23 MB -> 0.2-0.3 s / 0.7-1.7 MB.
44. **Ride dates are local**: files store UTC, so an evening ride in NJ was listed as the next
    day. `[home].timezone` in settings.toml (America/New_York) converts start times before
    taking the date (no offset = UTC, as Strava's activities.csv). `tzdata` is a Windows-only
    dependency (zoneinfo has no system zones there); an unknown zone falls back to UTC.
45. **Posted vs assumed speeds**: only ~6 % of edges carry an OSM `maxspeed` tag (5 of 106
    primary/secondary/tertiary ways around Butler), the rest use the class default from
    lts_rules.yaml. Ingest now keeps `maxspeed_tagged`; "What to expect" prints "35 mph" only
    for a posted limit and "~45 mph assumed for a primary road" otherwise (wording in
    config/explain.yaml), and the road popup says "(assumed, no limit in OSM)". Needs
    `make build` (an older graph shows every speed as assumed).
46. **Library tracks on the map only in the Library and Trails tabs**: over the Loops / Manual /
    Route maps they hid the LTS colours and read as extra loop candidates. One switch, shown
    as the "My library" chip in Trails and "My tracks on the map" in Library, turns them off
    in both; in the Library tab they show even when the Trails master toggle is off. The
    Library tab lists the routes first; the import form is a fold-out that starts open only
    while the library is empty and folds after an import. Library cards show a link to the
    original and the item's credit.
47. **Source details are config**: Strava activities.csv column names, date formats and the
    activity URL, and the Ride with GPS item URL, response keys, field names and credit line
    (`"{what} on Ride with GPS by user #{user_id}"`; API v1 route/trip objects only carry
    `user_id`, no display name) live in config/library.yaml with no literal fallbacks in code.
    A Ride with GPS item already in the library (by URL) is not fetched again.
48. **Screenshots never touch the rider's library**: `make screenshot` runs the server with
    `QUIETLOOPS_LIBRARY_DIR` (new env override of `[data].library_dir`) pointing at an empty
    temp folder, asserts a real import (`imported [1-9]`), and deletes the entry after each
    screen size so both sizes import fresh. The entries that earlier runs wrote into
    `data/library` (generated loops only, no real rides) were left in place.
49. **`src/quietloops.egg-info/` is no longer tracked**: it is written by `pip install -e .`
    (PKG-INFO, SOURCES.txt...) and was committed by mistake, so every reinstall showed up as a
    change. `git rm --cached` plus `*.egg-info/` in .gitignore; the files stay on disk.
50. **NJ State Park Service `biking_trl = "No"` stays "no bikes", but only on state land, and
    says why** (review finding: the old config comment called it "not marked for bikes",
    which DECISIONS 26 would map to unverified). The layer only uses Yes/No in this field
    while it writes "Unk" for unknowns in its other activity fields, so "No" is a stated
    value; and on State Park Service land a trail not designated for bikes is closed to them:
    N.J.A.C. 7:2-2.25(a) allows bicycles on park roads and "routes or paths designated for
    such use", 7:2-12.2(a) limits hiking trails to foot travel "except for posted multi-use
    trails" (checked in the NJ State Park Police courtesy copy of N.J.A.C. 7:2). The card
    note says so (`notes_by_bike_use`, applied after overrides). The layer also carries 31
    "No" trails on county, private, non-profit or municipal land (Ramapo Valley County
    Reservation, Camp Yaw Paw, Wanaque water supply...), where those rules do not apply; a
    new per-flag `no_only_if: {field: ownership, values: [State]}` makes them unverified.
    NJSP after the rebuild: 386 yes, 279 no, 31 unverified.
51. **General bike flag decides; MTB "yes" overrides; the MTB flag alone only when there is
    no general flag**: BIKING=N with MOUNTAIN_BIKING=U was upgraded to "unverified" by the
    old "most permissive" rule; it is "no" now, and BIKING=U + MTB=N stays unverified ("no
    mountain bikes" says nothing about bikes). **Dedupe disagreements are kept**: when a
    dropped duplicate states a different yes / no / restricted than the feature it mostly
    overlaps, the kept feature gets `bike_use_conflicts` and the card shows "Sources
    disagree: NJDEP Statewide Trails lists it as "bikes allowed"" (173 features today, e.g.
    NJSP no vs USGS yes on 30 trails). The priority order still decides the colour.
52. **A refresh that fails keeps the cache**: `make layers REFRESH=1` during an outage used
    to rewrite layers.geojson without the ArcGIS source (and skip the NJDOT tour) although the
    cached copy existed. Now a failed download (ArcGIS or one tour KML) logs a warning and
    uses the cached file; it is an error only when there is no cache, and then the source is
    skipped as before. An ArcGIS refresh without any fetcher (offline) also reads the cache.
53. **OSM route relations: match every value of a multi-use `route` tag**. Compared with
    Waymarked Trails `list/by_area` for the same box (EPSG:3857, cycling + mtb: 33
    relations) the extractor found 11. The cause was not New York: 23 of the 24 missing ones
    are in the NJ extract but tagged `route=hiking;mtb`, `hiking;horse;bicycle` (Ringwood
    Ramapo Trail, the Wawayanda / Black Eagle / Old Coal trail set...), which pyrosm's
    exact-value filter skipped. Now every `route=*` relation is read (4085, still ~3 s) and
    the values are split on ";" and ",". Aliases `biking`/`bike` -> bicycle (config) add 9
    Wawayanda-area trails Waymarked does not show. `exclude: {state: [proposed]}` drops the
    Essex-Hudson Greenway (a planned, not open, route). Result: 36 relations; every NJ
    relation Waymarked lists is included. Still missing, by design: 6 New York relations in
    Sterling Forest (Sterling Lake / Sterling Valley loops, Hutchinson, Lakeville, Munsee
    Eagle, Red Back) that the NJ extract does not contain, and the 9/11 National Memorial
    Trail super-route, whose NJ child relation (thru route) is included.
54. **NJDOT tours: every tour with a KML**. The index (tours.shtm -> application3/html/
    state.html) lists 27 tours; 25 have a KML, 6 of them under a name that differs from the
    guide page (e.g. BrickSandyHook.html -> bricksandyhook.kml, GloucesterCounty ->
    GloucesterCountyCountryTour, JerseyCityHoboken -> JerseyCitytoHobokenWaterfrontTour), so a
    tour entry can be `{page, kml}`; HighPointtoCapeMay and EastCoastGreenway are PDF only
    (both 404 as KML; High Point to Cape May is in OSM). All 25 are listed and cached; the
    area clip keeps the same 3, because the others lie outside home +- 15 mi: Great Swamp
    Ride ends at 40.746 N, 2 mi south of the box (40.778 N); Old Mine Road and Allamuchy are
    west of -74.68. The low count was the radius, not the parser.
55. **Trails UI review fixes**: (a) trail lines draw in the Trails tab only by default; an
    "Also on the other tabs" switch (remembered) shows them over Loops / Manual / Route, and
    the map legend gets a "trails" key whenever they are drawn; map credits follow what is
    drawn. (b) Credits: a full attribution line on desktop (no more folded (i)); on phones the
    folded (i) button, now kept above the bottom sheet (CSS, follows collapse). Expanded on a
    phone, the many trail credits covered the trail card's button, so it stays folded there.
    (c) The trail and library cards are panned fully into view, horizontally too, above the
    sheet and the (i) button. (d) "Plan a loop through here" scrolls the Loops sheet to the
    "Through:" chip and the candidates. (e) The "Open this view in..." dialog has a close
    button in its header, a fixed footer (only the list scrolls), Escape closes it, focus
    moves in and back and Tab stays inside. (f) Overlays insert below browse-selected so the
    tapped-trail highlight stays on top. (g) /browse and link-outs use the wrapped centre:
    the bbox is shifted by whole turns so its centre is in -180..180, then clamped. (h) The
    desktop legend moved left of the map buttons it used to cover. The Playwright script
    asserts each of these.
    Follow-up (verifier round): on a phone the fitted card could end up beside the map
    buttons after its vertical pan, so its own close (x) sat under the "Open this view in"
    button; fitPopup now pans vertically first and then keeps the card left of the buttons
    wherever it ends up next to them. The phone legend has a max width clear of the map
    buttons (it wraps to two lines when the "trails" key shows). viewBbox() asks for every
    longitude when the view still crosses the antimeridian after wrapping (world zoom only).
    The Playwright script hit-tests the card's close button, checks the legend against the
    map buttons and checks a crossing view.

Car-free trail tap-ins and trail-seeking loops (spec: everyday car-free riding from the door;
mountain-bike singletrack is out of scope for routing, suggestions and the main UI):

56. **Trails closed to bikes are closed in routing.** Agency trail lines (NJDEP, NJ State Park
    Service, MCPC, USGS in layers.geojson) are conflated onto OSM off-road edges with a 12 m
    buffer in EPSG:32618; agency data splits one trail into many short pieces, so pieces with
    the same bike status count together (an edge is covered when >= 60 % of it lies in their
    union; when no single status reaches 60 % but all together do, the largest share stands
    for the edge). Agency no / restricted and OSM access=permit/no/private without a
    bike-legal bicycle tag make an edge class -2: x1000 in the base weight, in `banned`, and
    reported as `{"ban": "no_bikes", "reason": "Norvin Green State Forest: no bikes"}` with a
    high "closed" note. Roads are never closed by conflation. Measured within 10 mi: 107.8 mi
    closed (agency no 69.0, access=permit 20.8, Pequannock permit land 18.1); whole graph by
    reason: access=permit 33.5, Norvin Green 27.0, Pequannock Watershed 23.3, Wildcat Ridge
    8.9, Long Pond Ironworks 7.6 mi... Default 5/10/15-mi loops now ride 0.00 closed miles.
    YAML 1.1 reads bare yes / no as booleans, which silently disabled every "no" rule on the
    first run; the config quotes them and the loader turns stray booleans back into strings.
57. **Woods trails are "not everyday".** Untagged or rough-surface paths, singletrack and
    MTB / hiking-graded, informal, bad-visibility or bad-smoothness paths, grade 3-5 tracks
    and JORBA-operated trails are class -1: x10 in every weight whatever the preference,
    never discounted, never a via-point (good_idx counts only LTS <= 2 edges with class >= 0)
    and scored 10 per mile in the loop ranking ("X mi on woods trails"). A woods link under
    60 m with roads at both ends is a connector (class 0). Within 10 mi: 326 mi class -1
    (rough 124, unknown surface 114, JORBA 37, informal 34). After the change the default
    15-mi #1 is "NW 15.2 mi loop via Hearthstone Drive" (LTS 3-4 2.71 mi, 0.00 woods) and the
    mean distance error over the 15 default 5/10/15-mi candidates is 4.1 %; the spec's
    before/after (2.41 -> 2.84 mi, 2.8 -> 3.4 %) came from the prototype and was not re-run on
    the old code.
58. **Car-free classes.** 1 bike-only (cycleway; path with bicycle=designated and no foot
    access), 2 shared bikes + walking (bike-legal path / footway / pedestrian / bridleway, a
    rail-trail / greenway name, or a bicycle route relation lcn/rcn/ncn), 3 other bike-legal
    car-free (firm tracks, park roads closed to cars, firm paths with no bike tag, sidepaths).
    `bicycle=designated` alone is not everyday evidence: JORBA tags its singletrack that way,
    so an unknown surface needs a cycleway, a corridor name or a route relation, and a rough
    surface is never rescued by a name. Agency "yes" counts as bike-legal but not as a
    surface. Unverified = no cycleway, no bike-legal OSM tag and no agency "yes": shown with
    an amber flag, never discounted, no loop credit, and an option built on it needs 800 m of
    gain instead of 400. Agency surfaces fill only a missing OSM surface; agency packed gravel
    / stone dust also marks the edge unpaved (after the base weight, so avoid-unpaved sees it
    and default routing does not change). The spec's test table expected PorousPavement ->
    packed, but its own yaml lists porouspavement as paved; the yaml wins (test uses
    StoneDust for packed). Classification is keyed by eid + OSM way id because 334 eids join
    a path and a road between the same two nodes. Cached in data/derived/carfree.json (key:
    graph build time, layers.geojson mtime/size, sha1 of carfree.yaml, layer_overrides.yaml
    and carfree.py itself, so a code update never serves a stale cache): 1.1-4 s to compute.
59. **Agency "no" yields to OSM only for cycleway + bicycle=designated + a bike route
    relation** (the rule the spec wrote for two MCPC "no" pieces on the Pompton Valley Rail
    Trail). With the union coverage of 56 those pieces only touch the trail (1-2 % of an
    edge), so on today's data nothing yields (`make carfree` lists none); the rule stays as
    protection and is tested synthetically.
60. **Car-free preference Off / Prefer / Seek out (0 / 0.5 / 1), default Prefer** in the API
    and the UI (remembered per browser); `Prefs.carfree` defaults to 0 internally so
    matching, the CLI's other commands and the existing tests are unchanged. Discount at
    carfree=1: class 1 x0.5, 2 x0.6, 3 x0.8, linear in the preference, floor 0.5; preferred +
    car-free takes the stronger of the two, not the product; packed car-free paths lose the
    unpaved surcharge and LTS bump unless avoid-unpaved is on (then they keep x4). No bike-type
    selector, MTB option or new surface control (avoid-unpaved stays the only one).
61. **Trail-anchored loops.** For networks whose quiet-road distance from home fits
    (2 x distance <= 1.1 x target), chains home -> entry -> exit -> home in both directions
    and, added after measuring, out and back along the trail (home -> b -> a -> b -> home and
    home -> a -> b -> a -> home): the Highlands Rail Trail is linear and its through loops were
    11.6-13.0 mi with at most 1.89 mi car-free, while the out-and-back chain gives 15.0-15.3 mi
    with 3.8-4.1 mi. Reuse 1.5, one stretch via off the exit at 8 angles, a trail candidate
    may not carry more than 1.5 mi more LTS 3-4 than the quietest plain candidate, 4 s cap.
    Score bonus -carfree x 4 x credit-mi / mi (credit 1 / 0.85 / 0.5, unverified 0). Seek out
    reserves the last slot for a verified >= 0.25 mi car-free loop when one is in the window.
62. **Tap-ins are judged by net stress, network distance only, and the empty state is
    honest.** Windows per pass near an indexed network (a pass also ends at a protected via),
    route edges outside the window x3 but not the window's own roads (a route that goes out
    and back on the same street otherwise detoured round itself and every option failed the
    LTS 3-4 test), woods trails the route does not use x1e6. Variants are screened with numpy
    segment sums, then the best 4 per kind and window are pruned (turnaround protected) and
    checked exactly: gain >= 400 m (800 m mostly unverified), run >= 300 m, -15 % <= added <=
    min(max(1 mi, 25 %), 3 mi), added <= 3 x gain, no new banned / closed / woods edge, net LTS
    3-4 <= 160 m. One option per network and kind, Jaccard dedupe, at most 3. Without
    options the card shows the nearest network by quiet roads (multi-source Dijkstra from
    the route), e.g. "Nearest car-free path: Highlands Rail Trail, 4.3 mi away by quiet roads
    (via Union Avenue (CR 511), busy)". Option text numbers come from the same 2-decimal
    values as the UI stat line so the two never disagree.
63. **Routes with match gaps get no options in v1** ("Car-free options need a track fully on
    the mapped roads."); splicing a variant across a gap would invent riding.
64. **Sidepaths**: a car-free edge with >= 60 % of its length within 20 m of a routable road
    edge is class 3 and flagged ("path beside the road: watch driveways"), but only beside a
    road with traffic (LTS >= 2, `sidepath.road_min_lts`): the Highlands Rail Trail runs
    438 m beside Greenwood Avenue (LTS 1) and stays a bike path; Mountain Lakes Boulevard
    Walk Path stays class 3.
65. **Measured acceptance values and graph size** (2026-10-18, this machine). Graph after the
    tag rebuild: 45,564 nodes, 110,585 edges (104,675 routable directed), `make build` 57 s
    (graph 48 s; layers 6 s), classification 1.1 s fresh, cache load instant. Highlands Rail
    Trail 1.72 mi class 1 (4.9 mi from home by quiet roads, 6 access points); Pompton Valley
    Rail Trail 5.19 mi class 1 (11.6 mi). 15 mi Seek out: "NE 15.3 mi loop via Highlands Rail
    Trail" 4.58 mi verified car-free (+2.2 %, LTS 3-4 3.72 mi against 2.71 for #1), 3.4 s;
    Prefer: 15.5 mi with 2.80 mi car-free, 3.6 s; Off: none, 2.4 s. 10 mi (any setting): no
    candidate rides >= 0.1 mi car-free, so /loops returns the hint "Highlands Rail Trail, 4.9
    mi away by quiet roads" (the test pins [3.5, 6.5]); 1.5-1.7 s. 5 mi: no options, nearest
    Highlands Rail Trail 4.3 mi by road from the #1 loop; 6.3 s. Manual route home ->
    (40.965, -74.30) -> (40.975, -74.28) -> home (30.2 mi: the pocket closed in by NJ 23 /
    I-287 / the river): "At mile 12.0 the Pompton Valley Rail Trail (bike path) is right
    here: this version adds 2.1 mi and rides 2.1 mi more car-free (out and back on the
    trail)", trail_options 170 ms; applied through /route it is 32.31 mi with 0 closed miles.
    Library loops: 3-4 ms each (no network within 800 m). Thresholds in the tests: 15 mi Seek
    >= 2.0 / Prefer >= 1.5 mi verified, trail_options <= 0.5 s, 10-mi Seek /loops <= 15 s.
66. **Car-free review round (tap-ins).** A three-lens review (correctness, route quality, UX)
    found 25 issues; all were reproduced on the real graph before fixing. Tap-ins now honour
    the rider's own limits: with avoid-unpaved the trail legs run on a car-free graph without
    unpaved edges and a variant may add at most `suggest.avoid_unpaved_max_m` (100 m) of
    unpaved (before: a 2.1 mi gravel Yellow Trail out-and-back); with a stress cap below 4 no
    variant adds net road above the cap; a variant that adds LTS 3-4 says so ("adds 0.1 mi of
    busy road", "+0.1 mi LTS 3-4"); gained unpaved >= 160 m is named. Out-and-backs on
    mostly-sidepath stretches are not offered and a mostly-sidepath through variant must remove
    LTS 3-4 riding (a sidewalk beside Boulevard is only worth it instead of Boulevard).
    Unverified access is flagged from 100 m (`unverified_flag_m`, options and route runs) with
    the miles in the text, not only when it is a majority. The marker (`tap`) is where the
    variant leaves the route ("At mile N"); `entry` is the first trail node the pruned variant
    actually rides and "right here / N mi away by road" is measured to it (before: 6 of 120
    fuzzed options had a marker up to 617 m off the variant). The 0.3 s wall-clock cap made
    options depend on server load (2 of 15 identical requests got none, `make screenshot`
    failed); `max_windows` now bounds the work and `time_cap_s` 2.0 is a safety net that
    returns `partial: true` and a "not finished" note instead of a misleading nearest line.
    Measured 168-181 ms for the 30-mile manual route; 340 fuzzed routes: mean 0.25 s, max
    0.82 s under load. The nearest fallback never names a network the route touches.
67. **A path earns credit for at most two passes.** The 15-mi Seek out headline ("4.6 mi
    car-free") was 1.17 mi of the Highlands Rail Trail ridden four times (chain [b, a, b]).
    `credit_miles` caps each edge at `loops.max_credit_passes` (2); route stats add
    `carfree_distinct_miles`, `carfree_distinct_verified_miles` and `carfree_max_passes`;
    trail loops may not ride a car-free edge more than twice; the reasons say "2.3 mi
    car-free on Highlands Rail Trail (bike path), 1.2 mi of path out and back". The anchor
    stretch via now goes off the chain's last trail node (off b after coming back to a sent
    the rider along the trail a third time). Trail candidates stretched by the generic
    stretch pass stay trail candidates (whole chain, guard, woods-free weights). carfree_miles
    itself still counts every pass: it is what the rider rides.
68. **Trail loops respect direction, woods and LTS 4.** With a chosen bearing, networks whose
    entry lies more than `anchors.max_bearing_off_deg` (60: one 30-degree step plus the 30
    the plain loops' via-points already spread) from it are skipped, also in the reserved
    slot; 45 would have dropped the Highlands Rail Trail (entry at 44 deg) for an E request,
    where no plain loop reaches the window either. Trail chains route with woods trails
    x1e6 and are rejected above 0.05 woods miles or with any closed mile (18 mi E Seek out
    #1 rode 1.78 mi of Posts Brook Trail). The stress guard checks LTS 4 on its own and is
    stricter for Prefer: LTS 3-4 <= quietest plain in-window + {prefer 1.0, seek 1.5} mi and
    LTS 4 <= + {prefer 0.5, seek 2.5} mi. So the default Prefer no longer offers the 15-mi
    Highlands loop (3.27 mi LTS 4 on Union Avenue against 1.08 for Miller Road); the test
    that pinned Prefer >= 1.5 car-free now pins the guard instead. The Seek out reserved
    slot needs distinct verified miles, no woods or closed miles, the stress guard and the
    direction: better empty than a White Trail loop.
69. **Classification fixes from the review.** OSM packed + agency rough -> rough unless a
    cycleway, a corridor name or a bike route vouches (`agency_rougher_wins`); cobblestone /
    unhewn_cobblestone are rough. Changed 3.2 mi within the graph (Yellow Trail 0.99, White's
    Road 0.69 + connector 0.47, Skylands Trail 0.66, Birchwood Loop 0.38 -> class -1). A
    class-3 network with fewer than `dead_end_cls3_min_access` (2) road accesses that touches
    woods or closed trails is not indexed (`Component.indexed`): Rye Cliff Road (only access
    Skyline Drive, LTS 4), Chicken House Road/Manor Trail, Old Jungle Habitat Entrance and an
    unnamed 0.6 mi track off Green Pond Road; 17 networks stay indexed.
70. **Wording and UI.** "by quiet roads" only when the way there has < 0.1 mi LTS 3-4;
    otherwise "Nearest car-free path: Highlands Rail Trail, 4.9 mi away by road (1.8 mi on
    busy roads, mostly Union Avenue (CR 511))"; the UI shows the server's text. The hint sits
    above the candidates and its button ("Plan a loop that rides it") sets Seek out (shown,
    not remembered) and the distance to ceil(2 x road miles + 2 x min(trail, 2 mi)) with the
    access point as must-visit: 14 mi gives "NE 14.0 mi loop via Highlands Rail Trail" with
    1.4 mi car-free (a single must-visit at Prefer rode 0 mi of it). Option markers and card
    badges are letters (A, B, C), not digits like the via-points; overlap with via markers is
    not resolved beyond that. The phone fit pads right by the control column + 14 px and the
    screenshot script asserts no option marker centre is under a map control. "Car-free
    option: the X is right here; see Car-free options" (was "right here here"). The applied
    name uses the new distance; /route cuts names to 120 characters instead of a 422 (the
    old test expected 422); list-type error details are formatted. A stress-limit or car-free
    change that reroutes over an applied version says so in a toast. Turnaround hints are
    found over the whole route and runs merge name variants ("Phase 1") and gaps <= 60 m.
71. **Measured after the review round** (2026-10-18). Off / Prefer / Seek, 5/10/15 mi:
    5 mi #1 "NW 5.1 mi loop via Myrtle Avenue" all three, no car-free, ~6.4 s; 10 mi #1 "N
    10.5 mi loop via Star Lake Road" all three, 1.4-1.7 s, hint as in 70; 15 mi #1 "NW 15.2
    mi loop via Hearthstone Drive" all three (2.4 / 2.8 / 4.0 s), Seek out adds "NE 14.5 mi
    loop via Highlands Rail Trail" 2.35 mi car-free (1.17 distinct, 2 passes, LTS 3-4 3.72,
    LTS 4 3.27); every candidate 0 woods / 0 closed miles. Sweep 8/12/18/25/35 mi x N/E/S/W
    at Prefer and Seek: no candidate more than 60 deg off, no trail candidate with woods or a
    third pass; plain loops still carry woods at 25 mi SW (Stonybrook Road 0.23 mi) and 35 mi
    N (Glenwild Avenue 0.69 mi), as with Off (not changed here). Manual route home ->
    (40.965, -74.30) -> (40.975, -74.28) -> home: Pompton Valley out-and-back (+2.1 mi, 2.1
    car-free, applied 32.31 mi, 0 closed) and Morris Canal Greenway (+0.9 mi, 0.9 mi
    unverified, now flagged), trail_options 168-181 ms.
