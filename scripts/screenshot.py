"""Playwright capture: start the server, load the UI at phone and desktop sizes,
generate a 10-mile loop, select the first candidate, exercise manual via-points,
and save screenshots to docs/screenshots/.

Run with `make screenshot` (needs `python -m playwright install chromium` once).
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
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


def start_server(port: int) -> subprocess.Popen:
    env = {**os.environ, "QUIETLOOPS_ROOT": str(ROOT)}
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
    ctx.close()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    port = free_port()
    proc = start_server(port)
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


if __name__ == "__main__":
    main()
