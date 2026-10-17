export const meta = {
  name: 'quietloops-review-fixes',
  description: 'Apply independent review fixes to QuietLoops in parallel, then adversarially verify each',
  phases: [
    { title: 'Fix', detail: 'one agent per disjoint file group' },
    { title: 'Verify', detail: 'independent reviewer tries to refute each fix' },
  ],
}

const ROOT = 'C:/Users/krist/Documents/Dev/Cycling Route Charter'
const COMMON = `Repo: "${ROOT}" (Windows, Python venv at .venv/Scripts/python.exe, ruff configured in pyproject.toml, line length 100). Read docs/BRIEF.md sections you need and the files you touch before editing. IMPORTANT constraints: edit ONLY the files listed for your task (other agents are editing other files concurrently). Do NOT run make build, make screenshot, or any pytest that needs data/derived/graph.pkl (the graph is being rebuilt right now and the file may be half-written); pure-logic tests and ruff (.venv/Scripts/python -m ruff check . and ruff format <your files>) are fine. Do not git commit. Keep the code style of the surrounding code. When done, return a short report: what you changed (file:function), how you verified it, and any caveat.`

const FIX_SCHEMA = { type: 'object', properties: { report: { type: 'string' }, files: { type: 'array', items: { type: 'string' } } }, required: ['report', 'files'] }
const VERDICT = { type: 'object', properties: { ok: { type: 'boolean' }, problems: { type: 'string' } }, required: ['ok', 'problems'] }

const TASKS = [
  {
    key: 'snap-to-edge',
    files: ['src/quietloops/graph.py'],
    prompt: `Task: input coordinates must snap to the nearest routable EDGE, not the nearest node (brief Phase 2.1). In src/quietloops/graph.py, RoutingGraph.snap(lat, lon) currently queries a KD-tree of routable node coordinates (self.tree over self.routable_idx). Replace it with edge-based snapping: in _build_lookups build a densified vertex KD-tree over all routable edges (every geometry vertex of rg.edge_data(e)["geom_m"] plus interpolated points every ~15 m along long segments, each tagged with its edge index e — the same idea as TrackMatcher in src/quietloops/gpx.py, which you may read but must not edit). snap() finds the nearest densified point, takes its edge e, and returns the endpoint of e (eu[e] or ev[e]) that is nearer to the query point in projected coordinates. Keep the method signature (returns an int node index) so routing.py/loops.py keep working; keep self.tree/self.routable_idx available (other code may use them). Keep build time reasonable (numpy vectorised densification; ~111k directed edges, you can densify only one direction per eid via self.eid_to_edges or self._keep). Also add a method snap_point(lat, lon) -> (node_index, lon, lat_of_nearest_point_on_edge, distance_m) for later use. Verify with a small pure-logic reasoning or by constructing a tiny RoutingGraph is not practical; instead run ruff and a syntax check (.venv/Scripts/python -c "import quietloops.graph"). Caveat you must respect: scipy cKDTree is already imported.`,
  },
  {
    key: 'u-turn',
    files: ['src/quietloops/routing.py'],
    prompt: `Task: out-and-back routes have no turn entry at the turnaround because turn_list() in src/quietloops/routing.py merges consecutive edges with the same road name, so the outbound and return edges on the far road collapse into one group. Fix turn_list: when an edge is the reverse of the previous edge (rg.reverse[prev_edge] == e) start a new group even if the name matches, and make the turn type for that group "u-turn" (the existing _turn_type will likely already yield "u-turn" from the bearing delta of ~180 deg, but force it explicitly to be safe). Also make sure the sub-30 m stub merge does not swallow a u-turn group (a u-turn at a dead end can be short): keep groups whose type would be u-turn. Keep turn_count counting left/right/u-turn (see Route.to_dict). Add a focused unit test only if it can run without the built graph (probably not; then skip the test and say so). Run ruff.`,
  },
  {
    key: 'web-api',
    files: ['web/app.js', 'src/quietloops/api.py'],
    prompt: `Three tasks in web/app.js and src/quietloops/api.py.
(a) web/app.js drawUserPrefs(): the MapLibre source is created with data: "/stress.geojson" (a URL), so src._data is always a string and the function re-fetches the 24 MB file on every call (page load and every ban/prefer toggle). Restructure: on map load, fetch("/stress.geojson") ONCE into state.stress, then map.addSource("stress", {type:"geojson", data: state.stress}); drawUserPrefs() must use state.stress only and never fetch. Keep the layer definitions unchanged. Make sure scripts/screenshot.py's readiness checks still work: it waits for window.quietloops.map.loaded() and for map.getSource('stress') && map.isSourceLoaded('stress') — keep the source id "stress".
(b) web/app.js: the map centre is hardcoded to Butler (center: [-74.335, 40.9944]); CLAUDE.md says home lives only in config/settings.toml. Keep a harmless default centre but in loadConfig() call map.jumpTo({center: [h.lon, h.lat]}) using /api/config so a changed home recentres the map.
(c) src/quietloops/api.py input validation: /route currently accepts points: list[list[float]] and crashes with 500 on malformed pairs; use pydantic constraints so each point is exactly [lat, lon] with lat in [-90,90] and lon in [-180,180] (e.g. conlist(float, min_length=2, max_length=2) plus a field_validator), reject fewer than 1 point with 422; LoopsIn.mode must be "loop" or "out_and_back" (Literal); /gpx must return 422 (HTTPException) instead of 500 when the supplied route dict lacks geometry/turns or is malformed (wrap route_to_gpx in try/except (KeyError, IndexError, TypeError, ValueError)). Add GZipMiddleware (fastapi.middleware.gzip, minimum_size=1024) to the app so /stress.geojson is compressed. Verify api.py imports cleanly (.venv/Scripts/python -c "import quietloops.api") and ruff passes; you may run .venv/Scripts/python -m pytest tests/test_stress.py tests/test_elevation.py (no graph needed) but NOT tests/test_api.py. Check app.js for syntax with node --check web/app.js (node 20 is installed).`,
  },
  {
    key: 'screenshot',
    files: ['scripts/screenshot.py'],
    prompt: `Task in scripts/screenshot.py (Playwright capture script). (a) The manual-mode "route updates" check is vacuous: state.selected still holds the loop candidate chosen earlier, so wait_for_function("window.quietloops.state.selected && window.quietloops.state.selected.turns") passes immediately. Before the manual clicks, clear the selection with page.evaluate("window.quietloops.showRoute(null)") — NOTE: showRoute is NOT currently exported on window.quietloops in web/app.js (the export line is: window.quietloops = { state, map, generateLoops, selectCandidate, addVia, showTab }). You may NOT edit app.js (another agent owns it). Instead set it via page.evaluate("window.quietloops.state.selected = null; window.quietloops.map.getSource('route').setData({type:'FeatureCollection', features: []})"). After the clicks, assert via wait_for_function that state.selected exists AND state.selected.name starts with "Manual route" AND state.selected.snapped.length === state.vias.length + 2 (home + vias + home, since "Return home" is on); print those values. (b) The script hardcodes home for jumpTo ([-74.335, 40.9944]); instead read the home from the server: httpx.get(base + "/api/config").json()["home"] in run_size (pass base in; it already is) and use that lon/lat. Keep everything else (sizes, file names 01..04-{phone,desktop}.png, server start/stop) unchanged. Verify with ruff and .venv/Scripts/python -m py_compile scripts/screenshot.py. Do not run the script.`,
  },
]

phase('Fix')
const results = await pipeline(
  TASKS,
  t => agent(`${COMMON}\n\nFiles you may edit: ${t.files.join(', ')}.\n\n${t.prompt}`, { label: `fix:${t.key}`, phase: 'Fix', schema: FIX_SCHEMA }),
  (fix, t) => fix && agent(
    `${COMMON.replace('edit ONLY the files listed for your task', 'do NOT edit any files at all')}\n\nYou are a skeptical reviewer. Another agent claims to have completed this task:\n---\n${t.prompt}\n---\nIts report:\n---\n${fix.report}\n---\nRead the current contents of ${t.files.join(', ')} and try to REFUTE the claim: is the fix actually present, correct, complete, and free of regressions (syntax errors, broken callers elsewhere in src/quietloops or web/, ruff violations)? Run ruff check and a python import / node --check as appropriate (no graph-backed tests). Return ok=true only if you could not find a real problem; otherwise ok=false with concrete problems (file:line and why).`,
    { label: `verify:${t.key}`, phase: 'Verify', schema: VERDICT },
  ).then(v => ({ key: t.key, files: t.files, report: fix.report, verdict: v })),
)
return results
