"""Settings, paths and unit helpers. Home/radius live only in config/settings.toml."""

from __future__ import annotations

import json
import math
import os
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

MILE_M = 1609.344


def project_root() -> Path:
    """Repo root: $QUIETLOOPS_ROOT or the directory holding config/settings.toml."""
    env = os.environ.get("QUIETLOOPS_ROOT")
    if env:
        return Path(env).resolve()
    here = Path(__file__).resolve()
    for parent in [here.parent, *here.parents]:
        if (parent / "config" / "settings.toml").exists():
            return parent
    return Path.cwd()


@dataclass(frozen=True)
class Settings:
    home_lat: float
    home_lon: float
    home_name: str
    radius_miles: float
    max_radius_miles: float
    layers_radius_miles: float
    pbf_url: str
    pbf_file: str
    raw_dir: Path
    derived_dir: Path
    library_subdir: str  # relative to root (so a Settings copy with another root moves it)
    elevation_source: str
    tile_url: str
    valhalla_url: str
    metric_epsg: int
    loops: dict
    root: Path
    timezone: str = "UTC"  # home's IANA zone: ride dates are shown as local dates

    @property
    def radius_m(self) -> float:
        return self.radius_miles * MILE_M

    @property
    def pbf_path(self) -> Path:
        return self.raw_dir / self.pbf_file

    @property
    def graph_path(self) -> Path:
        return self.derived_dir / "graph.pkl"

    @property
    def stress_geojson_path(self) -> Path:
        return self.derived_dir / "stress.geojson"

    @property
    def layers_geojson_path(self) -> Path:
        return self.derived_dir / "layers.geojson"

    @property
    def library_dir(self) -> Path:
        """Imported rides / routes (data/library, gitignored: personal ride history)."""
        return self.root / self.library_subdir

    @property
    def layers_raw_dir(self) -> Path:
        return self.raw_dir / "layers"

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def user_prefs_path(self) -> Path:
        return self.config_dir / "user_prefs.json"

    def bbox(self, radius_miles: float | None = None) -> tuple[float, float, float, float]:
        """(minx, miny, maxx, maxy) in WGS84 = home +- radius."""
        return bbox_around(self.home_lat, self.home_lon, radius_miles or self.radius_miles)


def bbox_around(lat: float, lon: float, radius_miles: float) -> tuple[float, float, float, float]:
    r_m = radius_miles * MILE_M
    dlat = r_m / 111_320.0
    dlon = r_m / (111_320.0 * math.cos(math.radians(lat)))
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)


@lru_cache(maxsize=4)
def load_settings(root: Path | None = None) -> Settings:
    root = Path(root) if root else project_root()
    with open(root / "config" / "settings.toml", "rb") as f:
        raw = tomllib.load(f)
    return Settings(
        home_lat=float(raw["home"]["lat"]),
        home_lon=float(raw["home"]["lon"]),
        home_name=raw["home"].get("name", "Home"),
        radius_miles=float(raw["area"]["radius_miles"]),
        max_radius_miles=float(raw["area"].get("max_radius_miles", 25)),
        layers_radius_miles=float(
            raw.get("layers", {}).get("radius_miles", raw["area"]["radius_miles"])
        ),
        pbf_url=raw["data"]["pbf_url"],
        pbf_file=raw["data"]["pbf_file"],
        raw_dir=root / raw["data"]["raw_dir"],
        derived_dir=root / raw["data"]["derived_dir"],
        # QUIETLOOPS_LIBRARY_DIR points the library elsewhere (make screenshot uses a temp
        # folder so captures never read or write the rider's own rides)
        library_subdir=os.environ.get("QUIETLOOPS_LIBRARY_DIR")
        or raw["data"].get("library_dir", "data/library"),
        elevation_source=raw["elevation"].get("source", "3dep"),
        tile_url=raw["elevation"]["tile_url"],
        valhalla_url=raw["elevation"].get("valhalla_url", ""),
        metric_epsg=int(raw["crs"]["metric_epsg"]),
        loops=dict(raw.get("loops", {})),
        root=root,
        timezone=raw["home"].get("timezone", "UTC"),
    )


@lru_cache(maxsize=4)
def load_lts_rules(root: Path | None = None) -> dict:
    root = Path(root) if root else project_root()
    with open(root / "config" / "lts_rules.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_yaml_config(name: str, root: Path | None = None) -> dict:
    """A YAML file from config/ (layers.yaml, layer_overrides.yaml, linkouts.yaml); {} if absent."""
    path = (Path(root) if root else project_root()) / "config" / name
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_secrets(root: Path | None = None) -> dict:
    """config/secrets.toml (gitignored; see secrets.example.toml); {} when absent.

    Only optional connectors read it (Ride with GPS); the core pipeline never needs a key.
    """
    path = (Path(root) if root else project_root()) / "config" / "secrets.toml"
    if not path.exists():
        return {}
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_bans(root: Path | None = None) -> dict:
    root = Path(root) if root else project_root()
    with open(root / "config" / "bans.geojson", encoding="utf-8") as f:
        return json.load(f)


def load_user_prefs(root: Path | None = None) -> dict:
    """User road preferences: {"banned": [edge keys], "preferred": [edge keys]}."""
    path = (Path(root) if root else project_root()) / "config" / "user_prefs.json"
    if not path.exists():
        return {"banned": [], "preferred": []}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("banned", [])
    data.setdefault("preferred", [])
    return data


def save_user_prefs(prefs: dict, root: Path | None = None) -> dict:
    path = (Path(root) if root else project_root()) / "config" / "user_prefs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {
        "banned": sorted({str(x) for x in prefs.get("banned", [])}),
        "preferred": sorted({str(x) for x in prefs.get("preferred", [])}),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2)
    return clean
