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
