"""Playwright capture: start the server, load the UI at phone and desktop sizes,
generate a 10-mile loop, select the first candidate, exercise manual via-points,
browse the trails & routes layer (tap a trail, plan a loop through it, open the
"Open this view in..." sheet), import a GPX of the first loop through the Library tab, match
it and show its "What to expect" notes, show the car-free options of a manual route (lettered
markers, dashed preview), apply one and go back, generate 15-mile loops with "Seek out", use
the 10-mile "nearest car-free path" hint to plan a loop that rides it, and save screenshots to
docs/screenshots/.

The server's route library is an empty temporary folder (QUIETLOOPS_LIBRARY_DIR), so the
committed screenshots never show the rider's own rides and the run never writes into
data/library; each screen size imports the GPX fresh and deletes it again.

Run with `make screenshot` (needs `python -m playwright install chromium` once).
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "screenshots"
SIZES = {"phone": (390, 844), "desktop": (1280, 800)}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(port: int, library_dir: Path) -> subprocess.Popen:
    env = {**os.environ, "QUIETLOOPS_ROOT": str(ROOT), "QUIETLOOPS_LIBRARY_DIR": str(library_dir)}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "quietloops.cli",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            if httpx.get(base + "/api/config", timeout=5).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        if proc.poll() is not None:
            raise RuntimeError("server exited early")
        time.sleep(1)
    proc.kill()
    raise RuntimeError("server did not come up")


def wait_map(page: Page) -> None:
    page.wait_for_function("window.quietloops && window.quietloops.map.loaded()", timeout=60_000)
    page.wait_for_function(
        "window.quietloops.map.getSource('stress')"
        " && window.quietloops.map.isSourceLoaded('stress')",
        timeout=120_000,
    )
    page.wait_for_timeout(1500)  # let raster tiles settle


def capture(page: Page, name: str, label: str) -> None:
    path = OUT / f"{name}-{label}.png"
    page.screenshot(path=str(path), full_page=False)
    print("saved", path.relative_to(ROOT))


def run_size(browser, base: str, label: str, size: tuple[int, int]) -> None:
    ctx = browser.new_context(
        viewport={"width": size[0], "height": size[1]},
        device_scale_factor=2,
        is_mobile=label == "phone",
        has_touch=label == "phone",
    )
    page = ctx.new_page()
    home = httpx.get(base + "/api/config", timeout=5).json()["home"]
    page.goto(base + "/", wait_until="load")
    wait_map(page)
    capture(page, "01-stress-map", label)

    # loops: set 10 miles, generate, select first candidate
    page.evaluate(
        "document.getElementById('distance').value = 10;"
        "document.getElementById('distance').dispatchEvent(new Event('input'))"
    )
    page.click("#generate")
    page.wait_for_selector(".cand", timeout=120_000)
    page.wait_for_function(
        "document.getElementById('busy').style.display === 'none'", timeout=120_000
    )
    page.click(".cand >> nth=0")
    page.wait_for_timeout(1200)
    capture(page, "02-loop-candidates", label)
    page.click("#tab-route")
    page.wait_for_selector("#route-card", state="visible")
    # hover the elevation profile so the readout + marker show
    box = page.locator("#profile").bounding_box()
    if box:
        page.mouse.move(box["x"] + box["width"] * 0.4, box["y"] + box["height"] / 2)
    page.wait_for_timeout(600)
    capture(page, "03-route-card", label)

    # manual mode: click the map twice -> via-points -> route updates
    page.click("#tab-manual")
    page.wait_for_timeout(300)
    page.evaluate(
        "window.quietloops.state.vias.forEach(v => v.marker.remove());"
        "window.quietloops.state.vias = []"
    )
    # drop the loop candidate selected above so the "route updates" check below is real
    # (showRoute is not exported on window.quietloops, so clear state + source directly)
    page.evaluate(
        "window.quietloops.state.selected = null;"
        "window.quietloops.map.getSource('route')"
        ".setData({type: 'FeatureCollection', features: []})"
    )
    page.evaluate(
        "([lon, lat]) => window.quietloops.map.jumpTo({center: [lon, lat], zoom: 13})",
        [home["lon"], home["lat"]],
    )
    page.wait_for_timeout(800)
    mapbox = page.locator("#map").bounding_box()
    w, h = mapbox["width"], mapbox["height"]
    # points to the north-east and north-west of home, inside the visible map area
    clicks = [(0.62, 0.30), (0.40, 0.25)] if label == "desktop" else [(0.65, 0.25), (0.35, 0.20)]
    for fx, fy in clicks:
        page.mouse.click(mapbox["x"] + w * fx, mapbox["y"] + h * fy)
        page.wait_for_timeout(600)
        # a click that lands on a road opens the road popup; take its "via-point" action
        add_via = page.locator(".maplibregl-popup button.add-via")
        if add_via.count():
            add_via.first.click()
        page.wait_for_timeout(1500)
    page.wait_for_function("window.quietloops.state.vias.length >= 2", timeout=10_000)
    # the manual route must be a fresh /route result through every via (home + vias + home,
    # since "Return home" is on by default), not the loop candidate selected earlier
    page.wait_for_function(
        "(() => { const s = window.quietloops.state;"
        " return !!s.selected && typeof s.selected.name === 'string'"
        " && s.selected.name.startsWith('Manual route')"
        " && Array.isArray(s.selected.snapped)"
        " && s.selected.snapped.length === s.vias.length + 2; })()",
        timeout=60_000,
    )
    page.wait_for_timeout(800)
    capture(page, "04-manual-vias", label)
    n_vias = page.evaluate("window.quietloops.state.vias.length")
    name = page.evaluate("window.quietloops.state.selected.name")
    n_snapped = page.evaluate("window.quietloops.state.selected.snapped.length")
    dist = page.evaluate("window.quietloops.state.selected.distance_mi")
    print(
        f"{label}: manual mode has {n_vias} via-points, selected {name!r}"
        f" through {n_snapped} snapped points, route {dist} mi"
    )
    gpx = page.evaluate(
        "async () => { const c = window.quietloops.state.candidates[0];"
        " const r = await fetch('/gpx', {method: 'POST', headers: {'Content-Type':"
        " 'application/json'}, body: JSON.stringify({route: c, name: c.name})});"
        " return {name: c.name, text: await r.text()}; }"
    )
    run_browse(page, label)
    run_library(page, label, gpx)
    run_carfree(page, label, home)
    run_hint(page, label)
    ctx.close()


# Tourne County Park: dense, bike-legal (mountain bike) county trails ~6.5 mi from home,
# centred a little south so the park sits above the phone's bottom sheet
TRAILS_VIEW = {"center": [-74.440, 40.902], "zoom": 14.0}

# a trail vertex that is on screen and not under the bottom sheet / side panel, as canvas px
FIND_TRAIL_JS = """(layers) => {
  const m = window.quietloops.map, c = m.getCanvas(), r = c.getBoundingClientRect();
  const W = c.clientWidth, H = c.clientHeight;
  const panel = document.getElementById('panel').getBoundingClientRect();
  const maxY = (window.innerWidth >= 900 ? H : Math.min(H, panel.top - r.top)) - 40;
  const feats = m.queryRenderedFeatures([[40, 90], [W - 60, maxY]], {layers});
  for (const f of feats) {
    const g = f.geometry;
    const lines = g.type === 'MultiLineString' ? g.coordinates : [g.coordinates];
    for (const line of lines) {
      const mid = line[Math.floor(line.length / 2)];
      const p = m.project(mid);
      if (p.x > 40 && p.x < W - 60 && p.y > 90 && p.y < maxY)
        return {x: r.left + p.x, y: r.top + p.y, name: f.properties.name, n: feats.length};
    }
  }
  return null;
}"""


def run_browse(page: Page, label: str) -> None:
    page.evaluate(
        "window.quietloops.state.vias.forEach(v => v.marker.remove());"
        "window.quietloops.state.vias = []"
    )
    page.click("#tab-trails")
    page.wait_for_timeout(300)
    if not page.evaluate("window.quietloops.state.browse.on"):
        page.click("#browse-toggle")
    loads = page.evaluate("window.quietloops.state.browse.loads")
    page.evaluate("(v) => window.quietloops.map.jumpTo(v)", TRAILS_VIEW)
    page.wait_for_function(
        f"window.quietloops.state.browse.loads > {loads}"
        " && window.quietloops.state.browse.shown > 0",
        timeout=30_000,
    )
    page.wait_for_timeout(1500)  # tiles + line rendering
    rendered = page.evaluate(
        "window.quietloops.map.queryRenderedFeatures({layers: "
        "['browse-yes', 'browse-unverified', 'browse-no', 'browse-restricted']}).length"
    )
    shown = page.evaluate("window.quietloops.state.browse.shown")
    assert rendered > 0, "browse layer rendered no trail features"
    print(f"{label}: browse layer drew {shown} features, {rendered} rendered in view")
    capture(page, "05-trails-browse", label)

    # tap a bike-legal trail -> card -> "Plan a loop through here"
    hit = page.evaluate(FIND_TRAIL_JS, ["browse-yes"])
    assert hit, "no bike-legal trail on screen to tap"
    page.mouse.click(hit["x"], hit["y"])
    page.wait_for_selector(".trail-card", timeout=10_000)
    page.wait_for_timeout(700)  # fitPopup pans the card into view (250 ms)
    capture(page, "06-trail-card", label)
    # the whole card is inside the map: not clipped by a screen edge or under the sheet
    fit = page.evaluate(
        "(() => { const r = document.querySelector('.maplibregl-popup-content')"
        ".getBoundingClientRect(), m = document.getElementById('map').getBoundingClientRect(),"
        " p = document.getElementById('panel').getBoundingClientRect();"
        " const bottom = window.innerWidth < 900 ? Math.min(m.bottom, p.top) : m.bottom;"
        " return {ok: r.left >= m.left && r.right <= m.right && r.top >= m.top"
        " && r.bottom <= bottom + 1, r: [r.left, r.top, r.right, r.bottom]}; })()"
    )
    assert fit["ok"], f"trail card clipped: {fit}"
    # the card's own close (x) is not hidden under a map button (zoom / locate / open-in)
    close_hit = page.evaluate(
        "(() => { const b = document.querySelector('.maplibregl-popup-close-button');"
        " const r = b.getBoundingClientRect();"
        " const e = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);"
        " return {ok: !!e && (e === b || b.contains(e)), r: [r.left, r.top, r.right, r.bottom],"
        " hit: e && (e.className || e.tagName)}; })()"
    )
    assert close_hit["ok"], f"the trail card's close button is covered: {close_hit}"
    # the map legend (with its "trails" key) stays clear of the top-right map buttons
    legend = page.evaluate(
        "(() => { const l = document.getElementById('legend').getBoundingClientRect();"
        " const b = document.querySelector('.maplibregl-ctrl-top-right').getBoundingClientRect();"
        " return {ok: l.right <= b.left || l.bottom <= b.top || l.top >= b.bottom,"
        " l: [l.left, l.top, l.right, l.bottom], b: [b.left, b.top, b.right, b.bottom]}; })()"
    )
    assert legend["ok"], f"the legend runs under the map buttons: {legend}"
    card = page.inner_text(".trail-card")
    print(f"{label}: tapped trail {hit['name']!r}; card: {card.splitlines()[0]!r}")
    page.click(".trail-card button.plan-loop")
    page.wait_for_function("window.quietloops.state.mustVisit !== null", timeout=5_000)
    page.wait_for_function(
        "document.getElementById('busy').style.display === 'none'"
        " && document.querySelectorAll('.cand').length > 0",
        timeout=180_000,
    )
    page.wait_for_timeout(1200)
    capture(page, "07-loop-through-trail", label)
    # the sheet shows the "Through: <trail>" chip and the candidates, not the sliders
    chip = page.evaluate(
        "(() => { const c = document.getElementById('content').getBoundingClientRect(),"
        " r = document.getElementById('must-visit').getBoundingClientRect(),"
        " k = document.querySelector('.cand').getBoundingClientRect();"
        " return r.top >= c.top - 1 && r.bottom <= c.bottom && k.top < c.bottom; })()"
    )
    assert chip, "the must-visit chip / candidates are not in view after planning"
    # trails are drawn in the Trails tab only (by default), and the legend says so
    hidden = page.evaluate(
        "window.quietloops.map.getLayoutProperty('browse-yes', 'visibility') === 'none'"
        " && document.getElementById('legend-trails').style.display === 'none'"
    )
    assert hidden, "trail lines still drawn over the Loops tab"
    n = page.evaluate("document.querySelectorAll('.cand').length")
    first = page.evaluate("window.quietloops.state.candidates[0].distance_mi")
    print(f"{label}: {n} loop candidates through the trail point, first {first} mi")

    # "Open this view in..." sheet from the map button
    page.click(".linkout-btn")
    page.wait_for_selector("#linkout-sheet.on", timeout=5_000)
    page.wait_for_timeout(300)
    capture(page, "08-open-this-view-in", label)
    links = page.eval_on_selector_all("#linkout-list a", "els => els.map(a => a.href)")
    assert links and all(u.startswith("https://") for u in links), links
    assert not any("{" in u for u in links), links  # every placeholder filled
    print(f"{label}: open-this-view-in lists {len(links)} links")
    # the close controls are inside the visible card, and Escape closes the dialog
    seen = page.evaluate(
        "(() => { const c = document.querySelector('#linkout-sheet .card').getBoundingClientRect();"
        " return ['linkout-x', 'linkout-close'].every(id => { const r ="
        " document.getElementById(id).getBoundingClientRect();"
        " return r.top >= c.top && r.bottom <= c.bottom && r.bottom <= window.innerHeight; }); })()"
    )
    assert seen, "the dialog's close buttons are outside the visible card"
    page.keyboard.press("Escape")
    page.wait_for_selector("#linkout-sheet.on", state="detached", timeout=2_000)
    # a world copy east of the antimeridian still asks /browse for a valid box
    bb = page.evaluate(
        "(() => { const m = window.quietloops.map, c = m.getCenter(), z = m.getZoom();"
        " m.jumpTo({center: [c.lng + 360, c.lat]}); const b = window.quietloops.viewBbox();"
        " m.jumpTo({center: [c.lng, c.lat], zoom: z}); return b; })()"
    )
    assert -180 <= bb[0] < bb[2] <= 180, bb
    # a low-zoom view (on a world copy) that crosses the antimeridian asks for every longitude
    world = page.evaluate(
        "(() => { const m = window.quietloops.map, c = m.getCenter(), z = m.getZoom();"
        " m.jumpTo({center: [0, 20], zoom: 2}); const w = m.getBounds().getEast()"
        " - m.getBounds().getWest();"
        " m.jumpTo({center: [720 + 180 - w / 4, 20], zoom: 2});"
        " const b = window.quietloops.viewBbox();"
        " m.jumpTo({center: [c.lng, c.lat], zoom: z}); return b; })()"
    )
    assert world[0] == -180 and world[2] == 180, world
    # attribution: full line on desktop; on a phone above the bottom sheet
    att = page.evaluate(
        "(() => { const a = document.querySelector('.maplibregl-ctrl-attrib');"
        " const r = a.getBoundingClientRect(), p = document.getElementById('panel')"
        ".getBoundingClientRect(); return {compact: a.classList.contains('maplibregl-compact'),"
        " text: a.innerText, above: window.innerWidth >= 900 || r.bottom <= p.top + 1}; })()"
    )
    assert att["above"] and (label == "phone" or not att["compact"]), att
    assert "OpenStreetMap" in att["text"] or att["compact"], att
    # a transparent overlay draws under the tapped-trail highlight (on, check order, off)
    page.click("#tab-trails")
    chip = page.locator('#overlay-chips [data-overlay="waymarked_cycling"]')
    if chip.count():
        chip.click()
        order = page.evaluate(
            "(() => { const ids = window.quietloops.map.getStyle().layers.map(l => l.id);"
            " return [ids.indexOf('ov-waymarked_cycling-layer'),"
            " ids.indexOf('browse-selected')]; })()"
        )
        chip.click()
        assert 0 <= order[0] < order[1], order


def run_library(page: Page, label: str, gpx: dict) -> None:
    """Import a GPX of a generated loop through the file picker, match it, explain it."""
    page.click("#tab-library")
    page.wait_for_timeout(300)
    imports = page.evaluate("window.quietloops.state.imports")
    page.set_input_files(
        "#import-file",
        files=[
            {
                "name": gpx["name"] + ".gpx",
                "mimeType": "application/gpx+xml",
                "buffer": gpx["text"].encode("utf-8"),
            }
        ],
    )
    page.wait_for_function(f"window.quietloops.state.imports > {imports}", timeout=60_000)
    page.wait_for_function(
        "(n) => window.quietloops.state.library.entries.some(e => e.name === n)",
        arg=gpx["name"],
        timeout=10_000,
    )
    status = page.inner_text("#import-status")
    print(f"{label}: import -> {status!r}")
    # a real import, not "imported 0, duplicates 1" (the library starts empty)
    assert gpx["name"] in status and re.search(r"imported [1-9]", status), status
    # the imported track is drawn by the browse layer ("My library") when its area is in view
    page.evaluate(
        "(n) => { const q = window.quietloops, e = q.state.library.entries.find(x => x.name === n);"
        " q.showRoute(null); q.map.fitBounds([[e.bbox[0], e.bbox[1]], [e.bbox[2], e.bbox[3]]],"
        " {padding: window.innerWidth >= 900 ? 60 : {top: 70, bottom: window.innerHeight * 0.5,"
        " left: 30, right: 30}, duration: 0}); }",
        gpx["name"],
    )
    page.wait_for_timeout(2500)  # moveend -> /browse -> render
    drawn = page.evaluate(
        "window.quietloops.map.queryRenderedFeatures({layers: ['browse-library']}).length"
    )
    assert drawn > 0, "the imported track is not drawn on the map"
    print(f"{label}: library layer renders {drawn} imported-track features")
    page.locator("#import-status").scroll_into_view_if_needed()
    page.wait_for_timeout(400)
    capture(page, "09-library-import", label)

    eid = page.evaluate(
        "(n) => window.quietloops.state.library.entries.find(e => e.name === n).id", gpx["name"]
    )
    page.click(f'.lib-item[data-id="{eid}"] button[data-a="explain"]')
    page.wait_for_function(
        f"(window.quietloops.state.selected || {{}}).library_id === '{eid}'"
        " && document.getElementById('busy').style.display === 'none'",
        timeout=60_000,
    )
    sel = page.evaluate(
        "(() => { const s = window.quietloops.state.selected;"
        " return {q: s.match.quality, mi: s.distance_mi, sum: s.explain.summary,"
        " notes: s.explain.notes.map(n => n.text)}; })()"
    )
    assert sel["q"] > 0.95, sel
    assert page.locator("#r-expect").is_visible()
    print(f"{label}: matched {sel['mi']} mi, quality {sel['q']}; {sel['sum']}")
    for n in sel["notes"]:
        print(f"{label}:   {n}")
    # tap the first note: the stretch lights up on the map
    if sel["notes"]:
        page.click("#r-expect-list li >> nth=0")
        page.wait_for_timeout(1200)
        hl = page.evaluate("window.quietloops.map.querySourceFeatures('route-hl').length")
        assert hl > 0, "tapping a note did not highlight anything"
    page.locator("#r-expect").scroll_into_view_if_needed()
    page.wait_for_timeout(500)
    capture(page, "10-what-to-expect", label)
    # the next screen size imports the same GPX again: remove it so that is a fresh import
    gone = page.evaluate(
        f"async () => (await fetch('/library/{eid}', {{method: 'DELETE'}})).status"
    )
    assert gone == 200, gone


# the manual route of the real-graph acceptance test: home -> two points in the Pompton Valley
# Rail Trail pocket -> home
CARFREE_VIAS = [(40.965, -74.30), (40.975, -74.28)]


def run_carfree(page: Page, label: str, home: dict) -> None:
    """Car-free options on a manual route, apply one (desktop), Seek out loops (desktop)."""
    page.click("#tab-manual")
    page.wait_for_timeout(300)
    page.evaluate(
        "window.quietloops.state.vias.forEach(v => v.marker.remove());"
        "window.quietloops.state.vias = []; window.quietloops.showRoute(null)"
    )
    for lat, lon in CARFREE_VIAS:
        page.evaluate("([lat, lon]) => window.quietloops.addVia(lat, lon)", [lat, lon])
    page.wait_for_function(
        "(() => { const s = window.quietloops.state.selected;"
        " return !!s && Array.isArray(s.snapped) && s.snapped.length === 4"
        " && !!s.trail_options; })()",
        timeout=60_000,
    )
    page.wait_for_function("document.getElementById('busy').style.display === 'none'")
    opts = page.evaluate("window.quietloops.state.selected.trail_options.options")
    assert len(opts) >= 1, "the manual route has no car-free options"
    page.click("#tab-route")
    page.wait_for_selector("#r-cf .cf-opt", timeout=10_000)
    page.evaluate("(id) => window.quietloops.selectOption(id, false)", opts[0]["id"])
    page.wait_for_timeout(1500)  # fit + tiles
    markers = page.evaluate(
        "window.quietloops.map.queryRenderedFeatures({layers: ['carfree-options-circle']}).length"
    )
    preview = page.evaluate("window.quietloops.map.querySourceFeatures('carfree-preview').length")
    assert markers >= 1 and preview >= 1, (markers, preview)
    # every option marker on screen can be tapped: not under a map control (zoom / locate)
    covered = page.evaluate(MARKER_COVER_JS)
    assert not covered, f"option markers under a map control: {covered}"
    # phones: the marker sits above the bottom sheet, where it can be tapped
    if label == "phone":
        above = page.evaluate(
            "(() => { const m = window.quietloops.map, f = m.queryRenderedFeatures("
            "{layers: ['carfree-options-circle']}); const sheet = document.getElementById('panel')"
            ".getBoundingClientRect().top; return f.some(x => m.project(x.geometry.coordinates).y"
            " + m.getCanvas().getBoundingClientRect().top < sheet - 14); })()"
        )
        assert above, "no car-free marker above the bottom sheet"
    print(f"{label}: car-free options: " + " | ".join(o["text"] for o in opts))
    capture(page, "10-carfree-option", label)
    if label != "desktop":
        return
    before = page.evaluate("window.quietloops.state.selected.distance_mi")
    page.click(f'#r-cf button[data-use="{opts[0]["id"]}"]')
    page.wait_for_function(
        "!!window.quietloops.state.originalRoute"
        " && document.getElementById('busy').style.display === 'none'",
        timeout=30_000,
    )
    page.wait_for_timeout(1200)
    after = page.evaluate("window.quietloops.state.selected.distance_mi")
    assert after != before, (before, after)
    assert page.locator("#cf-back").is_visible(), "no Back to original button"
    name = page.evaluate("window.quietloops.state.selected.name")
    print(f"{label}: applied {name!r}: {before} -> {after} mi")
    capture(page, "11-carfree-applied", label)
    page.click("#cf-back")
    page.wait_for_timeout(500)
    back = page.evaluate("window.quietloops.state.selected.distance_mi")
    assert back == before, (before, back)
    assert not page.locator("#cf-back").is_visible()

    # loops: 15 miles, Seek out
    page.evaluate(
        "window.quietloops.state.vias.forEach(v => v.marker.remove());"
        "window.quietloops.state.vias = []"
    )
    page.click("#tab-loops")
    # the "Plan a loop through here" point from the trails step would steer these loops
    if page.locator("#must-visit-clear").is_visible():
        page.click("#must-visit-clear")
    page.click('#carfree button[data-v="1"]')
    page.evaluate(
        "document.getElementById('distance').value = 15;"
        "document.getElementById('distance').dispatchEvent(new Event('input'))"
    )
    page.click("#generate")
    page.wait_for_function(
        "document.getElementById('busy').style.display === 'none'"
        " && document.querySelectorAll('.cand').length > 0",
        timeout=120_000,
    )
    chips = page.eval_on_selector_all(".cand .cf-chip", "els => els.map(e => e.textContent)")
    assert any("mi car-free" in c for c in chips), chips
    i = page.evaluate("window.quietloops.state.candidates.findIndex(c => c.carfree_miles >= 0.1)")
    page.click(f".cand >> nth={i}")
    page.wait_for_timeout(1200)
    page.locator(f".cand >> nth={i}").scroll_into_view_if_needed()
    print(f"{label}: Seek out 15 mi chips: {chips}")
    capture(page, "12-carfree-seek", label)
    # leave the remembered preference at the default for the next run
    page.click('#carfree button[data-v="0.5"]')


# the option markers whose centre is covered by a map control button (should be none)
MARKER_COVER_JS = """(() => {
  const m = window.quietloops.map, r = m.getCanvas().getBoundingClientRect();
  return m.queryRenderedFeatures({layers: ['carfree-options-circle']}).filter((f) => {
    const p = m.project(f.geometry.coordinates);
    const x = p.x + r.left, y = p.y + r.top;
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return false;
    const el = document.elementFromPoint(x, y);
    return !!(el && el.closest('.maplibregl-ctrl'));
  }).map((f) => f.properties.n);
})()"""


def run_hint(page: Page, label: str) -> None:
    """10-mile Prefer loops: no car-free path fits, so the hint (above the candidates) names
    the nearest one; "Plan a loop that rides it" must give a loop that rides it."""
    page.click("#tab-loops")
    if page.locator("#must-visit-clear").is_visible():
        page.click("#must-visit-clear")
    page.click('#carfree button[data-v="0.5"]')
    page.evaluate(
        "document.getElementById('distance').value = 10;"
        "document.getElementById('distance').dispatchEvent(new Event('input'))"
    )
    page.click("#generate")
    page.wait_for_function(
        "document.getElementById('busy').style.display === 'none'"
        " && document.querySelectorAll('.cand').length > 0",
        timeout=120_000,
    )
    if not page.locator("#carfree-hint").is_visible():
        print(f"{label}: 10-mile loops ride a car-free path; no hint to check")
        return
    text = page.locator("#carfree-hint-text").text_content()
    above = page.evaluate(
        "document.getElementById('carfree-hint').getBoundingClientRect().top"
        " < document.querySelector('.cand').getBoundingClientRect().top"
    )
    assert above, "the car-free hint is below the candidates"
    page.click("#carfree-hint-plan")
    page.wait_for_timeout(500)
    page.wait_for_function(
        "document.getElementById('busy').style.display === 'none'"
        " && document.querySelectorAll('.cand').length > 0",
        timeout=120_000,
    )
    page.wait_for_timeout(1200)
    cands = page.evaluate(
        "window.quietloops.state.candidates.map(c => [c.name, c.distance_mi, c.carfree_miles])"
    )
    assert cands[0][2] >= 0.1, f"the hint's loop does not ride the path: {cands}"
    print(f"{label}: hint {text!r} -> {cands[:3]}")
    capture(page, "13-carfree-hint-plan", label)
    if page.locator("#must-visit-clear").is_visible():
        page.click("#must-visit-clear")
    page.click('#carfree button[data-v="0.5"]')


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    port = free_port()
    library = tempfile.TemporaryDirectory(prefix="quietloops-shots-")
    proc = start_server(port, Path(library.name))
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for label, size in SIZES.items():
                run_size(browser, base, label, size)
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        library.cleanup()


if __name__ == "__main__":
    main()
