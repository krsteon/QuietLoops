"""Node elevation from USGS 3DEP 1/3 arc-second tiles (cached), with Valhalla fallback."""

from __future__ import annotations

import logging
import math
from pathlib import Path

import numpy as np

from .config import Settings

log = logging.getLogger(__name__)


def tiles_for_bbox(minx: float, miny: float, maxx: float, maxy: float) -> list[str]:
    """1x1 degree 3DEP tile names covering a WGS84 bbox, e.g. ['n41w075', 'n42w075'].

    A tile named nYYwXXX covers latitude [YY-1, YY] and longitude [-XXX, -XXX+1].
    """
    names = []
    for lat_top in range(math.floor(miny) + 1, math.ceil(maxy) + 1):
        for lon_left in range(math.floor(minx), math.ceil(maxx)):
            ns = "n" if lat_top >= 0 else "s"
            ew = "w" if lon_left < 0 else "e"
            names.append(f"{ns}{abs(lat_top):02d}{ew}{abs(lon_left):03d}")
    return sorted(set(names))


def tile_path(settings: Settings, tile: str) -> Path:
    return settings.raw_dir / f"USGS_13_{tile}.tif"


def ensure_tile(settings: Settings, tile: str) -> Path:
    """Download the tile if not cached. Never re-downloads an existing file."""
    import httpx

    path = tile_path(settings, tile)
    if path.exists():
        return path
    url = settings.tile_url.format(tile=tile)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tif.part")
    log.info("downloading %s", url)
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
    tmp.rename(path)
    return path


class ElevationSampler:
    """Reads the bbox window of each tile into memory once, then samples by lon/lat."""

    def __init__(self, settings: Settings, bbox: tuple[float, float, float, float]):
        self.settings = settings
        self.bbox = bbox
        self.windows: list[tuple[np.ndarray, object, float]] = []
        self._load()

    def _load(self) -> None:
        import rasterio
        from rasterio.windows import from_bounds

        minx, miny, maxx, maxy = self.bbox
        pad = 0.01
        for tile in tiles_for_bbox(*self.bbox):
            path = ensure_tile(self.settings, tile)
            with rasterio.open(path) as ds:
                b = ds.bounds
                wminx, wminy = max(minx - pad, b.left), max(miny - pad, b.bottom)
                wmaxx, wmaxy = min(maxx + pad, b.right), min(maxy + pad, b.top)
                if wminx >= wmaxx or wminy >= wmaxy:
                    continue
                win = from_bounds(wminx, wminy, wmaxx, wmaxy, ds.transform)
                win = win.round_offsets().round_lengths()
                arr = ds.read(1, window=win).astype(np.float32)
                transform = ds.window_transform(win)
                nodata = ds.nodata if ds.nodata is not None else -999999.0
                self.windows.append((arr, transform, float(nodata)))
        if not self.windows:
            raise RuntimeError("no elevation tiles cover the bbox")

    def sample(self, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
        """Nearest-cell sampling (cells are ~10 m; fine for cycling grades)."""
        lons = np.asarray(lons, dtype=np.float64)
        lats = np.asarray(lats, dtype=np.float64)
        out = np.full(lons.shape, np.nan, dtype=np.float32)
        for arr, transform, nodata in self.windows:
            inv = ~transform
            cols, rows = inv * (lons, lats)
            cols = np.floor(cols).astype(np.int64)
            rows = np.floor(rows).astype(np.int64)
            ok = (rows >= 0) & (rows < arr.shape[0]) & (cols >= 0) & (cols < arr.shape[1])
            ok &= np.isnan(out)
            vals = arr[rows[ok], cols[ok]]
            vals = np.where(np.isclose(vals, nodata), np.nan, vals)
            out[ok] = vals
        return out


def sample_valhalla(settings: Settings, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
    """Fallback: public Valhalla height endpoint, batched (keyless)."""
    import httpx

    out = np.full(len(lons), np.nan, dtype=np.float32)
    batch = 500
    with httpx.Client(timeout=60) as client:
        for i in range(0, len(lons), batch):
            pts = [
                {"lat": float(a), "lon": float(o)}
                for a, o in zip(lats[i : i + batch], lons[i : i + batch], strict=True)
            ]
            r = client.post(settings.valhalla_url, json={"shape": pts})
            r.raise_for_status()
            heights = r.json().get("height", [])
            out[i : i + len(heights)] = [h if h is not None else np.nan for h in heights]
    return out


def fill_nan(e: np.ndarray) -> np.ndarray:
    e = np.asarray(e, dtype=np.float64)
    if not np.isnan(e).any():
        return e
    good = ~np.isnan(e)
    if not good.any():
        return np.zeros_like(e)
    idx = np.arange(len(e))
    return np.interp(idx, idx[good], e[good])


def gain_and_grades(dists_m: np.ndarray, elevs: np.ndarray) -> tuple[float, float, float]:
    """Along a polyline: (gain forward, gain reverse, max |grade| over sub-segments >= 40 m)."""
    e = fill_nan(np.asarray(elevs, dtype=np.float64))
    d = np.asarray(dists_m, dtype=np.float64)
    if len(e) < 2:
        return 0.0, 0.0, 0.0
    de = np.diff(e)
    gain_fwd = float(de[de > 0].sum())
    gain_rev = float(-de[de < 0].sum())
    seg = np.diff(d)
    with np.errstate(divide="ignore", invalid="ignore"):
        grades = np.where(seg >= 40, np.abs(de) / np.maximum(seg, 1e-9), 0.0)
    max_grade = float(grades.max()) if len(grades) else 0.0
    return gain_fwd, gain_rev, min(max_grade, 0.25)
