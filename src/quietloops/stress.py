"""Level of Traffic Stress (LTS 1-4) per edge from OSM tags, driven by config/lts_rules.yaml."""

from __future__ import annotations

import re
from typing import Any

_NUM = re.compile(r"(\d+(?:\.\d+)?)")


def _first(value: Any) -> Any:
    """osmnx may leave a list when merged segments disagree; take the first."""
    if isinstance(value, list | tuple):
        return value[0] if value else None
    return value


def _is_nan(v: Any) -> bool:
    return isinstance(v, float) and v != v


def parse_maxspeed(value: Any) -> float | None:
    """Parse maxspeed to mph: "25 mph" -> 25, "40" -> 40 (assumed mph), "50 km/h" -> 31.07."""
    value = _first(value)
    if value is None or _is_nan(value):
        return None
    s = str(value).strip().lower()
    m = _NUM.search(s)
    if not m:
        return None
    n = float(m.group(1))
    if "km" in s or "kph" in s:
        return n / 1.609344
    return n


def parse_lanes(value: Any) -> int | None:
    value = _first(value)
    if value is None or _is_nan(value):
        return None
    m = _NUM.search(str(value))
    return int(float(m.group(1))) if m else None


def tag(tags: dict, key: str) -> str | None:
    v = _first(tags.get(key))
    if v is None or _is_nan(v):
        return None
    s = str(v).strip()
    return s if s and s.lower() not in ("none", "nan") else None


def cycleway_values(tags: dict) -> set[str]:
    vals: set[str] = set()
    for key in ("cycleway", "cycleway:left", "cycleway:right", "cycleway:both"):
        v = tag(tags, key)
        if v:
            vals.update(p.strip().lower() for p in v.split(";"))
    return vals


def has_shoulder(tags: dict) -> bool:
    for key in ("shoulder", "shoulder:left", "shoulder:right", "shoulder:both"):
        v = tag(tags, key)
        if v and v.lower() not in ("no", "none"):
            return True
    return False


def is_unpaved(tags: dict, rules: dict) -> bool:
    surface = tag(tags, "surface")
    if not surface:
        return False
    return surface.lower() in set(rules.get("unpaved_surfaces", []))


def effective_maxspeed(tags: dict, rules: dict) -> float:
    hw = (tag(tags, "highway") or "").lower()
    v = parse_maxspeed(tags.get("maxspeed"))
    if v is not None:
        return v
    return float(rules["default_maxspeed_mph"].get(hw, 30))


def effective_lanes(tags: dict, rules: dict) -> int:
    v = parse_lanes(tags.get("lanes"))
    return v if v is not None else int(rules.get("default_lanes", 2))


def _rule_matches(
    rule: dict, hw: str, speed: float, lanes: int, cw: set[str], shoulder: bool
) -> bool:
    if "highway" in rule and hw not in rule["highway"]:
        return False
    if "maxspeed_max" in rule and speed > rule["maxspeed_max"]:
        return False
    if "maxspeed_min" in rule and speed < rule["maxspeed_min"]:
        return False
    if "lanes_max" in rule and lanes > rule["lanes_max"]:
        return False
    if "lanes_min" in rule and lanes < rule["lanes_min"]:
        return False
    if "cycleway" in rule and not (cw & set(rule["cycleway"])):
        return False
    if "shoulder" in rule and bool(rule["shoulder"]) != shoulder:
        return False
    return True


def classify_lts(tags: dict, rules: dict) -> tuple[int, str]:
    """Return (lts, rule_name) for an edge's OSM tags. First matching rule wins."""
    hw = (tag(tags, "highway") or "").lower()
    speed = effective_maxspeed(tags, rules)
    lanes = effective_lanes(tags, rules)
    cw = cycleway_values(tags)
    shoulder = has_shoulder(tags)
    lts, name = 3, "fallback"
    for rule in rules["rules"]:
        if _rule_matches(rule, hw, speed, lanes, cw, shoulder):
            lts, name = int(rule["lts"]), rule.get("name", "unnamed")
            break
    if is_unpaved(tags, rules) and lts < 4:
        lts += 1
        name += " (+1 unpaved)"
    return lts, name


def lts_multiplier(lts: int, rules: dict) -> float:
    table = rules["multipliers"]["lts"]
    return float(table.get(lts, table.get(str(lts), 1.0)))


def is_routable(tags: dict, rules: dict) -> bool:
    """Can a bike ride this edge at all (ignoring bans)?"""
    hw = (tag(tags, "highway") or "").lower()
    if hw not in set(rules["routable_classes"]):
        return False
    bicycle = (tag(tags, "bicycle") or "").lower()
    if bicycle in ("no", "private", "use_sidepath"):
        return False
    access = (tag(tags, "access") or "").lower()
    if access in ("no", "private") and bicycle not in ("yes", "designated", "permissive"):
        return False
    if hw in set(rules.get("needs_bicycle_tag", [])) and bicycle not in (
        "yes",
        "designated",
        "permissive",
    ):
        return False
    if hw == "service":
        svc = (tag(tags, "service") or "").lower()
        if svc in set(rules.get("drop_service_values", [])):
            return False
    return True


def is_display_only(tags: dict, rules: dict) -> bool:
    hw = (tag(tags, "highway") or "").lower()
    return hw in set(rules.get("display_only_classes", []))


def is_major_road(tags: dict) -> bool:
    """Trunk/primary: used to count crossings."""
    hw = (tag(tags, "highway") or "").lower()
    return hw in ("trunk", "trunk_link", "primary", "primary_link", "motorway", "motorway_link")
