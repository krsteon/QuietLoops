"""Personal route library: imported rides and routes under data/library/ (gitignored).

Sources the rider exports themselves: GPX, FIT, TCX and KML files, plain zips / .gz of those,
and the Strava "Download your account" archive (activities/ + activities.csv). Optionally
Ride with GPS links through the official API v1 when the rider has put their own key in
config/secrets.toml; any other link (Strava, Komoot, AllTrails, ...) is only saved as a
bookmark with an export hint and is never fetched.

Layout:
  data/library/index.json            {"version", "entries": {id: entry}, "bookmarks": {id: ...}}
  data/library/lines/<id>.json       the entry's geometry (kept out of the index so it stays
                                     small: every import rewrites it, every pan reads it)
  data/library/originals/<sha256>.<ext>   the file as imported (zip members unpacked)

An entry: id (sha256[:12]), sha256, name, source (gpx|fit|tcx|kml|strava|rwgps), kind
(own_ride | saved_route | club_route), date (local at home), bbox (WGS84), length_m
(EPSG:32618), n_points, filename, url, attribution, activity_type; get() adds lines
(simplified WGS84 [[lon, lat], ...] per track segment).
Re-importing the same bytes is a duplicate, not a second entry. One import call (a file, a
zip / Strava archive, a folder) writes index.json once; readers share a parsed copy that is
reloaded when the file changes.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import shapely
from pyproj import Transformer
from shapely.geometry import LineString, MultiLineString

from .config import Settings, load_secrets, load_yaml_config

log = logging.getLogger(__name__)

KINDS = ("own_ride", "saved_route", "club_route")
FILE_FORMATS = ("gpx", "fit", "tcx", "kml")
_index_lock = threading.Lock()
# what a corrupt or truncated .gz / zip member / track file raises while being read
_READ_ERRORS = (OSError, EOFError, zlib.error, zipfile.BadZipFile, ValueError, RuntimeError)
_cache_lock = threading.Lock()
_index_cache: dict[str, tuple[tuple, dict]] = {}  # index path -> (stat key, parsed index)
_simplified: dict[tuple[str, str, int], list] = {}  # (index path, entry id, zoom) -> lines


class UnreadableFile(ValueError):
    """The bytes are not a GPX / FIT / TCX / KML / zip file we can read."""


@dataclass
class Parsed:
    fmt: str  # gpx | fit | tcx | kml | rwgps
    lines: list[list[tuple[float, float]]]  # (lon, lat) per track segment
    name: str | None = None
    time: str | None = None  # ISO start time, if known
    kind_hint: str = "course"  # "activity" (a ride that happened) | "course" (a plan)
    activity_type: str | None = None


def load_library_config(root: Path | None = None) -> dict:
    """config/library.yaml from the given root, falling back to the repo copy (temp roots)."""
    return load_yaml_config("library.yaml", root) or load_yaml_config("library.yaml")


# ---------- parsers (bytes -> Parsed) ----------
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml_root(data: bytes) -> ET.Element:
    # Strava's TCX files start with whitespace before <?xml, which ElementTree rejects
    text = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise UnreadableFile(f"not readable XML: {e}") from e


def _float(text: str | None) -> float | None:
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


def parse_tcx(data: bytes) -> Parsed:
    """TCX activity or course; every <Track> is its own line, points without Position skipped."""
    root = _xml_root(data)
    lines: list[list[tuple[float, float]]] = []
    first_time = name = sport = None
    is_course = False
    for el in root.iter():
        tag = _local(el.tag)
        if tag == "Activity" and sport is None:
            sport = el.get("Sport")
        elif tag == "Course":
            is_course = True
            # only the course's own <Name>; activities have Creator/Author names (devices)
            for child in el:
                if _local(child.tag) == "Name" and child.text and name is None:
                    name = child.text.strip()
        elif tag == "Track":
            pts = []
            for tp in el:
                if _local(tp.tag) != "Trackpoint":
                    continue
                lat = lon = None
                for child in tp:
                    ct = _local(child.tag)
                    if ct == "Position":
                        for c in child:
                            if _local(c.tag) == "LatitudeDegrees":
                                lat = _float(c.text)
                            elif _local(c.tag) == "LongitudeDegrees":
                                lon = _float(c.text)
                    elif ct == "Time" and first_time is None and child.text:
                        first_time = child.text.strip()
                if lat is not None and lon is not None:
                    pts.append((lon, lat))
            if pts:
                lines.append(pts)
    if _local(root.tag) != "TrainingCenterDatabase":
        raise UnreadableFile("not a TCX file")
    return Parsed(
        "tcx",
        lines,
        name=name,
        time=first_time,
        kind_hint="course" if is_course else "activity",
        activity_type=sport,
    )


def parse_fit(data: bytes) -> Parsed:
    """FIT activity or course via fitdecode; positions are semicircles."""
    import fitdecode

    pts: list[tuple[float, float]] = []
    first_time = name = sport = file_type = None
    scale = 180.0 / 2**31
    try:
        with fitdecode.FitReader(
            io.BytesIO(data),
            check_crc=fitdecode.CrcCheck.WARN,
            error_handling=fitdecode.ErrorHandling.RAISE,
        ) as fit:
            for frame in fit:
                if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                    continue
                if frame.name == "file_id" and frame.has_field("type"):
                    file_type = frame.get_value("type")
                elif frame.name in ("course", "session") and frame.has_field("sport"):
                    sport = sport or frame.get_value("sport")
                    if frame.name == "course" and frame.has_field("name"):
                        name = frame.get_value("name")
                elif frame.name == "record":
                    if not (frame.has_field("position_lat") and frame.has_field("position_long")):
                        continue
                    la, lo = frame.get_value("position_lat"), frame.get_value("position_long")
                    if la is None or lo is None:
                        continue
                    pts.append((lo * scale, la * scale))
                    if first_time is None and frame.has_field("timestamp"):
                        ts = frame.get_value("timestamp")
                        first_time = ts.isoformat() if hasattr(ts, "isoformat") else None
    except Exception as e:  # noqa: BLE001 - fitdecode raises several error types
        raise UnreadableFile(f"not a readable FIT file: {e}") from e
    hint = "course" if str(file_type) == "course" else "activity"
    return Parsed(
        "fit",
        [pts] if pts else [],
        name=name,
        time=first_time,
        kind_hint=hint,
        activity_type=str(sport) if sport is not None else None,
    )


def parse_gpx_bytes(data: bytes) -> Parsed:
    from .gpx import parse_gpx

    try:
        g = parse_gpx(data)
    except ValueError as e:
        raise UnreadableFile(str(e)) from e
    hint = "activity" if g["timed"] else "course"
    return Parsed("gpx", g["lines"], name=g["name"], time=g["time"], kind_hint=hint)


def parse_kml_bytes(data: bytes) -> Parsed:
    from .layers import parse_kml

    try:
        k = parse_kml(data.lstrip(b"\xef\xbb\xbf \t\r\n"))
    except (ET.ParseError, ValueError) as e:  # ValueError: coordinates that are not numbers
        raise UnreadableFile(f"not a readable KML file: {e}") from e
    return Parsed("kml", k["lines"], name=k["name"])


def sniff(data: bytes, filename: str) -> str:
    """zip | gz | fit | gpx | tcx | kml from magic bytes, the XML root, then the extension."""
    if data[:4] == b"PK\x03\x04":
        return "zip"
    if data[:2] == b"\x1f\x8b":
        return "gz"
    if len(data) >= 12 and data[8:12] == b".FIT":
        return "fit"
    head = data[:2000].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith(b"<"):
        for fmt, marker in (
            ("gpx", b"<gpx"),
            ("tcx", b"<trainingcenterdatabase"),
            ("kml", b"<kml"),
        ):
            if marker in head:
                return fmt
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext in FILE_FORMATS:
        return ext
    raise UnreadableFile("not a GPX, FIT, TCX, KML or zip file")


PARSERS: dict[str, Callable[[bytes], Parsed]] = {
    "gpx": parse_gpx_bytes,
    "tcx": parse_tcx,
    "fit": parse_fit,
    "kml": parse_kml_bytes,
}


def _gunzip(data: bytes, max_bytes: int) -> bytes:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            out = f.read(max_bytes + 1)
    except _READ_ERRORS as e:  # truncated / corrupt (BadGzipFile, EOFError, zlib.error)
        raise UnreadableFile(f"not a readable .gz file: {type(e).__name__} {e}") from e
    if len(out) > max_bytes:
        raise UnreadableFile(f"decompressed file is larger than {max_bytes // 2**20} MB")
    return out


def _parse_rwgps(obj: dict, what: str, fields: dict) -> Parsed:
    """A Ride with GPS route / trip object; field names from config/library.yaml."""
    lon, lat = fields["lon"], fields["lat"]
    pts = [
        (float(p[lon]), float(p[lat]))
        for p in obj.get(fields["points"]) or []
        if p.get(lon) is not None and p.get(lat) is not None
    ]
    when = next((obj[k] for k in fields["time"] if obj.get(k)), None)
    return Parsed(
        "rwgps",
        [pts] if pts else [],
        name=obj.get(fields["name"]),
        time=when,
        kind_hint="activity" if what == "trips" else "course",
    )


def local_date(iso: str | None, tz: str) -> str | None:
    """The calendar date at home of an ISO time (UTC when it has no offset): an evening ride
    in New Jersey is stored as the next day in UTC."""
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso.strip().replace("Z", "+00:00"))
    except ValueError:
        return iso[:10] or None
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown time zone %r in settings; ride dates are UTC", tz)
        zone = UTC
    return t.astimezone(zone).date().isoformat()


# ---------- geometry ----------
def split_jumps(
    line: list[tuple[float, float]], to_m: Transformer, jump_m: float
) -> list[list[tuple[float, float]]]:
    """Split a (lon, lat) line wherever consecutive points are more than jump_m apart."""
    if len(line) < 2:
        return [line]
    a = np.asarray(line, dtype=float)
    x, y = to_m.transform(a[:, 0], a[:, 1])
    gaps = np.hypot(np.diff(x), np.diff(y))
    cuts = np.nonzero(gaps > jump_m)[0] + 1
    return [list(map(tuple, p)) for p in np.split(a, cuts)]


# ---------- the library ----------
@dataclass
class ImportReport:
    imported: list[dict] = field(default_factory=list)
    duplicates: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)  # {"name", "reason"}

    def merge(self, other: ImportReport) -> None:
        self.imported += other.imported
        self.duplicates += other.duplicates
        self.skipped += other.skipped

    def reasons(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for s in self.skipped:
            out[s["reason"]] = out.get(s["reason"], 0) + 1
        return out

    def summary(self) -> str:
        parts = [f"imported {len(self.imported)}", f"duplicates {len(self.duplicates)}"]
        reasons = self.reasons()
        skipped = f"skipped {len(self.skipped)}"
        if reasons:
            skipped += " (" + "; ".join(f"{r}: {n}" for r, n in reasons.items()) + ")"
        return ", ".join([*parts, skipped])

    def to_dict(self) -> dict:
        return {
            "imported": [summary_of(e) for e in self.imported],
            "duplicates": [summary_of(e) for e in self.duplicates],
            "skipped": self.skipped,
            "skipped_reasons": self.reasons(),
            "summary": self.summary(),
        }


def summary_of(entry: dict) -> dict:
    """An index entry without its geometry (for lists and import reports)."""
    return {k: v for k, v in entry.items() if k != "lines"}


class Library:
    def __init__(self, settings: Settings, cfg: dict | None = None):
        self.settings = settings
        self.cfg = cfg if cfg is not None else load_library_config(settings.root)
        self.icfg = self.cfg.get("import", {})
        self.dir = settings.library_dir
        self.index_path = self.dir / "index.json"
        self.lines_dir = self.dir / "lines"
        self.originals = self.dir / "originals"
        self.to_m = Transformer.from_crs(
            "EPSG:4326", f"EPSG:{settings.metric_epsg}", always_xy=True
        )
        self.to_wgs = Transformer.from_crs(
            f"EPSG:{settings.metric_epsg}", "EPSG:4326", always_xy=True
        )

    # ---- index ----
    def _load(self) -> dict:
        """A fresh copy of index.json, for a writer that changes it and then _save()s."""
        if not self.index_path.exists():
            return {"version": 1, "entries": {}, "bookmarks": {}}
        with open(self.index_path, encoding="utf-8") as f:
            idx = json.load(f)
        idx.setdefault("entries", {})
        idx.setdefault("bookmarks", {})
        return idx

    def _read(self) -> dict:
        """The parsed index shared by readers (lists, /browse on every pan), reloaded only
        when index.json changes. Callers must not modify it."""
        key_path = str(self.index_path)
        try:
            st = self.index_path.stat()
        except FileNotFoundError:
            return {"version": 1, "entries": {}, "bookmarks": {}}
        key = (st.st_mtime_ns, st.st_size, st.st_ino)
        with _cache_lock:
            hit = _index_cache.get(key_path)
            if hit and hit[0] == key:
                return hit[1]
        idx = self._load()
        with _cache_lock:
            _index_cache[key_path] = (key, idx)
            for k in [k for k in _simplified if k[0] == key_path]:
                del _simplified[k]
        return idx

    def _save(self, idx: dict) -> None:
        """index.json without geometry; new entries' lines (and those of an index written by
        an older version, which kept them inline) go to lines/<id>.json first."""
        self.dir.mkdir(parents=True, exist_ok=True)
        for e in idx["entries"].values():
            if "lines" in e:
                self.lines_dir.mkdir(parents=True, exist_ok=True)
                (self.lines_dir / f"{e['id']}.json").write_text(
                    json.dumps(e["lines"], separators=(",", ":")), encoding="utf-8"
                )
        out = {**idx, "entries": {k: summary_of(e) for k, e in idx["entries"].items()}}
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.index_path)

    def _lines(self, entry: dict) -> list:
        if "lines" in entry:
            return entry["lines"]
        path = self.lines_dir / f"{entry['id']}.json"
        if not path.exists():
            log.warning("library entry %s has no geometry file %s", entry["id"], path)
            return []
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def entries(self) -> list[dict]:
        """Entries without geometry, newest ride / import first."""
        idx = self._read()
        rows = [summary_of(e) for e in idx["entries"].values()]
        return sorted(rows, key=lambda e: (e.get("date") or "", e["imported_at"]), reverse=True)

    def bookmarks(self) -> list[dict]:
        return sorted(self._read()["bookmarks"].values(), key=lambda b: b["added_at"], reverse=True)

    def get(self, entry_id: str) -> dict | None:
        """The entry with its geometry ("lines")."""
        e = self._read()["entries"].get(entry_id)
        return None if e is None else {**e, "lines": self._lines(e)}

    def delete(self, entry_id: str) -> bool:
        with _index_lock:
            idx = self._load()
            if entry_id in idx["bookmarks"]:
                idx["bookmarks"].pop(entry_id)
                self._save(idx)
                return True
            entry = idx["entries"].pop(entry_id, None)
            if entry is None:
                return False
            self._save(idx)
        for path in (
            self.originals / f"{entry['sha256']}.{entry['ext']}",
            self.lines_dir / f"{entry_id}.json",
        ):
            if path.exists():
                path.unlink()
        return True

    # ---- import ----
    def import_bytes(
        self,
        data: bytes,
        filename: str,
        kind: str | None = None,
        extra: dict | None = None,
    ) -> ImportReport:
        """One uploaded / read file: a track file, a .gz of one, or a zip (Strava or plain).
        index.json is written once at the end (also when an error stops the import)."""
        if kind is not None and kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        report = ImportReport()
        with _index_lock:
            idx = self._load()
            try:
                self._import(data, filename, kind, extra or {}, report, idx)
            finally:
                if report.imported:
                    self._save(idx)
        return report

    def import_path(self, path: Path, kind: str | None = None) -> ImportReport:
        """A file (track, .gz, zip / Strava archive) or a folder of them (recursive)."""
        if kind is not None and kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        report = ImportReport()
        files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
        with _index_lock:
            idx = self._load()
            try:
                for p in files:
                    if p.name.startswith("."):
                        continue
                    try:
                        self._import(p.read_bytes(), p.name, kind, {}, report, idx)
                    except UnreadableFile as e:
                        report.skipped.append({"name": p.name, "reason": short_reason(e)})
            finally:
                if report.imported:
                    self._save(idx)
        return report

    def _import(
        self,
        data: bytes,
        filename: str,
        kind: str | None,
        extra: dict,
        report: ImportReport,
        idx: dict,
    ) -> None:
        fmt = sniff(data, filename)
        max_member = int(float(self.icfg.get("max_member_mb", 80)) * 2**20)
        if fmt == "zip":
            self._import_zip(data, filename, kind, report, max_member, idx)
            return
        if fmt == "gz":
            inner = filename[:-3] if filename.lower().endswith(".gz") else filename
            self._import(_gunzip(data, max_member), inner, kind, extra, report, idx)
            return
        parsed = PARSERS[fmt](data)
        self._add(parsed, data, fmt, filename, kind, extra, report, idx)

    def _import_zip(
        self,
        data: bytes,
        filename: str,
        kind: str | None,
        report: ImportReport,
        max_member: int,
        idx: dict,
    ) -> None:
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise UnreadableFile(f"not a readable zip file: {e}") from e
        names = [n for n in zf.namelist() if not n.endswith("/") and "__MACOSX" not in n]
        csv_name = next((n for n in names if n.rsplit("/", 1)[-1] == "activities.csv"), None)

        def read(name: str) -> bytes:
            try:
                with zf.open(name) as f:
                    out = f.read(max_member + 1)
            except _READ_ERRORS as e:  # a corrupt member (bad CRC, zlib.error, encrypted)
                raise UnreadableFile(f"not a readable zip member: {type(e).__name__} {e}") from e
            if len(out) > max_member:
                raise UnreadableFile(f"larger than {max_member // 2**20} MB")
            if name.lower().endswith(".gz"):
                out = _gunzip(out, max_member)
            return out

        if csv_name is None:  # a plain zip of track files (or a KMZ)
            for name in names:
                base = name.rsplit("/", 1)[-1]
                inner = base[:-3] if base.lower().endswith(".gz") else base
                if inner.lower().rsplit(".", 1)[-1] not in FILE_FORMATS:
                    continue
                try:
                    self._import(read(name), inner, kind, {}, report, idx)
                except UnreadableFile as e:
                    report.skipped.append({"name": base, "reason": short_reason(e)})
            return

        # Strava archive: activities.csv names each activity's file and type
        sc = self.cfg["strava"]
        col = sc["columns"]
        prefix = csv_name[: -len("activities.csv")]
        cycling = {_norm_type(t) for t in self.icfg.get("strava_cycling_types", [])}
        rows = list(csv.DictReader(io.StringIO(read(csv_name).decode("utf-8-sig", "replace"))))
        members = set(names)
        for row in rows:
            title = (row.get(col["name"]) or row.get(col["id"]) or "activity").strip()
            atype = (row.get(col["type"]) or "").strip()
            fname = (row.get(col["file"]) or "").strip()
            if _norm_type(atype) not in cycling:
                report.skipped.append(
                    {"name": title, "reason": f"not a cycling activity ({atype or 'no type'})"}
                )
                continue
            if not fname:
                report.skipped.append({"name": title, "reason": "no GPS file (manual entry)"})
                continue
            member = prefix + fname
            if member not in members:
                report.skipped.append({"name": title, "reason": "file missing from the archive"})
                continue
            inner = fname.rsplit("/", 1)[-1]
            inner = inner[:-3] if inner.lower().endswith(".gz") else inner
            try:
                raw = read(member)
                fmt = sniff(raw, inner)
                if fmt not in PARSERS:  # e.g. a zip inside the archive
                    raise UnreadableFile(f"not a GPX, FIT, TCX or KML file ({fmt})")
                parsed = PARSERS[fmt](raw)
            except UnreadableFile as e:
                report.skipped.append({"name": title, "reason": short_reason(e)})
                continue
            parsed.name = title or parsed.name
            parsed.time = parsed.time or _strava_date(row.get(col["date"]), sc["date_formats"])
            parsed.activity_type = atype
            aid = (row.get(col["id"]) or "").strip()
            extra = {"source": "strava"}
            if aid:  # a link back to the activity, never fetched
                extra["url"] = sc["activity_url"].format(id=aid)
            self._add(parsed, raw, parsed.fmt, inner, kind or "own_ride", extra, report, idx)

    def _add(
        self,
        parsed: Parsed,
        original: bytes,
        ext: str,
        filename: str,
        kind: str | None,
        extra: dict,
        report: ImportReport,
        idx: dict,
    ) -> None:
        """Add one parsed track to idx (the caller holds _index_lock and saves idx)."""
        name = parsed.name or Path(filename).stem or "imported route"
        jump = float(self.icfg.get("split_jump_m", 300))
        min_pts = int(self.icfg.get("min_points", 2))
        lines = [
            part
            for line in parsed.lines
            for part in split_jumps(line, self.to_m, jump)
            if len(part) >= min_pts
        ]
        if not lines:
            report.skipped.append({"name": name, "reason": "no GPS points"})
            return
        sha = hashlib.sha256(original).hexdigest()
        url = extra.get("url")
        dup = idx["entries"].get(sha[:12])
        if dup is None and url and extra.get("source") == "rwgps":
            dup = next((e for e in idx["entries"].values() if e.get("url") == url), None)
        if dup is not None:
            report.duplicates.append(dup)
            return
        tol = float(self.icfg.get("simplify_m", 3))
        length = 0.0
        stored = []
        for line in lines:
            a = np.asarray(line, dtype=float)
            x, y = self.to_m.transform(a[:, 0], a[:, 1])
            lm = LineString(np.c_[x, y])
            length += lm.length
            s = np.asarray(lm.simplify(tol).coords)
            lon, lat = self.to_wgs.transform(s[:, 0], s[:, 1])
            stored.append(
                [[round(float(a), 6), round(float(b), 6)] for a, b in zip(lon, lat, strict=True)]
            )
        allpts = np.concatenate([np.asarray(s) for s in stored])
        default_kinds = self.icfg.get("default_kinds", {})
        entry = {
            "id": sha[:12],
            "sha256": sha,
            "ext": ext,
            "name": str(name)[:200],
            "source": extra.get("source", parsed.fmt),
            "kind": kind or default_kinds.get(parsed.kind_hint, "saved_route"),
            # files store UTC; the date is the day at home (settings [home].timezone)
            "date": local_date(parsed.time, self.settings.timezone),
            "started_at": parsed.time,
            "activity_type": parsed.activity_type,
            "filename": filename,
            "url": url,
            "attribution": extra.get("attribution"),
            "imported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "bbox": [
                round(float(allpts[:, 0].min()), 6),
                round(float(allpts[:, 1].min()), 6),
                round(float(allpts[:, 0].max()), 6),
                round(float(allpts[:, 1].max()), 6),
            ],
            "length_m": round(length, 1),
            "n_points": int(sum(len(line) for line in lines)),
            "lines": stored,
        }
        self.originals.mkdir(parents=True, exist_ok=True)
        (self.originals / f"{sha}.{ext}").write_bytes(original)
        idx["entries"][entry["id"]] = entry
        report.imported.append(entry)

    # ---- links ----
    def add_bookmark(self, url: str, site: str, hint: str) -> dict:
        bid = "bm-" + hashlib.sha1(url.encode()).hexdigest()[:10]
        with _index_lock:
            idx = self._load()
            bm = idx["bookmarks"].get(bid) or {
                "id": bid,
                "url": url,
                "site": site,
                "hint": hint,
                "added_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            idx["bookmarks"][bid] = bm
            self._save(idx)
        return bm

    def import_url(
        self,
        url: str,
        kind: str | None = None,
        fetch_json: Callable[[str, dict, dict], dict] | None = None,
        secrets: dict | None = None,
    ) -> dict:
        """A pasted link -> {"status", "message", "report"?, "bookmark"?}.

        Ride with GPS links import through the official API when config/secrets.toml has the
        rider's key; every other link (and RWGPS without a key) only becomes a bookmark.
        """
        url = url.strip()
        if not re.match(r"^https?://", url, re.I):
            raise ValueError("paste a full link starting with https://")
        rw = self.cfg["rwgps"]
        m = re.search(rw["link_pattern"], url)
        if m:
            secrets = load_secrets(self.settings.root) if secrets is None else secrets
            creds = secrets.get("ridewithgps") or {}
            if not (creds.get("api_key") and creds.get("auth_token")):
                bm = self.add_bookmark(url, "Ride with GPS", rw.get("no_key_message", ""))
                return {"status": "needs_key", "message": rw.get("no_key_message"), "bookmark": bm}
            privacy = re.search(r"[?&]privacy_code=([A-Za-z0-9_-]+)", url)
            return self._import_rwgps(
                m.group(1),
                m.group(2),
                privacy.group(1) if privacy else None,
                url,
                kind,
                fetch_json or _http_json(rw),
                creds,
            )
        for site in self.cfg.get("bookmark_sites", []):
            if re.search(site["match"], url, re.I):
                bm = self.add_bookmark(url, site["site"], site["hint"])
                return {"status": "bookmarked", "message": site["hint"], "bookmark": bm}
        bm = self.add_bookmark(url, "Web link", "")
        return {"status": "bookmarked", "message": "saved as a bookmark", "bookmark": bm}

    def _import_rwgps(
        self,
        what: str,
        rid: str,
        privacy: str | None,
        url: str,
        kind: str | None,
        fetch_json: Callable[[str, dict, dict], dict],
        creds: dict,
    ) -> dict:
        rw = self.cfg["rwgps"]
        base = rw["base_url"].rstrip("/")
        keys, fields = rw["response_keys"], rw["fields"]
        headers = {"x-rwgps-api-key": creds["api_key"], "x-rwgps-auth-token": creds["auth_token"]}
        params = {"privacy_code": privacy} if privacy else {}
        defaults = self.icfg.get("default_kinds", {})
        report = ImportReport()

        def one(kind_of: str, item_id: str, item_kind: str | None) -> None:
            item_url = rw["item_url"].format(what=kind_of, id=item_id)
            # already in the library: no second request (and no credentials sent again)
            entries = self._read()["entries"].values()
            known = next((e for e in entries if e.get("url") == item_url), None)
            if known is not None:
                report.duplicates.append(known)
                return
            data = fetch_json(f"{base}/{kind_of}/{item_id}.json", headers, params)
            obj = data.get(keys[kind_of]) or {}
            parsed = _parse_rwgps(obj, kind_of, fields)
            original = json.dumps(obj, sort_keys=True).encode("utf-8")
            if not item_kind:
                item_kind = defaults.get(f"rwgps_{kind_of[:-1]}")
            credit = rw["attribution"].format(
                what=kind_of[:-1].capitalize(), user_id=obj.get(fields["user_id"]) or "?"
            )
            extra = {"source": "rwgps", "url": item_url, "attribution": credit}
            with _index_lock:
                idx = self._load()
                self._add(
                    parsed,
                    original,
                    "json",
                    f"rwgps-{kind_of[:-1]}-{item_id}.json",
                    item_kind,
                    extra,
                    report,
                    idx,
                )
                if report.imported and report.imported[-1].get("url") == item_url:
                    self._save(idx)

        try:
            if what == "collections":
                data = fetch_json(f"{base}/collections/{rid}.json", headers, params)
                coll = data.get(keys["collections"]) or {}
                items = [("routes", r["id"]) for r in coll.get("routes") or []]
                items += [("trips", t["id"]) for t in coll.get("trips") or []]
                cap = int(rw.get("max_collection_items", 50))
                for kind_of, item_id in items[:cap]:
                    one(kind_of, str(item_id), kind or defaults.get("rwgps_collection"))
                if len(items) > cap:
                    report.skipped.append(
                        {"name": coll.get("name") or url, "reason": f"collection over {cap} items"}
                    )
            else:
                one(what, rid, kind)
        except Exception as e:  # noqa: BLE001 - surfaced to the rider as a message
            raise ConnectorError(f"Ride with GPS: {e}") from e
        return {"status": "imported", "message": report.summary(), "report": report.to_dict()}

    # ---- browse ----
    def features_in_bbox(
        self,
        bbox: tuple[float, float, float, float],
        kinds: set[str] | None = None,
        zoom: float | None = None,
    ) -> list[dict]:
        """GeoJSON features for /browse: library tracks whose bbox meets the view. With a zoom
        they are simplified to half a screen pixel (like the trail layers; cached per whole
        zoom level) and clipped to the view plus a margin, so a zoomed-in pan over many long
        rides sends only what is on screen."""
        x0, y0, x1, y1 = bbox
        z = int(zoom) if zoom is not None else None
        mx, my = (x1 - x0) * 0.25, (y1 - y0) * 0.25
        out = []
        for e in self._read()["entries"].values():
            if kinds and e["kind"] not in kinds:
                continue
            bx0, by0, bx1, by1 = e["bbox"]
            if bx1 < x0 or bx0 > x1 or by1 < y0 or by0 > y1:
                continue
            lines = self._lines_at(e, z)
            clip = (x0 - mx, y0 - my, x1 + mx, y1 + my)
            inside = bx0 >= clip[0] and by0 >= clip[1] and bx1 <= clip[2] and by1 <= clip[3]
            if z is not None and not inside:
                lines = _clip(lines, clip)
                if not lines:
                    continue
            out.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "MultiLineString", "coordinates": lines},
                    "properties": {
                        "id": f"library:{e['id']}",
                        "library_id": e["id"],
                        "source": "library",
                        "origin": e["source"],
                        "kind": e["kind"],
                        "name": e["name"],
                        "date": e.get("date"),
                        "length_m": e["length_m"],
                        "url": e.get("url"),
                        "attribution": e.get("attribution"),
                    },
                }
            )
        return out

    def _lines_at(self, entry: dict, zoom: int | None) -> list:
        if zoom is None:
            return self._lines(entry)
        key = (str(self.index_path), entry["id"], zoom)
        with _cache_lock:
            hit = _simplified.get(key)
        if hit is not None:
            return hit
        tol = 360.0 / (512.0 * 2.0**zoom)  # half a 256-px screen pixel, in degrees
        full = self._lines(entry)
        lines = []
        for line in full:
            s = LineString(line).simplify(tol, preserve_topology=False)
            if not s.is_empty and len(s.coords) >= 2:
                lines.append([[round(x, 6), round(y, 6)] for x, y in s.coords])
        lines = lines or full
        with _cache_lock:
            _simplified[key] = lines
        return lines


def _clip(lines: list, box: tuple[float, float, float, float]) -> list:
    """[[lon, lat], ...] lines cut to a rectangle (pieces outside it dropped)."""
    g = shapely.clip_by_rect(MultiLineString(lines), *box)
    parts = getattr(g, "geoms", [g])
    return [
        [[round(x, 6), round(y, 6)] for x, y in part.coords]
        for part in parts
        if part.geom_type == "LineString" and not part.is_empty and len(part.coords) >= 2
    ]


class ConnectorError(RuntimeError):
    """An optional connector (Ride with GPS) failed; the message is shown to the rider."""


def _http_json(rw: dict) -> Callable[[str, dict, dict], dict]:
    def get(url: str, headers: dict, params: dict) -> dict:
        import httpx

        h = {"User-Agent": rw.get("user_agent", "QuietLoops"), "Accept": "application/json"}
        r = httpx.get(url, headers={**h, **headers}, params=params, timeout=rw.get("timeout_s", 30))
        if r.status_code in (401, 403):
            raise ConnectorError(
                f"{r.status_code}: not allowed (check the key, or the route is private)"
            )
        if r.status_code == 404:
            raise ConnectorError("404: not found")
        r.raise_for_status()
        return r.json()

    return get


def _norm_type(t: str) -> str:
    return re.sub(r"[\s_-]+", "", (t or "").lower())


def _strava_date(s: str | None, formats: list[str]) -> str | None:
    """activities.csv dates look like 'Jun 3, 2023, 10:15:00 PM' (UTC)."""
    if not s:
        return None
    for fmt in formats:
        try:
            return datetime.strptime(s.strip(), fmt).isoformat()
        except ValueError:
            continue
    return None


def short_reason(e: Exception) -> str:
    """The first clause of a long error message (a parser detail is too much for the rider)."""
    return str(e).split(":")[0] if len(str(e)) > 60 else str(e)
