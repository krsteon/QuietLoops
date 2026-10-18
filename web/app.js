/* QuietLoops frontend: MapLibre map + loop panel + manual via-points + route card with
   "What to expect" and car-free options + trails & routes browse layer + "Open this view
   in…" link-outs + personal route library (import files / links, match, explain). */
(function () {
  "use strict";

  const LTS_COLORS = { 1: "#2e9e5b", 2: "#b5c400", 3: "#f28c1e", 4: "#d6322b" };
  const $ = (id) => document.getElementById(id);
  const state = {
    config: null,
    prefs: { hill_tolerance: 0.5, stress_cap: 4, carfree: 0.5 },
    originalRoute: null,  // the route a car-free version replaced ("Back to original")
    cfSelected: null,     // id of the car-free option shown on the map
    mode: "loop",
    candidates: [],
    selected: null,       // route dict currently drawn
    vias: [],             // [{lat, lon, marker}]
    closeLoop: true,
    userPrefs: { banned: [], preferred: [] },
    stress: null,         // /stress.geojson FeatureCollection, fetched once on load
    hoverMarker: null,
    busy: 0,
    mustVisit: null,      // {lat, lon, name} from "Plan a loop through here"
    tab: "loops",         // the open panel tab
    browse: {
      on: true,           // master toggle (remembered per browser)
      everywhere: false,  // also draw trails over the Loops / Manual / Route maps
      sources: null,      // /browse/sources payload
      off: new Set(),     // source ids the rider switched off
      overlays: new Set(),// overlay ids switched on
      shown: 0,           // features drawn for the current view
      loads: 0,           // completed /browse fetches (for the Playwright script)
      timer: null,
      abort: null,
    },
    linkouts: [],
    library: { entries: [], bookmarks: [], connectors: {} },
    imports: 0,           // completed imports (for the Playwright script)
  };
  // per-browser conveniences only; the page works the same when storage is unavailable
  function remember(key, value) { try { localStorage.setItem("ql." + key, JSON.stringify(value)); } catch (e) { /* ignore */ } }
  function recall(key, fallback) {
    try { const v = localStorage.getItem("ql." + key); return v === null ? fallback : JSON.parse(v); } catch (e) { return fallback; }
  }

  // ---------- helpers ----------
  function toast(msg, ms) {
    const t = $("toast");
    t.textContent = msg;
    t.style.display = "block";
    clearTimeout(t._timer);
    t._timer = setTimeout(() => (t.style.display = "none"), ms || 2600);
  }
  function busy(on, label) {
    state.busy += on ? 1 : -1;
    const b = $("busy");
    b.textContent = label || "Working…";
    b.style.display = state.busy > 0 ? "block" : "none";
  }
  async function api(path, body) {
    const opts = body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {};
    const r = await fetch(path, opts);
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = fmtDetail((await r.json()).detail) || msg; } catch (e) { /* ignore */ }
      throw new Error(msg);
    }
    return r;
  }
  // FastAPI's validation errors are a list of {loc, msg}; anything else is a string
  function fmtDetail(d) {
    if (Array.isArray(d)) return d.map((x) => (x && x.msg ? `${(x.loc || []).slice(1).join(".") || "request"}: ${x.msg}` : String(x))).join("; ");
    return d == null ? "" : String(d);
  }
  // text from open data sources goes into popups: always escape it
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function safeUrl(u) { return typeof u === "string" && /^https?:\/\//i.test(u) ? u : null; }
  function milesBetween(lat1, lon1, lat2, lon2) {
    const R = 3958.8, r = Math.PI / 180;
    const a = Math.sin(((lat2 - lat1) * r) / 2) ** 2 + Math.cos(lat1 * r) * Math.cos(lat2 * r) * Math.sin(((lon2 - lon1) * r) / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(a));
  }
  function bearingTo(lat1, lon1, lat2, lon2) {
    const r = Math.PI / 180, y = Math.sin((lon2 - lon1) * r) * Math.cos(lat2 * r);
    const x = Math.cos(lat1 * r) * Math.sin(lat2 * r) - Math.sin(lat1 * r) * Math.cos(lat2 * r) * Math.cos((lon2 - lon1) * r);
    return ((Math.atan2(y, x) / r) + 360) % 360;
  }
  function fmtHills(v) {
    v = parseFloat(v);
    return v <= 0.2 ? "avoid climbs" : v < 0.5 ? "gentle" : v < 0.8 ? "medium" : v < 1 ? "hilly ok" : "climbs are free";
  }
  function showTab(name) {
    document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
    document.querySelectorAll(".tab").forEach((s) => s.classList.toggle("on", s.id === name));
    $("panel").classList.remove("collapsed");
    $("content").scrollTop = 0;
    const ready = state.browse.sources && map.getLayer("browse-library");
    const was = ready ? [libraryVisible(), trailsVisible()].join() : "";
    state.tab = name;
    // trails show in the Trails tab (elsewhere only when the rider asks); the rider's own
    // tracks only in the Library and Trails tabs
    if (ready) {
      applyBrowseVisibility();
      if (name !== "trails") closeTrailPopup();
      if ([libraryVisible(), trailsVisible()].join() !== was) { updateBrowseAttribution(); loadBrowse(); }
    }
  }

  // ---------- map ----------
  const map = new maplibregl.Map({
    container: "map",
    style: {
      version: 8,
      // keyless glyph server for road-name labels (Open Sans / Noto)
      glyphs: "https://demotiles.maplibre.org/font/{fontstack}/{range}.pbf",
      sources: {
        osm: {
          type: "raster",
          tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
          tileSize: 256,
          attribution: "© OpenStreetMap contributors",
          maxzoom: 19,
        },
      },
      layers: [{ id: "osm", type: "raster", source: "osm", paint: { "raster-saturation": -0.6, "raster-opacity": 0.85 } }],
    },
    center: [-74.335, 40.9944], // placeholder; loadConfig() recentres on the configured home
    zoom: 12.5,
    // our own control (below) so trail-source credits can follow the enabled layers
    attributionControl: false,
  });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  map.addControl(new maplibregl.GeolocateControl({ trackUserLocation: false }), "top-right");
  // "Open this view in…" as a map button, reachable from every tab
  map.addControl({
    onAdd() {
      const d = document.createElement("div");
      d.className = "maplibregl-ctrl maplibregl-ctrl-group";
      d.innerHTML = '<button type="button" class="linkout-btn" title="Open this view in…" aria-label="Open this view in another map">↗</button>';
      d.querySelector("button").addEventListener("click", openLinkouts);
      return d;
    },
    onRemove() {},
  }, "top-right");
  let attribCtl = null;
  function setAttribution(extra) {
    if (attribCtl) map.removeControl(attribCtl);
    // wide screens: the full credit line, always visible. Phones: MapLibre's compact (i)
    // button, folded (expanded, several trail credits cover the map and the trail card's
    // button), and CSS keeps it above the bottom sheet so it can be tapped. Full credits
    // are also listed in the Trails tab.
    const compact = window.innerWidth < 900;
    attribCtl = new maplibregl.AttributionControl({ compact, customAttribution: extra && extra.length ? extra : undefined });
    map.addControl(attribCtl, "bottom-right");
    const el = compact && map.getContainer().querySelector(".maplibregl-ctrl-attrib");
    if (el) el.classList.remove("maplibregl-compact-show");
  }
  setAttribution([]);

  const empty = { type: "FeatureCollection", features: [] };

  map.on("load", async () => {
    // fetch the stress network once; drawUserPrefs() reuses state.stress instead of re-fetching
    try {
      state.stress = await (await api("/stress.geojson")).json();
    } catch (e) {
      state.stress = empty;
      toast("No stress map yet: run `make build`.", 6000);
    }
    map.addSource("stress", { type: "geojson", data: state.stress });
    map.addSource("bans", { type: "geojson", data: empty });
    map.addSource("route", { type: "geojson", data: empty });
    map.addSource("userprefs", { type: "geojson", data: empty });

    map.addLayer({
      id: "stress-line", type: "line", source: "stress",
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": ["match", ["get", "lts"], 1, LTS_COLORS[1], 2, LTS_COLORS[2], 3, LTS_COLORS[3], 4, LTS_COLORS[4], "#999"],
        "line-width": ["interpolate", ["linear"], ["zoom"], 10, 0.8, 13, 2.2, 16, 5],
        "line-opacity": ["case", ["get", "routable"], 0.85, 0.35],
      },
    });
    // bans: wide translucent red + dashed dark red on top = hatched look
    map.addLayer({ id: "ban-glow", type: "line", source: "bans", paint: { "line-color": "#d6322b", "line-width": 9, "line-opacity": 0.28 } });
    map.addLayer({ id: "ban-dash", type: "line", source: "bans", paint: { "line-color": "#8e0000", "line-width": 3, "line-dasharray": [1.2, 1.2] } });
    // user bans/preferences
    map.addLayer({
      id: "userprefs-line", type: "line", source: "userprefs",
      paint: { "line-color": ["match", ["get", "kind"], "banned", "#8e0000", "#1a73e8"], "line-width": 7, "line-opacity": 0.45, "line-dasharray": [0.6, 1.2] },
    });
    // trails & routes (browse) sit above the stress/ban layers and under the route
    map.addSource("browse", { type: "geojson", data: empty });
    // route
    // the drawn route is coloured by LTS class like the stress layer; a dark casing
    // separates it from the thinner roads underneath, banned stretches are dashed
    addBrowseLayers();
    // "What to expect" highlight: a glow under the route for a stretch, a ring for a point
    map.addSource("route-hl", { type: "geojson", data: empty });
    map.addLayer({ id: "route-hl-line", type: "line", source: "route-hl", filter: ["==", ["geometry-type"], "LineString"], layout: { "line-cap": "round", "line-join": "round" }, paint: { "line-color": "#ffd400", "line-width": 20, "line-opacity": 0.85 } });
    map.addLayer({ id: "route-casing", type: "line", source: "route", layout: { "line-cap": "round", "line-join": "round" }, paint: { "line-color": "#1b2a4a", "line-width": 10, "line-opacity": 0.9 } });
    map.addLayer({
      id: "route-line", type: "line", source: "route",
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": ["match", ["get", "lts"], 1, LTS_COLORS[1], 2, LTS_COLORS[2], 3, LTS_COLORS[3], 4, LTS_COLORS[4], "#1a73e8"],
        "line-width": 5,
      },
    });
    map.addLayer({ id: "route-banned", type: "line", source: "route", filter: ["==", ["get", "banned"], true], layout: { "line-cap": "butt" }, paint: { "line-color": "#fff", "line-width": 2, "line-dasharray": [1, 2] } });
    map.addLayer({ id: "route-hl-point", type: "circle", source: "route-hl", filter: ["==", ["geometry-type"], "Point"], paint: { "circle-radius": 13, "circle-color": "rgba(255,212,0,0.35)", "circle-stroke-color": "#1b2a4a", "circle-stroke-width": 3 } });
    // road names along every road, drawn above the route so they stay readable
    map.addLayer({
      id: "road-labels", type: "symbol", source: "stress", minzoom: 13.5,
      layout: {
        "symbol-placement": "line",
        "text-field": ["coalesce", ["get", "name"], ["get", "ref"], ""],
        "text-font": ["Noto Sans Regular"],
        "text-size": ["interpolate", ["linear"], ["zoom"], 13.5, 10, 16, 13, 18, 15],
        "text-max-angle": 30,
        "symbol-spacing": 300,
        "text-padding": 4,
        "text-letter-spacing": 0.02,
      },
      paint: { "text-color": "#1d1d1f", "text-halo-color": "rgba(255,255,255,0.92)", "text-halo-width": 2 },
    });
    // car-free options: a dashed preview of the tapped variant (under the browse highlight)
    // and numbered teal markers at each tap-in point (above everything, >= 28 px to tap)
    map.addSource("carfree-preview", { type: "geojson", data: empty });
    map.addLayer({ id: "carfree-preview-casing", type: "line", source: "carfree-preview", layout: { "line-cap": "round", "line-join": "round" }, paint: { "line-color": "#fff", "line-width": 10, "line-opacity": 0.95 } }, "browse-selected");
    map.addLayer({ id: "carfree-preview-line", type: "line", source: "carfree-preview", layout: { "line-cap": "butt", "line-join": "round" }, paint: { "line-color": CF_COLOR, "line-width": 6, "line-dasharray": [1.4, 0.9] } }, "browse-selected");
    map.addSource("carfree-options", { type: "geojson", data: empty });
    map.addLayer({ id: "carfree-options-circle", type: "circle", source: "carfree-options", paint: { "circle-radius": 14, "circle-color": CF_COLOR, "circle-stroke-color": "#fff", "circle-stroke-width": 2.5 } });
    map.addLayer({ id: "carfree-options-num", type: "symbol", source: "carfree-options", layout: { "text-field": ["get", "n"], "text-font": ["Noto Sans Regular"], "text-size": 14, "text-allow-overlap": true, "text-ignore-placement": true }, paint: { "text-color": "#fff" } });

    await loadConfig();
    await loadBans();
    initBrowse();
    initLibrary();
    map.on("click", "stress-line", onRoadClick);
    map.on("mouseenter", "stress-line", () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", "stress-line", () => (map.getCanvas().style.cursor = ""));
    map.on("click", (e) => { const id = cfMarkerAt(e); if (id) { e.originalEvent._cfHit = true; selectOption(id, true); } });
    map.on("mouseenter", "carfree-options-circle", () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", "carfree-options-circle", () => (map.getCanvas().style.cursor = ""));
    map.on("click", onMapClick);
    map.on("click", onBrowseClick);
    map.on("moveend", scheduleBrowse);
  });

  async function loadConfig() {
    try {
      state.config = await (await api("/api/config")).json();
      state.userPrefs = state.config.user_prefs || state.userPrefs;
      const h = state.config.home;
      map.jumpTo({ center: [h.lon, h.lat] });
      const el = document.createElement("div");
      el.className = "home-marker";
      el.title = h.name;
      new maplibregl.Marker({ element: el }).setLngLat([h.lon, h.lat]).addTo(map);
      $("subtitle").textContent = `${state.config.radius_miles} mi around ${h.name}`;
      renderPrefsSummary();
      drawUserPrefs();
    } catch (e) {
      $("subtitle").textContent = "no graph built yet";
      toast("Server has no graph: run `make build`.", 6000);
    }
  }

  async function loadBans() {
    try {
      const data = await (await api("/bans")).json();
      const features = data.features.map((f) => ({ type: "Feature", properties: { id: f.properties.id, name: f.properties.name }, geometry: f.matched_geometry }));
      map.getSource("bans").setData({ type: "FeatureCollection", features });
    } catch (e) { /* bans are optional for the map */ }
  }

  function drawUserPrefs() {
    // highlight banned / preferred roads using the stress geometry cached in state.stress
    const fc = state.stress;
    const src = map.getSource("userprefs");
    if (!fc || !fc.features || !src) return;
    const b = new Set(state.userPrefs.banned), p = new Set(state.userPrefs.preferred);
    const features = fc.features.filter((f) => b.has(f.properties.eid) || p.has(f.properties.eid))
      .map((f) => ({ type: "Feature", geometry: f.geometry, properties: { kind: b.has(f.properties.eid) ? "banned" : "preferred" } }));
    src.setData({ type: "FeatureCollection", features });
  }

  // ---------- loops tab ----------
  $("distance").addEventListener("input", (e) => ($("distance-val").textContent = e.target.value));
  $("hills").addEventListener("input", (e) => ($("hills-val").textContent = fmtHills(e.target.value)));
  $("hills-val").textContent = fmtHills($("hills").value);
  document.querySelectorAll("#cap button").forEach((b) => b.addEventListener("click", () => {
    document.querySelectorAll("#cap button").forEach((x) => x.classList.toggle("on", x === b));
    state.prefs.stress_cap = parseInt(b.dataset.v, 10);
    if (state.vias.length) rerouteManual("stress limit changed");
  }));
  document.querySelectorAll("#mode button").forEach((b) => b.addEventListener("click", () => {
    document.querySelectorAll("#mode button").forEach((x) => x.classList.toggle("on", x === b));
    state.mode = b.dataset.v;
  }));
  // car-free paths: Off / Prefer / Seek out (remembered); Manual mode uses the same value
  function setCarfree(v, save) {
    state.prefs.carfree = v;
    document.querySelectorAll("#carfree button").forEach((x) => x.classList.toggle("on", parseFloat(x.dataset.v) === v));
    if (save) remember("carfree", v);
  }
  setCarfree([0, 0.5, 1].includes(recall("carfree", 0.5)) ? recall("carfree", 0.5) : 0.5, false);
  document.querySelectorAll("#carfree button").forEach((b) => b.addEventListener("click", () => {
    setCarfree(parseFloat(b.dataset.v), true);
    if (state.vias.length) rerouteManual("car-free preference changed");
  }));
  document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
  $("handle").addEventListener("click", () => $("panel").classList.toggle("collapsed"));
  // the map's bottom controls (attribution) sit above the phone's bottom sheet; the sheet
  // changes height when collapsed or when a tab opens it again
  new MutationObserver(() => document.body.classList.toggle("sheet-collapsed", $("panel").classList.contains("collapsed")))
    .observe($("panel"), { attributes: true, attributeFilter: ["class"] });

  $("generate").addEventListener("click", generateLoops);

  async function generateLoops() {
    const mv = state.mustVisit;
    let bearing = $("bearing").value === "" ? null : parseFloat($("bearing").value);
    // with a must-visit point and no chosen direction, head towards the point
    if (mv && bearing === null && state.config) bearing = Math.round(bearingTo(state.config.home.lat, state.config.home.lon, mv.lat, mv.lon));
    const body = {
      distance_mi: parseFloat($("distance").value),
      hill_tolerance: parseFloat($("hills").value),
      stress_cap: state.prefs.stress_cap,
      mode: state.mode,
      bearing,
      must_visit: mv ? [[mv.lat, mv.lon]] : [],
      n: 5,
      prefs: currentPrefs(),
    };
    $("generate").disabled = true;
    busy(true, "Searching quiet loops…");
    try {
      const data = await (await api("/loops", body)).json();
      state.candidates = data.candidates;
      renderCandidates();
      renderCarfreeHint(data.carfree_hint);
      if (state.candidates.length) selectCandidate(0);
      else toast("No loops found; try another distance or direction.");
    } catch (e) {
      toast("Loop search failed: " + e.message, 5000);
    } finally {
      busy(false);
      $("generate").disabled = false;
    }
  }

  function currentPrefs() {
    return {
      hill_tolerance: parseFloat($("hills").value),
      stress_cap: state.prefs.stress_cap,
      carfree: state.prefs.carfree,
    };
  }

  // "No car-free path fits this loop from home. Nearest: …" under the candidates
  function renderCarfreeHint(h) {
    const box = $("carfree-hint");
    box.style.display = h ? "block" : "none";
    if (!h) return;
    // the server's wording: "by quiet roads" only when the way there is quiet
    $("carfree-hint-text").textContent = `No car-free path fits this loop from home. ${h.text}`;
    $("carfree-hint-plan").onclick = () => planTrailLoop(h);
  }
  // a loop that rides the nearest path: Seek out, through its nearest access point, long
  // enough to get there and back plus up to 2 mi of trail each way
  function planTrailLoop(h) {
    const need = Math.ceil(2 * h.by_road_mi + 2 * Math.min(h.trail_mi || 1, 2));
    const seek = state.prefs.carfree < 1;
    if (seek) setCarfree(1, false);  // shown in the control, not remembered
    planLoopThrough(h.lat, h.lon, h.trail, need, seek ? "Car-free paths set to Seek out" : "");
  }

  function ltsBar(m) {
    const total = Object.values(m).reduce((a, b) => a + b, 0) || 1;
    return `<div class="ltsbar">${[1, 2, 3, 4].map((c) => `<i style="width:${(100 * (m[c] || 0)) / total}%;background:${LTS_COLORS[c]}"></i>`).join("")}</div>`;
  }
  function ltsNums(m) {
    return `<div class="ltsnums">${[1, 2, 3, 4].map((c) => `<span class="l${c}">${(m[c] || 0).toFixed(1)} mi</span>`).join("")}</div>`;
  }
  function miniProfile(profile) {
    if (!profile || profile.length < 2) return "";
    const xs = profile.map((p) => p[0]), ys = profile.map((p) => p[1]);
    const x0 = 0, x1 = Math.max(...xs) || 1, y0 = Math.min(...ys), y1 = Math.max(...ys);
    const W = 300, H = 36;
    const pts = profile.map((p) => `${((p[0] - x0) / (x1 - x0)) * W},${H - ((p[1] - y0) / ((y1 - y0) || 1)) * (H - 4) - 2}`);
    return `<svg class="mini" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><path d="M0,${H} L${pts.join(" L")} L${W},${H} Z" fill="#dbe7fb"/><path d="M${pts.join(" L")}" fill="none" stroke="#1a73e8" stroke-width="1.5"/></svg>`;
  }

  function renderCandidates() {
    const box = $("candidates");
    box.innerHTML = "";
    state.candidates.forEach((c, i) => {
      const div = document.createElement("div");
      div.className = "cand";
      div.dataset.index = i;
      const viol = c.violations.length ? `<div class="viol">⚠ ${c.violations.map((v) => `${esc(v.road)} ${v.miles} mi`).join(", ")}</div>` : "";
      const chips = [];
      if ((c.carfree_miles || 0) >= 0.1) chips.push(`<span class="cf-chip">${c.carfree_miles.toFixed(1)} mi car-free</span>`);
      const nOpt = ((c.trail_options || {}).options || []).length;
      if (nOpt) chips.push(`<span class="cf-chip opt">${nOpt === 1 ? "trail option" : nOpt + " trail options"}</span>`);
      div.innerHTML = `
        <div class="title"><span>#${c.rank} ${esc(c.name)}</span><span>${c.distance_mi.toFixed(1)} mi</span></div>
        <div class="stats">${c.gain_ft} ft gain · max ${c.max_grade_pct}% · ${c.turn_count} turns · ${c.crossings} crossings</div>
        ${ltsBar(c.miles_by_lts)}${ltsNums(c.miles_by_lts)}${chips.length ? `<div class="chipline">${chips.join("")}</div>` : ""}${viol}${miniProfile(c.profile)}
        <div class="reasons">${c.reasons.join(" · ")}</div>`;
      div.addEventListener("click", () => selectCandidate(i));
      box.appendChild(div);
    });
  }

  function selectCandidate(i) {
    document.querySelectorAll(".cand").forEach((d) => d.classList.toggle("on", parseInt(d.dataset.index, 10) === i));
    showRoute(state.candidates[i], { fit: true });
  }

  // ---------- route drawing + card ----------
  function showRoute(route, opts) {
    // a car-free version keeps the route it replaced; anything else starts afresh
    if (!(opts && opts.applied)) state.originalRoute = null;
    state.selected = route;
    state.cfSelected = null;
    drawCarfree(route);
    const segs = route && route.segments && route.segments.length ? route.segments : (route ? [{ lts: 0, banned: false, coords: route.geometry }] : []);
    const fc = { type: "FeatureCollection", features: segs.map((s) => ({ type: "Feature", geometry: { type: "LineString", coordinates: s.coords }, properties: { lts: s.lts, banned: s.banned } })) };
    map.getSource("route").setData(fc);
    map.getSource("route-hl").setData(empty);
    renderRouteCard(route);
    if (route && opts && opts.fit) fitRoute(route);
  }
  function fitRoute(route) { fitCoords(route.geometry); }
  function fitCoords(coords, maxZoom) {
    const b = coords.reduce((bb, c) => bb.extend(c), new maplibregl.LngLatBounds(coords[0], coords[0]));
    const wide = window.innerWidth >= 900;
    // phones: keep the route (and the lettered option markers) clear of the zoom / locate
    // buttons in the top-right corner
    const ctrl = document.querySelector(".maplibregl-ctrl-top-right");
    const right = Math.max(30, (ctrl ? ctrl.getBoundingClientRect().width : 40) + 14);
    map.fitBounds(b, { padding: wide ? 60 : { top: 110, bottom: window.innerHeight * 0.48, left: 30, right }, duration: 500, maxZoom: maxZoom || 18 });
  }

  function renderRouteCard(r) {
    $("route-empty").style.display = r ? "none" : "block";
    $("route-card").style.display = r ? "block" : "none";
    if (!r) return;
    $("route-name").textContent = r.name || "Route";
    $("cf-applied").style.display = state.originalRoute ? "block" : "none";
    if (state.originalRoute) $("cf-applied-text").textContent = `Car-free version: ${r.cf_trail || "car-free path"} ·`;
    $("r-dist").textContent = r.distance_mi.toFixed(1);
    $("r-gain").textContent = r.gain_ft;
    $("r-grade").textContent = r.max_grade_pct + "%";
    $("r-ltsbar").outerHTML = ltsBar(r.miles_by_lts).replace("<div", '<div id="r-ltsbar"');
    $("r-ltsnums").outerHTML = ltsNums(r.miles_by_lts).replace("<div", '<div id="r-ltsnums"');
    $("r-viol").innerHTML = r.violations.length
      ? "⚠ Banned-road violations: " + r.violations.map((v) => `${v.road} (${v.miles} mi)`).join(", ")
      : "";
    const extras = [];
    if (r.unpaved_miles) extras.push(`${r.unpaved_miles} mi unpaved`);
    if (r.crossings) extras.push(`${r.crossings} major-road crossings`);
    if (r.repeated_fraction > 0.05) extras.push(`${Math.round(r.repeated_fraction * 100)}% repeated roads`);
    if (r.reasons) extras.push(r.reasons.join(" · "));
    if (r.match) extras.push(`track matched ${Math.round(r.match.quality * 100)}% (${r.match.matched_mi} of ${r.match.track_mi} mi)`);
    $("r-extra").textContent = extras.join(" · ");
    renderCarfreeOptions(r);
    renderExpect(r);
    renderProfile(r.profile);
    const turns = r.turns.filter((t) => t.type !== "finish");
    $("turns-summary").textContent = `Turns (${r.turn_count})`;
    $("turns").innerHTML = turns.map((t) => `<li><span class="at">${t.at_mi.toFixed(1)} mi</span><span class="dir">${t.type === "start" ? "Start on" : t.type}</span><span>${t.name} <span style="color:#6b6b70">(${t.distance_mi.toFixed(1)} mi)</span></span></li>`).join("")
      + `<li><span class="at">${r.distance_mi.toFixed(1)} mi</span><span class="dir">finish</span><span>${r.library_id ? "end of the track" : "back home"}</span></li>`;
    $("export-gpx").onclick = () => exportGpx(r);
    $("fit-route").onclick = () => fitRoute(r);
  }

  // ---------- car-free options (tap-ins onto rail-trails, greenways, bike paths) ----------
  const CF_COLOR = "#00796b";
  function cfOptions(r) { return (r && r.trail_options && r.trail_options.options) || []; }
  // options are lettered (A, B, C) so they never read like the numbered via-points
  function optLetter(n) { return String.fromCharCode(64 + n); }
  function drawCarfree(r) {
    const src = map.getSource("carfree-options");
    if (!src) return;
    const features = cfOptions(r).map((o) => ({ type: "Feature", geometry: { type: "Point", coordinates: [o.tap[1], o.tap[0]] }, properties: { id: o.id, n: optLetter(o.n) } }));
    src.setData({ type: "FeatureCollection", features });
    map.getSource("carfree-preview").setData(empty);
  }
  function statLine(o) {
    const sign = (v) => (v > 0 ? "+" : v < 0 ? "−" : "±");
    const bits = [`${sign(o.added_mi)}${Math.abs(o.added_mi).toFixed(1)} mi`, `${o.carfree_gain_mi.toFixed(1)} mi car-free`];
    if (o.lts34_removed_mi >= 0.05) bits.push(`−${o.lts34_removed_mi.toFixed(1)} mi LTS 3-4`);
    else if (o.lts34_net_mi >= 0.05) bits.push(`+${o.lts34_net_mi.toFixed(1)} mi LTS 3-4`);
    if (o.unpaved_added_mi >= 0.1) bits.push(`${o.unpaved_added_mi.toFixed(1)} mi unpaved`);
    if (o.gain_change_ft) bits.push(`${sign(o.gain_change_ft)}${Math.abs(o.gain_change_ft)} ft`);
    return bits.join(" · ");
  }
  function flagsOf(o) {
    const f = [];
    if (o.unverified) f.push(`${(o.unverified_mi || 0).toFixed(1)} mi with bike access not confirmed: check signs`);
    if (o.sidepath) f.push("path beside the road: watch driveways");
    return f.map((x) => `<span class="cf-flag">⚠ ${esc(x)}</span>`).join(" ");
  }
  function renderCarfreeOptions(r) {
    const box = $("r-cf"), list = $("r-cf-list"), near = $("r-cf-nearest");
    const tos = r.trail_options || null;
    const opts = cfOptions(r);
    list.innerHTML = "";
    near.innerHTML = "";
    const nearest = tos && tos.nearest;
    box.style.display = opts.length || nearest || (tos && tos.note) ? "block" : "none";
    if (!opts.length) {
      if (nearest) {
        near.innerHTML = `${esc(nearest.text)}<br><button class="small" id="cf-plan">Plan a loop that rides it</button>`;
        $("cf-plan").onclick = () => planTrailLoop(nearest);
      } else if (tos && tos.note) {
        near.textContent = `Car-free options ${tos.note}.`;
      }
      return;
    }
    // one card per trail; a trail with both kinds gets "Ride through" and "Out and back"
    const groups = [];
    opts.forEach((o) => {
      const g = groups.find((x) => x.trail === o.trail);
      if (g) g.opts.push(o); else groups.push({ trail: o.trail, cls: o.cls, label: o.label, opts: [o] });
    });
    groups.forEach((g) => {
      const div = document.createElement("div");
      div.className = "cf-opt";
      div.dataset.ids = g.opts.map((o) => o.id).join(" ");
      const rows = g.opts.map((o) => {
        const btn = g.opts.length > 1 ? (o.kind === "through" ? "Ride through" : "Out and back") : "Use this version";
        return `<div class="row2" data-id="${esc(o.id)}"><span class="cf-badge">${optLetter(o.n)}</span><div>
          <div class="txt">${esc(o.text)}</div><div class="stat">${esc(statLine(o))}</div>${flagsOf(o)}
          <div><button class="use" data-use="${esc(o.id)}">${btn}</button></div></div></div>`;
      }).join("");
      div.innerHTML = `<div class="head"><i class="tier t${g.cls}"></i>${esc(g.trail)} <small class="hint" style="margin:0">${esc(g.label)}</small></div>${rows}`;
      div.querySelectorAll(".row2").forEach((row) => row.addEventListener("click", (e) => {
        if (e.target.dataset.use) return;
        selectOption(row.dataset.id, false);
      }));
      div.querySelectorAll("button[data-use]").forEach((b) => b.addEventListener("click", () => applyOption(b.dataset.use)));
      list.appendChild(div);
    });
  }
  // draw the variant's changed stretch (dashed teal), bring its card into view, fit the map
  function selectOption(id, fromMap) {
    const r = state.selected;
    const o = cfOptions(r).find((x) => x.id === id);
    if (!o) return;
    state.cfSelected = id;
    map.getSource("carfree-preview").setData(o.preview && o.preview.length > 1 ? { type: "Feature", geometry: { type: "LineString", coordinates: o.preview }, properties: {} } : empty);
    document.querySelectorAll(".cf-opt").forEach((d) => d.classList.toggle("on", d.dataset.ids.split(" ").includes(id)));
    if (fromMap && state.tab !== "route") showTab("route");
    const row = document.querySelector(`.cf-opt .row2[data-id="${id}"]`);
    const card = row && row.closest(".cf-opt");
    if (card) {
      const c = $("content"), top = card.getBoundingClientRect().top - c.getBoundingClientRect().top + c.scrollTop - 8;
      c.scrollTo({ top: Math.max(0, top) });
    }
    if (o.preview && o.preview.length > 1) fitCoords(o.preview, 16);
  }
  async function applyOption(id) {
    const r = state.selected;
    const o = cfOptions(r).find((x) => x.id === id);
    if (!o) return;
    const original = state.originalRoute || r;
    // the applied version's own distance in its name (not the original's), within the
    // server's 120-character limit (library names can be long)
    const base = (original.name || "Route").replace(/ \+ .*$/, "").replace(/\b\d+(\.\d+)? mi\b/, `${o.distance_mi.toFixed(1)} mi`);
    const suffix = ` + ${o.trail}`;
    const name = (base.length + suffix.length > 120 ? base.slice(0, Math.max(0, 119 - suffix.length)) + "…" : base) + suffix;
    busy(true, "Building the car-free version…");
    try {
      const res = await fetch("/route", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: o.path, protect: o.protect || [], prefs: currentPrefs(), name: name.slice(0, 120) }) });
      if (res.status === 409) { toast("This route is out of date; plan it again.", 4000); return; }
      if (!res.ok) throw new Error(fmtDetail((await res.json().catch(() => ({}))).detail) || res.statusText);
      const v = await res.json();
      v.cf_trail = o.trail;
      state.originalRoute = original;
      showRoute(v, { applied: true, fit: true });
      $("content").scrollTo({ top: 0 });  // the "Car-free version · Back to original" header
      toast(`Car-free version: ${o.trail}`);
    } catch (e) { toast("Could not build that version: " + e.message, 4000); }
    finally { busy(false); }
  }
  function backToOriginal() {
    const o = state.originalRoute;
    if (!o) return;
    state.originalRoute = null;
    showRoute(o, { fit: true });
    $("content").scrollTo({ top: 0 });
  }
  $("cf-back").addEventListener("click", backToOriginal);
  // a tap on a numbered marker selects that option (and nothing else: no via-point, no card)
  function cfMarkerAt(e) {
    if (!map.getLayer("carfree-options-circle")) return null;
    const p = e.point, pad = 4;
    const hits = map.queryRenderedFeatures([[p.x - pad, p.y - pad], [p.x + pad, p.y + pad]], { layers: ["carfree-options-circle"] });
    return hits.length ? hits[0].properties.id : null;
  }

  // ---------- What to expect ----------
  function renderExpect(r) {
    const ex = r.explain;
    $("r-expect").style.display = ex ? "block" : "none";
    if (!ex) return;
    $("r-expect-sum").textContent = ex.summary;
    const list = $("r-expect-list");
    list.innerHTML = "";
    if (!ex.notes.length) list.innerHTML = '<li class="sev-info">Nothing to flag: quiet roads, no notable climbs or crossings.</li>';
    ex.notes.forEach((n) => {
      const li = document.createElement("li");
      li.className = "sev-" + n.severity;
      li.dataset.kind = n.kind;
      li.textContent = n.text;
      li.addEventListener("click", () => {
        list.querySelectorAll("li").forEach((x) => x.classList.toggle("on", x === li));
        if (n.option_id) { selectOption(n.option_id, true); return; }
        highlightNote(r, n);
      });
      list.appendChild(li);
    });
    $("r-expect-hint").style.display = ex.notes.length ? "block" : "none";
  }
  // route.profile[i][0] is the distance along the route at route.geometry[i]
  function stretchCoords(r, n) {
    const out = [];
    (r.profile || []).forEach((p, i) => { if (p[0] >= n.from_m - 1 && p[0] <= n.to_m + 1 && r.geometry[i]) out.push(r.geometry[i]); });
    return out;
  }
  function highlightNote(r, n) {
    const coords = n.to_m - n.from_m > 20 ? stretchCoords(r, n) : [];
    const src = map.getSource("route-hl");
    if (coords.length >= 2) {
      src.setData({ type: "Feature", geometry: { type: "LineString", coordinates: coords }, properties: {} });
      fitCoords(coords, 16.5);
    } else if (n.lon != null) {
      src.setData({ type: "Feature", geometry: { type: "Point", coordinates: [n.lon, n.lat] }, properties: {} });
      fitCoords([[n.lon, n.lat]], 16);
    }
  }

  function renderProfile(profile) {
    const svg = $("profile");
    svg.innerHTML = "";
    if (!profile || profile.length < 2) return;
    const W = 400, H = 110, padL = 34, padB = 16, padT = 6;
    const xs = profile.map((p) => p[0] / 1609.344), ys = profile.map((p) => p[1] * 3.28084);
    const xmax = Math.max(...xs) || 1;
    let ymin = Math.min(...ys), ymax = Math.max(...ys);
    if (ymax - ymin < 50) { ymax = ymin + 50; }
    const X = (x) => padL + (x / xmax) * (W - padL - 4);
    const Y = (y) => padT + (1 - (y - ymin) / (ymax - ymin)) * (H - padT - padB);
    const pts = xs.map((x, i) => `${X(x).toFixed(1)},${Y(ys[i]).toFixed(1)}`);
    const ns = "http://www.w3.org/2000/svg";
    const mk = (tag, attrs, text) => { const e = document.createElementNS(ns, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; svg.appendChild(e); return e; };
    mk("path", { d: `M${X(0)},${H - padB} L${pts.join(" L")} L${X(xmax)},${H - padB} Z`, fill: "#dbe7fb" });
    mk("path", { d: `M${pts.join(" L")}`, fill: "none", stroke: "#1a73e8", "stroke-width": 1.8 });
    [ymin, ymax].forEach((y) => { mk("line", { x1: padL, x2: W - 4, y1: Y(y), y2: Y(y), stroke: "#ddd", "stroke-width": 0.5 }); mk("text", { x: 2, y: Y(y) + 4, "font-size": 10, fill: "#6b6b70" }, Math.round(y) + " ft"); });
    for (let m = 0; m <= xmax; m += xmax > 12 ? 5 : xmax > 6 ? 2 : 1) mk("text", { x: X(m) - 4, y: H - 3, "font-size": 10, fill: "#6b6b70" }, m + (m === 0 ? " mi" : ""));
    const cursor = mk("line", { x1: 0, x2: 0, y1: padT, y2: H - padB, stroke: "#333", "stroke-width": 1, visibility: "hidden" });
    const dot = mk("circle", { r: 3.5, fill: "#1a73e8", stroke: "#fff", "stroke-width": 1.5, visibility: "hidden" });
    const readout = $("profile-readout");
    const onMove = (ev) => {
      const rect = svg.getBoundingClientRect();
      const px = (ev.touches ? ev.touches[0].clientX : ev.clientX) - rect.left;
      const xmi = Math.max(0, Math.min(xmax, ((px / rect.width) * W - padL) / (W - padL - 4) * xmax));
      let i = 0; while (i < xs.length - 1 && xs[i] < xmi) i++;
      cursor.setAttribute("x1", X(xs[i])); cursor.setAttribute("x2", X(xs[i])); cursor.setAttribute("visibility", "visible");
      dot.setAttribute("cx", X(xs[i])); dot.setAttribute("cy", Y(ys[i])); dot.setAttribute("visibility", "visible");
      readout.textContent = `${xs[i].toFixed(2)} mi · ${Math.round(ys[i])} ft`;
      const coord = state.selected && state.selected.geometry[i];
      if (coord) {
        if (!state.hoverMarker) { const el = document.createElement("div"); el.className = "hover-marker"; state.hoverMarker = new maplibregl.Marker({ element: el }); }
        state.hoverMarker.setLngLat(coord).addTo(map);
      }
    };
    const onLeave = () => { cursor.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); if (state.hoverMarker) state.hoverMarker.remove(); };
    svg.onmousemove = onMove; svg.ontouchmove = (e) => { onMove(e); e.preventDefault(); }; svg.ontouchstart = onMove;
    svg.onmouseleave = onLeave; svg.ontouchend = onLeave;
  }

  async function exportGpx(route) {
    try {
      const r = await api("/gpx", { route, name: route.name });
      const blob = await r.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = (route.name || "quietloops").replace(/[^A-Za-z0-9._-]+/g, "-") + ".gpx";
      document.body.appendChild(a); a.click(); a.remove();
      toast("GPX downloaded");
    } catch (e) { toast("GPX export failed: " + e.message); }
  }

  // ---------- manual mode ----------
  $("close-loop").addEventListener("click", () => {
    state.closeLoop = !state.closeLoop;
    $("close-loop").textContent = `Return home: ${state.closeLoop ? "on" : "off"}`;
    rerouteManual();
  });
  $("clear-vias").addEventListener("click", () => { state.vias.forEach((v) => v.marker.remove()); state.vias = []; renderVias(); showRoute(null); });

  function manualActive() { return $("manual").classList.contains("on"); }

  function onMapClick(e) {
    if (!manualActive()) return;
    if (e.defaultPrevented || (e.originalEvent && (e.originalEvent._roadHit || e.originalEvent._cfHit))) return;
    addVia(e.lngLat.lat, e.lngLat.lng);
  }

  function addVia(lat, lon) {
    const el = document.createElement("div");
    el.className = "via-marker";
    const marker = new maplibregl.Marker({ element: el, draggable: true }).setLngLat([lon, lat]).addTo(map);
    const via = { lat, lon, marker };
    marker.on("dragend", () => { const p = marker.getLngLat(); via.lat = p.lat; via.lon = p.lng; rerouteManual(); });
    // delete: right-click or long-press
    let timer = null;
    el.addEventListener("contextmenu", (ev) => { ev.preventDefault(); removeVia(via); });
    el.addEventListener("touchstart", () => { timer = setTimeout(() => removeVia(via), 600); }, { passive: true });
    el.addEventListener("touchend", () => clearTimeout(timer));
    el.addEventListener("touchmove", () => clearTimeout(timer));
    state.vias.push(via);
    renderVias();
    rerouteManual();
  }
  function removeVia(via) {
    via.marker.remove();
    state.vias = state.vias.filter((v) => v !== via);
    renderVias();
    rerouteManual();
  }
  function renderVias() {
    state.vias.forEach((v, i) => (v.marker.getElement().textContent = i + 1));
    $("via-list").textContent = state.vias.length ? `${state.vias.length} via-point(s): ` + state.vias.map((v, i) => `${i + 1} (${v.lat.toFixed(4)}, ${v.lon.toFixed(4)})`).join(", ") : "No via-points yet.";
  }

  let rerouteTimer = null, rerouteWhy = null;
  // why: shown when the reroute replaces an applied car-free version (the rider may be on
  // another tab and would not see the route change)
  function rerouteManual(why) {
    clearTimeout(rerouteTimer);
    if (why) rerouteWhy = why;
    rerouteTimer = setTimeout(doRerouteManual, 120);
  }
  async function doRerouteManual() {
    const why = rerouteWhy;
    rerouteWhy = null;
    const hadApplied = !!state.originalRoute;
    if (!state.vias.length) { if (manualActive()) showRoute(null); return; }
    const h = state.config.home;
    const points = [[h.lat, h.lon], ...state.vias.map((v) => [v.lat, v.lon])];
    busy(true, "Routing…");
    try {
      const r = await (await api("/route", { points, close_loop: state.closeLoop, prefs: currentPrefs() })).json();
      showRoute(r, { fit: false });
      if (r.violations.length) toast("⚠ Route uses banned road: " + r.violations.map((v) => v.road).join(", "), 4000);
      else if (hadApplied) toast(`Car-free version replaced: ${why || "the route was planned again"}`, 4000);
    } catch (e) { toast("Routing failed: " + e.message); }
    finally { busy(false); }
  }

  // ---------- road tap: ban / prefer ----------
  function onRoadClick(e) {
    if (!manualActive()) return;
    if (cfMarkerAt(e)) return;  // a car-free option marker sits on top of the road
    const f = e.features && e.features[0];
    if (!f) return;
    e.originalEvent._roadHit = true; e._roadHit = true;
    const p = f.properties;
    const eid = p.eid;
    const status = state.userPrefs.banned.includes(eid) ? "banned by you" : state.userPrefs.preferred.includes(eid) ? "preferred by you" : "";
    const html = `<b>${p.name || p.ref || "unnamed " + p.class}</b><br>LTS ${p.lts} · ${p.class} · ${p.maxspeed_tagged ? "" : "~"}${Math.round(p.maxspeed)} mph${p.maxspeed_tagged ? "" : " (assumed, no limit in OSM)"} · ${p.length_mi} mi${p.banned ? '<br><span style="color:#c62828;font-weight:600">banned by default rules</span>' : ""}${status ? "<br><i>" + status + "</i>" : ""}
      <div class="popup-actions"><button data-a="via" class="add-via">+ Via-point here</button></div>
      <div class="popup-actions"><button data-a="ban">Ban</button><button data-a="prefer">Prefer</button><button data-a="clear">Clear</button></div>`;
    const popup = new maplibregl.Popup({ closeButton: true, maxWidth: "260px" }).setLngLat(e.lngLat).setHTML(html).addTo(map);
    popup.getElement().querySelectorAll("button[data-a]").forEach((b) => b.addEventListener("click", async () => {
      if (b.dataset.a === "via") { popup.remove(); addVia(e.lngLat.lat, e.lngLat.lng); return; }
      try {
        state.userPrefs = await (await api("/prefs/toggle", { eid, action: b.dataset.a })).json();
        renderPrefsSummary(); drawUserPrefs(); popup.remove();
        toast(b.dataset.a === "clear" ? "Preference cleared" : `Road ${b.dataset.a === "ban" ? "banned" : "preferred"}; routes will avoid/favor it`);
        rerouteManual();
      } catch (err) { toast("Could not save preference: " + err.message); }
    }));
  }
  function renderPrefsSummary() {
    const b = state.userPrefs.banned.length, p = state.userPrefs.preferred.length;
    $("prefs-summary").textContent = `Your road preferences: ${b} banned, ${p} preferred (saved in config/user_prefs.json).`;
  }

  // ---------- trails & routes browse layer ----------
  const BIKE_COLORS = { yes: "#00695c", unverified: "#b26a00", no: "#5f6368", restricted: "#b71c1c" };
  const BIKE_LABELS = { yes: "Bikes allowed", unverified: "Bike use not stated by the source", no: "No bikes", restricted: "Restricted / permit only" };
  const KIND_LABELS = { trail: "Trails", designated_route: "Signed bike routes (OpenStreetMap)", tour: "NJDOT touring routes", library: "My library" };
  const KIND_ONE = { trail: "Trail", designated_route: "Bike route", tour: "Touring route", own_ride: "Ride I did", saved_route: "Saved route", club_route: "Club route" };
  const LIB_COLORS = { own_ride: "#6a1b9a", saved_route: "#3949ab", club_route: "#ad1457" };
  const BROWSE_LINES = ["browse-no", "browse-unverified", "browse-restricted", "browse-yes", "browse-library"];

  function addBrowseLayers() {
    const width = (lo, mid, hi) => ["interpolate", ["linear"], ["zoom"], 10, lo, 14, mid, 17, hi];
    // white casing keeps the trail colours readable over the LTS colours; routes and
    // tours get a tinted casing so they read as "designated" at a glance
    map.addLayer({
      id: "browse-casing", type: "line", source: "browse", filter: ["!=", ["get", "source"], "library"],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": ["match", ["get", "kind"], "designated_route", "#d9c2f0", "tour", "#ffd7a8", "#ffffff"],
        // zoom must be the outermost expression; the kind switch goes inside each stop
        "line-width": ["interpolate", ["linear"], ["zoom"], ...[[10, 2.6, 5], [14, 5.5, 9], [17, 8, 13]].flatMap(([z, trail, route]) => [z, ["case", ["==", ["get", "kind"], "trail"], trail, route]])],
        "line-opacity": 0.92,
      },
    });
    const line = (id, use, extra) => map.addLayer({
      id, type: "line", source: "browse", filter: ["==", ["get", "bike_use"], use],
      layout: { "line-join": "round", "line-cap": extra && extra.dash ? "butt" : "round" },
      paint: Object.assign({ "line-color": BIKE_COLORS[use], "line-width": width(1.2, 2.8, 4.2) }, extra && extra.dash ? { "line-dasharray": extra.dash } : {}, extra && extra.paint),
    });
    line("browse-no", "no", { paint: { "line-width": width(0.9, 2, 3), "line-opacity": 0.85 } });
    line("browse-unverified", "unverified", { dash: [2, 1.4] });
    line("browse-restricted", "restricted", { dash: [0.8, 1.2] });
    line("browse-yes", "yes");
    // the rider's own imported tracks (source "library"), coloured by kind
    map.addLayer({
      id: "browse-library", type: "line", source: "browse", filter: ["==", ["get", "source"], "library"],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": ["match", ["get", "kind"], "own_ride", LIB_COLORS.own_ride, "club_route", LIB_COLORS.club_route, LIB_COLORS.saved_route], "line-width": width(1.6, 3.4, 5), "line-opacity": 0.85 },
    });
    map.addLayer({
      id: "browse-selected", type: "line", source: "browse", filter: ["==", ["get", "id"], ""],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#1a73e8", "line-width": width(4, 7, 10), "line-opacity": 0.45 },
    }, "browse-casing");
  }

  // Trails & routes follow the Trails master toggle in every tab. The rider's own tracks are
  // drawn only in the Library tab and in the Trails tab (when trails are on): over the
  // Loops / Manual / Route maps they hid the LTS colours and looked like extra candidates.
  // One switch ("My library" chip = "My tracks on the map") turns them off in both.
  function libraryVisible() {
    const b = state.browse, t = state.tab;
    return !b.off.has("library") && (t === "library" || (t === "trails" && b.on));
  }
  // Trails & routes are drawn in the Trails tab; over the Loops / Manual / Route maps only
  // when the rider turns on "Also on the other tabs" (then the map legend explains them)
  function trailsVisible() {
    const b = state.browse;
    return b.on && (state.tab === "trails" || b.everywhere);
  }
  function applyBrowseVisibility() {
    const lib = libraryVisible(), trails = trailsVisible();
    const vis = (id, on) => map.getLayer(id) && map.setLayoutProperty(id, "visibility", on ? "visible" : "none");
    ["browse-casing", "browse-no", "browse-unverified", "browse-restricted", "browse-yes"].forEach((id) => vis(id, trails));
    vis("browse-library", lib);
    vis("browse-selected", trails || lib);
    $("legend-trails").style.display = trails ? "" : "none";
    renderLibShow();
  }
  // the source ids to fetch for the current tab and toggles
  function wantedSources() {
    return enabledSources().filter((s) => (s.id === "library" ? libraryVisible() : trailsVisible())).map((s) => s.id);
  }
  function renderLibShow() {
    const on = !state.browse.off.has("library");
    $("lib-show").classList.toggle("on", on);
    $("lib-show-state").textContent = on ? "on" : "off";
  }
  function toggleLibraryShown() {
    const b = state.browse;
    if (b.off.has("library")) b.off.delete("library"); else b.off.add("library");
    remember("browse.off", [...b.off]);
    renderBrowseChips();
    applyBrowseVisibility();
    updateBrowseAttribution();
    loadBrowse();
  }

  async function initBrowse() {
    const b = state.browse;
    b.on = recall("browse.on", true);
    b.off = new Set(recall("browse.off", []));
    b.overlays = new Set(recall("browse.overlays", []));
    b.everywhere = recall("browse.everywhere", false);
    $("browse-toggle").addEventListener("click", () => { b.on = !b.on; remember("browse.on", b.on); applyBrowseToggle(); });
    $("browse-everywhere").addEventListener("click", () => { b.everywhere = !b.everywhere; remember("browse.everywhere", b.everywhere); applyBrowseToggle(); });
    $("lib-show").addEventListener("click", toggleLibraryShown);
    $("open-in").addEventListener("click", openLinkouts);
    $("linkout-close").addEventListener("click", closeLinkouts);
    $("linkout-x").addEventListener("click", closeLinkouts);
    $("linkout-sheet").addEventListener("click", (e) => { if (e.target.id === "linkout-sheet") closeLinkouts(); });
    $("must-visit-clear").addEventListener("click", () => setMustVisit(null));
    try {
      b.sources = await (await api("/browse/sources")).json();
    } catch (e) {
      b.sources = { built: false, sources: [], overlays: [] };
    }
    try { state.linkouts = (await (await api("/linkouts")).json()).linkouts || []; } catch (e) { state.linkouts = []; }
    renderBrowseChips();
    renderOverlayChips();
    b.overlays.forEach((id) => setOverlay(id, true));
    applyBrowseToggle();
  }

  function applyBrowseToggle() {
    const b = state.browse;
    $("browse-toggle").classList.toggle("on", b.on);
    $("browse-toggle-state").textContent = b.on ? "on" : "off";
    $("browse-everywhere").classList.toggle("on", b.on && b.everywhere);
    $("browse-everywhere").disabled = !b.on;
    $("browse-everywhere-state").textContent = b.everywhere ? "on" : "off";
    applyBrowseVisibility();
    if (!b.on) closeTrailPopup();
    updateBrowseAttribution();
    renderBrowseStatus();
    loadBrowse();  // trails when on; the library tracks alone when only they are shown
  }

  function enabledSources() {
    const b = state.browse;
    return (b.sources.sources || []).filter((s) => s.enabled && s.count > 0 && !b.off.has(s.id));
  }

  function renderBrowseChips() {
    const b = state.browse, box = $("browse-chips");
    box.innerHTML = "";
    if (!b.sources.built) {
      box.innerHTML = `<p class="hint">No trail data yet: run <code>make layers</code> (or <code>make build</code>) and reload.</p>`;
    }
    ["trail", "designated_route", "tour", "library"].forEach((kind) => {
      const srcs = b.sources.sources.filter((s) => s.kind === kind && s.enabled && (kind !== "library" || s.count > 0));
      if (!srcs.length) return;
      const h = document.createElement("h3");
      h.textContent = KIND_LABELS[kind] || kind;
      box.appendChild(h);
      const row = document.createElement("div");
      row.className = "chips";
      srcs.forEach((s) => {
        const c = document.createElement("button");
        c.className = "chip" + (b.off.has(s.id) ? "" : " on");
        c.dataset.source = s.id;
        c.disabled = s.count === 0;
        c.title = s.count ? `${s.label}: ${s.count} features in the area` : `${s.label}: ${s.status}`;
        c.innerHTML = `${esc(s.label)} <small>${s.count}</small>`;
        c.addEventListener("click", () => {
          if (b.off.has(s.id)) b.off.delete(s.id); else b.off.add(s.id);
          remember("browse.off", [...b.off]);
          c.classList.toggle("on", !b.off.has(s.id));
          updateBrowseAttribution();
          applyBrowseVisibility();
          loadBrowse();
        });
        row.appendChild(c);
      });
      box.appendChild(row);
    });
  }

  function renderOverlayChips() {
    const b = state.browse, box = $("overlay-chips");
    box.innerHTML = "";
    (b.sources.overlays || []).forEach((o) => {
      const c = document.createElement("button");
      c.className = "chip" + (b.overlays.has(o.id) ? " on" : "");
      c.dataset.overlay = o.id;
      c.textContent = o.label;
      if (o.note) c.title = o.note;
      c.addEventListener("click", () => {
        const on = !b.overlays.has(o.id);
        if (on) b.overlays.add(o.id); else b.overlays.delete(o.id);
        remember("browse.overlays", [...b.overlays]);
        c.classList.toggle("on", on);
        setOverlay(o.id, on);
      });
      box.appendChild(c);
    });
  }

  function setOverlay(id, on) {
    const o = (state.browse.sources.overlays || []).find((x) => x.id === id);
    if (!o) return;
    const sid = "ov-" + id, lid = "ov-" + id + "-layer";
    if (on && !map.getSource(sid)) {
      // overlays draw above the stress map but under the trail lines, the blue highlight of
      // the tapped trail (browse-selected, the lowest browse layer) and the route; opaque
      // basemaps (position: below_stress) go under the stress lines instead
      const before = o.position === "below_stress" ? "stress-line" : "browse-selected";
      if (o.type === "vector") {
        map.addSource(sid, { type: "vector", url: o.url, attribution: o.attribution });
        map.addLayer({ id: lid, type: "line", source: sid, "source-layer": o.source_layer || "trail", paint: { "line-color": o.color || "#6d4c41", "line-width": ["interpolate", ["linear"], ["zoom"], 10, 0.6, 15, 2], "line-dasharray": [2, 1] } }, before);
      } else {
        map.addSource(sid, { type: "raster", tiles: o.tiles, tileSize: o.tile_size || 256, maxzoom: o.maxzoom || 18, attribution: o.attribution });
        map.addLayer({ id: lid, type: "raster", source: sid, paint: { "raster-opacity": o.opacity || 0.85 } }, before);
      }
    }
    if (map.getLayer(lid)) map.setLayoutProperty(lid, "visibility", on ? "visible" : "none");
  }

  function updateBrowseAttribution() {
    const b = state.browse;
    // map credits follow what is drawn now (no trail credits over the Loops map when the
    // trails are not shown there); the Trails tab lists every enabled source
    const shown = b.sources ? enabledSources().filter((s) => (s.id === "library" ? libraryVisible() : trailsVisible())) : [];
    setAttribution([...new Set(shown.map((s) => s.attribution).filter(Boolean))]);
    const credits = b.on && b.sources ? enabledSources().map((s) => s.attribution).filter(Boolean) : [];
    const notes = b.on && b.sources ? enabledSources().filter((s) => s.disclaimer).map((s) => `<p>${esc(s.label)}: ${esc(s.disclaimer)}</p>`) : [];
    $("browse-attrib").innerHTML = (credits.length ? `<p>Data: ${credits.map(esc).join(" · ")}</p>` : "") + notes.join("");
  }

  function renderBrowseStatus() {
    const b = state.browse;
    let msg = "Trails & routes are hidden.";
    if (b.on && b.sources && !browseReady()) msg = "No trail data built yet (make layers).";
    else if (b.on) msg = `${b.shown} trail/route lines in view${b.truncated ? " (zoom in for all)" : ""}. Tap a line for details.`;
    $("browse-status").textContent = msg;
  }

  function scheduleBrowse() {
    const b = state.browse;
    if (!browseReady()) return;
    clearTimeout(b.timer);
    b.timer = setTimeout(loadBrowse, 300);
  }

  // something to draw: the built layers, or at least the rider's own library
  function browseReady() { const s = state.browse.sources; return !!s && (s.built || s.library_count > 0); }

  // the view as [W, S, E, N] in -180..180: after panning across the antimeridian MapLibre
  // reports longitudes of a world copy (e.g. 285 for -75); shift the box by whole turns so
  // its centre is the wrapped centre. A view that still crosses the antimeridian (or is
  // wider than the world) asks for every longitude rather than dropping the far side.
  function viewBbox() {
    const bb = map.getBounds(), c = map.getCenter();
    const shift = c.lng - c.wrap().lng;
    const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    let w = bb.getWest() - shift, e = bb.getEast() - shift;
    if (w < -180 || e > 180) { w = -180; e = 180; }
    return [w, clamp(bb.getSouth(), -90, 90), e, clamp(bb.getNorth(), -90, 90)];
  }

  async function loadBrowse() {
    const b = state.browse;
    if (!browseReady()) return;
    const srcs = wantedSources();
    if (b.abort) b.abort.abort();
    if (!srcs.length) { map.getSource("browse").setData(empty); b.shown = 0; renderBrowseStatus(); return; }
    const bbox = viewBbox().map((v) => v.toFixed(5)).join(",");
    const q = new URLSearchParams({ bbox, zoom: map.getZoom().toFixed(1), sources: srcs.join(","), limit: "1500" });
    b.abort = new AbortController();
    try {
      const r = await fetch("/browse?" + q, { signal: b.abort.signal });
      if (!r.ok) throw new Error(r.statusText);
      const fc = await r.json();
      if (!wantedSources().length) return;
      map.getSource("browse").setData(fc);
      b.shown = fc.features.length;
      b.truncated = !!fc.truncated;
      b.loads += 1;
      renderBrowseStatus();
    } catch (e) {
      if (e.name !== "AbortError") toast("Could not load trails: " + e.message);
    }
  }

  let trailPopup = null;
  function closeTrailPopup() {
    if (trailPopup) trailPopup.remove();
    trailPopup = null;
    if (map.getLayer("browse-selected")) map.setFilter("browse-selected", ["==", ["get", "id"], ""]);
  }

  // Tap precedence: in the Manual tab a tap keeps its road ban/prefer/via-point meaning (the
  // trail layer is only drawn there); in every other tab a tap near a trail line opens its card.
  function onBrowseClick(e) {
    if (manualActive()) return;  // hidden layers (toggle off, other tab) return no hits
    if (cfMarkerAt(e)) return;
    const p = e.point, pad = 8;
    const hits = map.queryRenderedFeatures([[p.x - pad, p.y - pad], [p.x + pad, p.y + pad]], { layers: BROWSE_LINES });
    if (!hits.length) return;
    // the rider's own tracks first, then designated routes / tours over trails
    const rank = { own_ride: 0, saved_route: 0, club_route: 0, tour: 1, designated_route: 2, trail: 3 };
    hits.sort((a, b) => (rank[a.properties.kind] ?? 4) - (rank[b.properties.kind] ?? 4));
    if (hits[0].properties.source === "library") showLibraryCard(hits[0].properties, e.lngLat);
    else showTrailCard(hits[0].properties, e.lngLat);
  }

  function showLibraryCard(p, lngLat) {
    closeTrailPopup();
    map.setFilter("browse-selected", ["==", ["get", "id"], p.id]);
    const meta = [KIND_ONE[p.kind] || p.kind, p.date, (p.length_m / 1609.344).toFixed(1) + " mi"].filter(Boolean).map(esc).join(" · ");
    const url = safeUrl(p.url);
    const html = `<div class="trail-card"><b>${esc(p.name)}</b>
      <div class="meta">${meta}</div>
      ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">Open the original ↗</a>` : ""}
      <div class="src">My library (imported from ${esc(p.origin)})${p.attribution ? " · " + esc(p.attribution) : ""}</div>
      <button class="plan-loop">What to expect</button></div>`;
    trailPopup = new maplibregl.Popup({ closeButton: true, maxWidth: "270px" }).setLngLat(lngLat).setHTML(html).addTo(map);
    fitPopup(trailPopup);
    trailPopup.on("close", () => { if (map.getLayer("browse-selected")) map.setFilter("browse-selected", ["==", ["get", "id"], ""]); });
    trailPopup.getElement().querySelector("button.plan-loop").addEventListener("click", () => { closeTrailPopup(); matchLibrary(p.library_id); });
  }

  // pan the map so a popup lies inside the visible map: inside the left / right / top edges,
  // and above the bottom sheet on phones (a 270 px card on a 390 px screen can stick out)
  function fitPopup(popup) {
    const r = popup.getElement().getBoundingClientRect(), m = map.getContainer().getBoundingClientRect();
    const pad = 8;
    // phones: above the sheet and the (i) credits button that sits just above it
    const ctl = map.getContainer().querySelector(".maplibregl-ctrl-bottom-right");
    const ctlTop = ctl && ctl.childElementCount ? ctl.getBoundingClientRect().top : Infinity;
    const bottom = window.innerWidth < 900 ? Math.min(m.bottom, $("panel").getBoundingClientRect().top, ctlTop) - 8 : m.bottom - pad;
    let dx = 0, dy = 0;
    if (r.top < m.top + pad) dy = r.top - (m.top + pad);
    else if (r.bottom > bottom) dy = Math.min(r.bottom - bottom, r.top - (m.top + pad));
    // the top-right map buttons (zoom, locate, open-in) sit above the card: where the card
    // ends up beside them (after the vertical pan), keep it, and its own close (x) button,
    // left of them
    const btns = map.getContainer().querySelector(".maplibregl-ctrl-top-right");
    const b = btns && btns.childElementCount ? btns.getBoundingClientRect() : null;
    const top = r.top - dy, bot = r.bottom - dy;
    const under = b && top < b.bottom + pad && bot > b.top - pad && b.left - pad - r.width >= m.left + pad;
    const right = under ? b.left - pad : m.right - pad;
    if (r.width > m.width - 2 * pad || r.left < m.left + pad) dx = r.left - (m.left + pad);
    else if (r.right > right) dx = r.right - right;
    if (dx || dy) map.panBy([dx, dy], { duration: 250 });
  }

  function showTrailCard(p, lngLat) {
    closeTrailPopup();
    map.setFilter("browse-selected", ["==", ["get", "id"], p.id]);
    const src = (state.browse.sources.sources || []).find((s) => s.id === p.source) || {};
    const mi = (m) => (m / 1609.344).toFixed(m < 1609 ? 2 : 1);
    const length = p.full_length_m ? `${mi(p.length_m)} mi in this area (of ${mi(p.full_length_m)} mi)` : `${mi(p.length_m)} mi`;
    const meta = [KIND_ONE[p.kind] || p.kind, p.park, p.ref, p.surface ? "surface: " + p.surface : null, length].filter(Boolean).map(esc).join(" · ");
    const mtb = p.mtb === "yes" && p.bike_use === "yes" ? " (incl. mountain bikes)" : "";
    const url = safeUrl(p.url);
    const h = state.config && state.config.home;
    const far = h ? milesBetween(h.lat, h.lon, lngLat.lat, lngLat.lng) : 0;
    const outside = h && far > (state.config.radius_miles || 10) * 0.95;
    const restricted = p.bike_use === "no" || p.bike_use === "restricted";
    // another source that states something else for the same line (dedupe kept this one)
    let conflicts = p.bike_use_conflicts;
    if (typeof conflicts === "string") { try { conflicts = JSON.parse(conflicts); } catch (e) { conflicts = []; } }
    const srcLabel = (id) => ((state.browse.sources.sources || []).find((s) => s.id === id) || {}).label || id;
    const disagree = (Array.isArray(conflicts) ? conflicts : []).map((c) => `${srcLabel(c.source)} lists it as "${(BIKE_LABELS[c.bike_use] || c.bike_use).toLowerCase()}"`);
    const html = `<div class="trail-card"><b>${esc(p.name)}</b>
      <div class="meta">${meta}</div>
      <div class="status"><i class="sw ${esc(p.bike_use)}"></i>${esc(BIKE_LABELS[p.bike_use] || p.bike_use)}${esc(mtb)}</div>
      ${p.note ? `<div class="meta">${esc(p.note)}</div>` : ""}
      ${disagree.length ? `<div class="meta conflict">Sources disagree: ${disagree.map(esc).join("; ")}.</div>` : ""}
      ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">More info ↗</a>` : ""}
      <div class="src">${esc(src.label || p.source)}${p.attribution ? " · " + esc(p.attribution) : ""}${p.fetched_at ? " · fetched " + esc(String(p.fetched_at).slice(0, 10)) : ""}</div>
      <button class="plan-loop" ${outside ? "disabled" : ""}>${outside ? `Outside the ${state.config.radius_miles}-mile routing area` : "Plan a loop through here"}</button>
      ${restricted && !outside ? `<div class="meta">The loop uses roads to get here; check access before riding the trail itself.</div>` : ""}
    </div>`;
    trailPopup = new maplibregl.Popup({ closeButton: true, maxWidth: "270px" }).setLngLat(lngLat).setHTML(html).addTo(map);
    // on phones the bottom sheet can hide the card's button and a screen edge can clip it
    fitPopup(trailPopup);
    trailPopup.on("close", () => { if (map.getLayer("browse-selected")) map.setFilter("browse-selected", ["==", ["get", "id"], ""]); });
    const btn = trailPopup.getElement().querySelector("button.plan-loop");
    if (btn && !outside) btn.addEventListener("click", () => {
      closeTrailPopup();
      const at = lngLat.wrap();  // a tap on a world copy east of 180 would send lon > 180
      planLoopThrough(at.lat, at.lng, p.name);
    });
  }

  // feed a tapped trail point into the loop generator as a must-visit point
  async function planLoopThrough(lat, lon, name, minMi, note) {
    setMustVisit({ lat, lon, name });
    showTab("loops");
    // showTab scrolls the sheet to the top (the sliders); bring the "Through: <trail>" chip
    // and, once found, the candidates into view instead
    const toChip = () => $("content").scrollTo({ top: Math.max(0, $("must-visit").offsetTop - $("content").offsetTop - 8) });
    toChip();
    const h = state.config.home;
    const d = milesBetween(h.lat, h.lon, lat, lon);
    // a loop through a point d miles away is at least ~2.8 d on real roads (2 d straight-line
    // out and back, times the ~1.3 road detour, plus the turn at the far end)
    const need = Math.min(30, Math.max(Math.ceil(d * 2.8), minMi || 0));
    const slider = $("distance");
    const msgs = note ? [note] : [];
    if (parseFloat(slider.value) < need) {
      slider.value = need;
      slider.dispatchEvent(new Event("input"));
      msgs.unshift(`Distance raised to ${need} mi to reach ${name}`);
    }
    if (msgs.length) toast(msgs.join(" · "), 3500);
    await generateLoops();
    if (state.tab === "loops") toChip();
  }

  let mustVisitMarker = null;
  function setMustVisit(mv) {
    state.mustVisit = mv;
    if (mustVisitMarker) { mustVisitMarker.remove(); mustVisitMarker = null; }
    if (mv) {
      const el = document.createElement("div");
      el.className = "must-marker";
      el.title = "Loops go through here: " + mv.name;
      mustVisitMarker = new maplibregl.Marker({ element: el }).setLngLat([mv.lon, mv.lat]).addTo(map);
    }
    $("must-visit").style.display = mv ? "flex" : "none";
    $("must-visit-label").textContent = mv ? `Through: ${mv.name}` : "";
  }

  // ---------- "Open this view in…" ----------
  function linkoutUrl(tpl) {
    const c = map.getCenter().wrap(), z = map.getZoom();
    // MapLibre zoom is in 512-px tiles; most other maps count 256-px tiles (one level more)
    const vals = { lat: c.lat.toFixed(5), lon: c.lng.toFixed(5), z: (z + 1).toFixed(1), zi: String(Math.round(z + 1)), zgl: z.toFixed(1) };
    return tpl.replace(/\{(lat|lon|zi|zgl|z)\}/g, (_, k) => vals[k]);
  }
  let linkoutReturn = null;
  function openLinkouts() {
    const c = map.getCenter().wrap();
    $("linkout-where").textContent = `Current view: ${c.lat.toFixed(4)}, ${c.lng.toFixed(4)} at zoom ${(map.getZoom() + 1).toFixed(1)}`;
    const list = $("linkout-list");
    list.innerHTML = "";
    if (!state.linkouts.length) list.innerHTML = '<p class="hint">No links configured (config/linkouts.yaml).</p>';
    state.linkouts.forEach((l) => {
      const url = safeUrl(linkoutUrl(l.url));
      if (!url) return;
      const a = document.createElement("a");
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.dataset.linkout = l.id;
      const positioned = /\{(lat|lon)\}/.test(l.url);
      a.innerHTML = `<span>${esc(l.label)}</span><small>${positioned ? (l.verified ? "this view ↗" : "this view (unverified) ↗") : "opens its own view ↗"}</small>`;
      list.appendChild(a);
    });
    linkoutReturn = document.activeElement;
    $("linkout-sheet").classList.add("on");
    $("linkout-x").focus();
  }
  function closeLinkouts() {
    if (!$("linkout-sheet").classList.contains("on")) return;
    $("linkout-sheet").classList.remove("on");
    if (linkoutReturn && linkoutReturn.focus) linkoutReturn.focus();
    linkoutReturn = null;
  }
  // a modal dialog: Escape closes it, Tab stays inside it
  document.addEventListener("keydown", (e) => {
    if (!$("linkout-sheet").classList.contains("on")) return;
    if (e.key === "Escape") { e.preventDefault(); closeLinkouts(); return; }
    if (e.key !== "Tab") return;
    const els = [...$("linkout-sheet").querySelectorAll("a[href], button")];
    if (!els.length) return;
    const first = els[0], last = els[els.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    else if (!els.includes(document.activeElement)) { e.preventDefault(); first.focus(); }
  });

  // ---------- personal route library ----------
  const KIND_TEXT = { own_ride: "ride I did", saved_route: "saved route", club_route: "club route" };

  function initLibrary() {
    $("import-file").addEventListener("change", (e) => { importFiles([...e.target.files]); e.target.value = ""; });
    $("import-url-go").addEventListener("click", importUrl);
    $("import-url").addEventListener("keydown", (e) => { if (e.key === "Enter") importUrl(); });
    // desktop: drop files anywhere on the page (the Library tab opens to show progress)
    let depth = 0;
    const hasFiles = (e) => e.dataTransfer && [...(e.dataTransfer.types || [])].includes("Files");
    window.addEventListener("dragenter", (e) => { if (!hasFiles(e)) return; depth++; document.body.classList.add("dragging"); });
    window.addEventListener("dragleave", () => { depth = Math.max(0, depth - 1); if (!depth) document.body.classList.remove("dragging"); });
    window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
    window.addEventListener("drop", (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      depth = 0;
      document.body.classList.remove("dragging");
      showTab("library");
      importFiles([...e.dataTransfer.files]);
    });
    loadLibrary();
  }

  let libraryLoaded = false;
  async function loadLibrary() {
    try { state.library = await (await api("/library")).json(); } catch (e) { return; }
    // the import form starts open only while the library is empty; returning riders see
    // their routes first (the form is one tap away, drag-and-drop works anywhere)
    if (!libraryLoaded) $("import-box").open = !state.library.entries.length;
    libraryLoaded = true;
    renderLibrary();
  }

  function renderLibrary() {
    const lib = state.library, box = $("lib-list");
    $("lib-count").textContent = lib.entries.length ? `(${lib.entries.length})` : "";
    box.innerHTML = lib.entries.length ? "" : '<p class="hint">Nothing imported yet.</p>';
    lib.entries.forEach((en) => {
      const div = document.createElement("div");
      div.className = "lib-item";
      div.dataset.id = en.id;
      const when = en.date ? esc(en.date) + " · " : "";
      div.innerHTML = `<div class="title"><span>${esc(en.name)}</span><span>${(en.length_m / 1609.344).toFixed(1)} mi</span></div>
        <div class="stats">${when}<span class="kind-badge ${esc(en.kind)}">${esc(KIND_TEXT[en.kind] || en.kind)}</span> · ${esc(en.source)}</div>
        <div class="popup-actions"><button data-a="explain">What to expect</button><button data-a="del" class="del" title="Delete from the library" aria-label="Delete">Delete</button></div>`;
      div.querySelector(".title").addEventListener("click", () => matchLibrary(en.id));
      div.querySelector('[data-a="explain"]').addEventListener("click", () => matchLibrary(en.id));
      div.querySelector('[data-a="del"]').addEventListener("click", () => deleteLibrary(en));
      box.appendChild(div);
    });
    $("bm-title").style.display = lib.bookmarks.length ? "block" : "none";
    $("bm-list").innerHTML = lib.bookmarks.map((b) => {
      const url = safeUrl(b.url);
      return `<div class="bm"><b>${esc(b.site)}</b> · ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(b.url)}</a>` : esc(b.url)} <button class="small" data-del="${esc(b.id)}">Remove</button></div>`;
    }).join("");
    $("bm-list").querySelectorAll("button[data-del]").forEach((btn) => btn.addEventListener("click", () => deleteLibrary({ id: btn.dataset.del, name: "this link" })));
  }

  function importStatus(msg) { $("import-status").textContent = msg; }

  async function importFiles(files) {
    if (!files.length) return;
    const kind = $("import-kind").value;
    const lines = [];
    busy(true, "Importing…");
    try {
      for (const f of files) {
        importStatus(`Importing ${f.name}…`);
        const q = new URLSearchParams({ filename: f.name });
        if (kind) q.set("kind", kind);
        try {
          const r = await fetch("/library/import?" + q, { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: f });
          const d = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(d.detail || r.statusText);
          lines.push(`${f.name}: ${d.summary}`);
        } catch (e) {
          // the server's message already names the file and says what to do
          lines.push(e.message.startsWith(f.name) ? e.message : `${f.name}: ${e.message}`);
        }
      }
    } finally { busy(false); }
    importStatus(lines.join("\n"));
    state.imports += 1;
    await refreshAfterLibraryChange();
    // fold the form away so the list (with the new entry) is in view on a phone
    if (state.library.entries.length) $("import-box").open = false;
  }

  async function importUrl() {
    const url = $("import-url").value.trim();
    if (!url) return;
    busy(true, "Adding link…");
    try {
      const body = { url };
      if ($("import-kind").value) body.kind = $("import-kind").value;
      const d = await (await api("/library/import-url", body)).json();
      importStatus(d.message || d.status);
      $("import-url").value = "";
    } catch (e) { importStatus("Could not add the link: " + e.message); }
    finally { busy(false); }
    await refreshAfterLibraryChange();
  }

  async function deleteLibrary(en) {
    if (!window.confirm(`Delete ${en.name} from your library?`)) return;
    try {
      const r = await fetch("/library/" + encodeURIComponent(en.id), { method: "DELETE" });
      if (!r.ok) throw new Error(r.statusText);
      if (state.selected && state.selected.library_id === en.id) showRoute(null);
    } catch (e) { toast("Could not delete: " + e.message); }
    await refreshAfterLibraryChange();
  }

  // the Trails tab shows library tracks too: refresh its counts and the lines in view
  async function refreshAfterLibraryChange() {
    await loadLibrary();
    try {
      state.browse.sources = await (await api("/browse/sources")).json();
      renderBrowseChips();
      renderBrowseStatus();
      loadBrowse();
    } catch (e) { /* browse is optional */ }
  }

  async function matchLibrary(id) {
    busy(true, "Matching your route to the map…");
    try {
      const r = await (await api(`/library/${encodeURIComponent(id)}/match`, { prefs: currentPrefs() })).json();
      showRoute(r, { fit: true });
      showTab("route");
      if (r.match && r.match.gaps && r.match.gaps.length) toast("Part of this track is off the mapped roads; see What to expect.", 4000);
    } catch (e) { toast("Could not match this route: " + e.message, 5000); }
    finally { busy(false); }
  }

  // expose for the Playwright script / debugging
  window.quietloops = { state, map, generateLoops, selectCandidate, addVia, showTab, loadBrowse, showTrailCard, planLoopThrough, openLinkouts, closeLinkouts, linkoutUrl, viewBbox, fitPopup, showRoute, loadLibrary, matchLibrary, importFiles, highlightNote, selectOption, applyOption, backToOriginal, setCarfree };
})();
