"""Plain-language "What to expect" notes for any Route (generated, manual or imported).

Notes are ordered by mile marker, e.g.
  Mile 3.2-4.0: 0.8 mi on Main Street (LTS 3, 35 mph)       (a posted limit from OSM)
  Mile 4.4-4.7: 0.3 mi on Union Avenue (LTS 4, ~45 mph assumed for a primary road)
  Mile 6.1: crosses Hamburg Turnpike (CR 694) at Boonton Avenue (major road crossing)
  Mile 8.4-8.7: steepest climb, 0.3 mi at 7% avg (max 11%), +80 ft
  Mile 9.0-9.6: unpaved (gravel) on Pyramid Mountain Trail
  Mile 2.1-2.5: uses 0.4 mi of a banned road: Paterson-Hamburg Turnpike
  Mile 3.0-3.4: uses 0.4 mi of a trail closed to bikes: Posts Brook Trail (Norvin Green...)
  Mile 4.1-4.6: 0.5 mi on Wyanokie Crest Trail, a woods trail (dirt or unknown surface), ...
  Mile 6.2-8.0: Highlands Rail Trail: bike path, no cars
  Mile 2.1: Car-free option: the Pequannock River Trail is 0.1 mi away here; see Car-free options
plus a one-line summary ("Mostly quiet: 92% LTS 1-2; two busy stretches totalling 1.1 mi;
one major crossing; 640 ft of climbing"). Consecutive edges are grouped by road name and LTS;
every threshold is in config/explain.yaml.

Each note: {"kind", "text", "severity" (info|medium|high), "from_m", "to_m", "from_mi",
"to_mi", "lat", "lon"}; from_m / to_m are distances along the route, matching route.profile,
so the UI can highlight the stretch on the map.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .config import MILE_M, load_yaml_config
from .graph import Prefs, RoutingGraph
from .routing import Route, _name

WORDS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
_ORDER = {
    "gap": 0,
    "banned": 1,
    "closed": 2,
    "crossing": 3,
    "busy": 4,
    "unpaved": 5,
    "woods": 6,
    "climb": 7,
    "carfree": 8,
    "trail_option": 9,
}


def load_explain_config(root: Path | None = None) -> dict:
    return load_yaml_config("explain.yaml", root) or load_yaml_config("explain.yaml")


def _mi(m: float) -> str:
    """Miles for prose: two decimals under a tenth, else one."""
    mi = m / MILE_M
    return f"{mi:.2f}" if mi < 0.095 else f"{mi:.1f}"


def _count(n: int, one: str, many: str) -> str:
    return f"{WORDS[n] if n < len(WORDS) else n} {one if n == 1 else many}"


def _note(kind: str, a: float, b: float, text: str, severity: str, ll=None) -> dict:
    ma, mb = a / MILE_M, b / MILE_M
    where = f"Mile {ma:.1f}" if mb - ma < 0.05 else f"Mile {ma:.1f}–{mb:.1f}"
    n = {
        "kind": kind,
        "text": f"{where}: {text}",
        "severity": severity,
        "from_m": round(a, 1),
        "to_m": round(b, 1),
        "from_mi": round(ma, 2),
        "to_mi": round(mb, 2),
    }
    if ll is not None:
        n["lon"], n["lat"] = round(ll[0], 6), round(ll[1], 6)
    return n


def _runs(keys: list, breaks: set[int]) -> list[tuple[int, int]]:
    """[i, j) index ranges of equal, non-None consecutive keys; a break index starts anew."""
    out: list[tuple[int, int]] = []
    i = 0
    n = len(keys)
    while i < n:
        if keys[i] is None:
            i += 1
            continue
        j = i + 1
        while j < n and keys[j] == keys[i] and j not in breaks:
            j += 1
        out.append((i, j))
        i = j
    return out


def _busy_runs(
    names: list[str],
    lts: np.ndarray,
    length: np.ndarray,
    min_lts: int,
    merge_gap: float,
    breaks: set[int],
) -> list[tuple[int, int]]:
    """[i, j) ranges on one road name that start and end on a busy edge; quieter edges of
    the same road in between are kept while they add up to less than merge_gap."""
    out: list[tuple[int, int]] = []
    n = len(names)
    i = 0
    while i < n:
        if lts[i] < min_lts:
            i += 1
            continue
        j = last = i  # last busy edge so far
        quiet = 0.0
        while j + 1 < n and names[j + 1] == names[i] and (j + 1) not in breaks:
            j += 1
            if lts[j] >= min_lts:
                last, quiet = j, 0.0
            else:
                quiet += float(length[j])
                if quiet >= merge_gap:
                    break
        out.append((i, last + 1))
        i = last + 1
    return out


def _speed_text(data: list[dict], hot: list[int], bc: dict) -> str | None:
    """The posted limit where OSM has one (the fastest tagged edge); otherwise say that the
    speed is the road class's assumed default (maxspeed_mph falls back to lts_rules.yaml)."""
    tagged = [float(data[k]["maxspeed_mph"]) for k in hot if data[k].get("maxspeed_tagged")]
    if tagged:
        return bc.get("speed_tagged", "{mph:.0f} mph").format(mph=max(tagged))
    k = max(hot, key=lambda k: float(data[k].get("maxspeed_mph") or 0))
    mph = float(data[k].get("maxspeed_mph") or 0)
    if not mph:
        return None
    highway = str(data[k].get("highway") or "road").replace("_", " ")
    tpl = bc.get("speed_assumed", "~{mph:.0f} mph assumed for a {highway} road")
    return tpl.format(mph=mph, highway=highway)


def _longest(values: list, weights: np.ndarray):
    """The value covering the most length (None values ignored)."""
    tally: dict = {}
    for v, w in zip(values, weights, strict=True):
        if v:
            tally[v] = tally.get(v, 0.0) + float(w)
    return max(tally, key=tally.get) if tally else None


def explain_route(
    rg: RoutingGraph,
    route: Route,
    prefs: Prefs | None = None,
    cfg: dict | None = None,
    match: dict | None = None,
    options: list[dict] | None = None,
) -> dict:
    """{"summary": str, "notes": [note, ...]} for a Route; match = MatchResult.to_dict(),
    options = carfree.trail_options(...)["options"] (a note at each tap-in point)."""
    cfg = cfg if cfg is not None else load_explain_config(rg.settings.root)
    prefs = prefs or Prefs()
    edges = list(route.edges)
    if not edges:
        return {"summary": "Empty route.", "notes": []}
    ea = np.asarray(edges)
    length = rg.length[ea]
    start = np.r_[0.0, np.cumsum(length)[:-1]]
    end = start + length
    breaks = set(route.extra.get("piece_starts", []))
    data = [rg.edge_data(e) for e in edges]
    names = [_name(d) for d in data]
    user_banned = rg.user_banned_mask(prefs)[ea]
    closed = rg.closed[ea]
    # trails closed to bikes get their own wording (below), not "banned road"
    banned = (rg.banned[ea] & ~closed) | user_banned

    def mid_ll(i: int) -> tuple[float, float]:
        c = data[i]["geometry"].coords
        return c[len(c) // 2]

    notes: list[dict] = []
    # busy stretches: consecutive LTS >= min_lts edges of one road; a quieter bit of the same
    # road shorter than merge_gap_m (a lane change, a short shoulder) does not split it
    bc = cfg.get("busy", {})
    min_lts = int(bc.get("min_lts", 3))
    merge_gap = float(bc.get("merge_gap_m", 250))
    lts = rg.lts[ea]
    busy_m = 0.0
    n_busy = 0
    for i, j in _busy_runs(names, lts, length, min_lts, merge_gap, breaks):
        hot = [k for k in range(i, j) if lts[k] >= min_lts]
        run_m = float(length[i:j].sum())
        if float(length[hot].sum()) < float(bc.get("min_length_m", 160)):
            continue
        classes = sorted({int(lts[k]) for k in hot})
        lanes = max(int(data[k].get("lanes_n") or 0) for k in hot)
        cls = f"LTS {classes[0]}" if len(classes) == 1 else f"LTS {classes[0]}\u2013{classes[-1]}"
        bits = [cls]
        speed = _speed_text(data, hot, bc)
        if speed:
            bits.append(speed)
        if lanes >= int(bc.get("many_lanes", 4)):
            bits.append(f"{lanes} lanes")
        text = f"{_mi(run_m)} mi on {names[i]} ({', '.join(bits)})"
        sev = "high" if classes[-1] >= 4 else "medium"
        notes.append(_note("busy", start[i], end[j - 1], text, sev, mid_ll(hot[len(hot) // 2])))
        busy_m += run_m
        n_busy += 1

    # banned roads (default bans and the rider's own)
    ban_min = float(cfg.get("banned", {}).get("min_length_m", 0))
    banned_m = 0.0
    keys = [names[i] if banned[i] else None for i in range(len(edges))]
    for i, j in _runs(keys, breaks):
        run_m = float(length[i:j].sum())
        if run_m < ban_min or run_m <= 0:
            continue
        mine = " (banned by you)" if user_banned[i:j].any() and not rg.banned[ea[i:j]].any() else ""
        text = f"uses {_mi(run_m)} mi of a banned road: {names[i]}{mine}"
        notes.append(_note("banned", start[i], end[j - 1], text, "high", mid_ll(i)))
        banned_m += run_m

    # trails closed to bikes: one note per trail and reason
    closed_m = 0.0
    keys = [
        (names[i], str(rg.closed_reason[ea[i]])) if closed[i] and not user_banned[i] else None
        for i in range(len(edges))
    ]
    for i, j in _runs(keys, breaks):
        run_m = float(length[i:j].sum())
        if run_m <= 0:
            continue
        tname = rg.cf_name[ea[i]] or names[i]
        text = cfg.get("closed", "uses {mi} mi of a trail closed to bikes: {name} ({reason})")
        text = text.format(mi=_mi(run_m), name=tname, reason=keys[i][1])
        notes.append(_note("closed", start[i], end[j - 1], text, "high", mid_ll(i)))
        closed_m += run_m

    # woods trails (not everyday): singletrack, hiking trails, rough or unknown surface
    wc = cfg.get("woods", {})
    excl = rg.cf_cls[ea] == -1
    keys = [(rg.cf_name[ea[i]] or names[i]) if excl[i] else None for i in range(len(edges))]
    for i, j in _runs(keys, breaks):
        run_m = float(length[i:j].sum())
        if run_m < float(wc.get("min_length_m", 100)):
            continue
        tpl = wc.get("text", "{mi} mi on {name}, a woods trail")
        text = tpl.format(mi=_mi(run_m), name=keys[i])
        notes.append(_note("woods", start[i], end[j - 1], text, "medium", mid_ll(i)))

    # car-free runs (route.extra["trails"], computed by build_route)
    notes += _carfree_notes(rg, route, ea, start, cfg.get("carfree", {}))
    # tap-in options: where the route could hop onto a car-free path
    for o in options or []:
        # near is a place phrase already ("right here", "0.4 mi away by road")
        tpl = cfg.get(
            "trail_option", "Car-free option: the {trail} is {near}; see Car-free options"
        )
        text = tpl.format(trail=o["trail"], near=o.get("near") or "near")
        at = float(o["at_mi"]) * MILE_M
        ll = (o["tap"][1], o["tap"][0]) if o.get("tap") else None
        n = _note("trail_option", at, at, text, "info", ll)
        n["option_id"] = o.get("id")
        notes.append(n)

    # unpaved stretches (any name), labelled with the main surface and road
    uc = cfg.get("unpaved", {})
    unp = rg.unpaved[ea]
    keys = ["u" if unp[i] else None for i in range(len(edges))]
    for i, j in _runs(keys, breaks):
        run_m = float(length[i:j].sum())
        if run_m < float(uc.get("min_length_m", 100)):
            continue
        surface = _longest([d.get("surface") for d in data[i:j]], length[i:j])
        road = _longest(names[i:j], length[i:j])
        kind = (
            f"unpaved ({surface.replace('_', ' ')})"
            if surface and surface != "unpaved"
            else "unpaved"
        )
        notes.append(
            _note("unpaved", start[i], end[j - 1], f"{kind} on {road}", "medium", mid_ll(i))
        )

    # major-road crossings: a node on a trunk/primary road while the route itself is not on it
    cc = cfg.get("crossings", {})
    merge = float(cc.get("merge_within_m", 80))
    last_at = -1e9
    n_cross = 0
    for i in range(1, len(edges)):
        if i in breaks:
            continue
        node = int(rg.ev[edges[i - 1]])
        if node not in rg.major_nodes or rg.major[edges[i - 1]] or rg.major[edges[i]]:
            continue
        at = float(start[i])
        if at - last_at < merge:  # the second carriageway of the same road
            last_at = at
            continue
        last_at = at
        osm = int(rg.node_ids[node])
        majors = sorted(
            {
                _name(d)
                for _u, _v, d in list(rg.G.in_edges(osm, data=True))
                + list(rg.G.out_edges(osm, data=True))
                if d.get("major")
            }
        )
        road = names[i] if not names[i].startswith("unnamed") else names[i - 1]
        named = [m for m in majors if not m.startswith("unnamed")]
        if named:
            what = " / ".join(named)
        elif any(m.endswith("_link") for m in majors):
            what = "a highway ramp"
        else:
            what = "a major road"
        text = f"crosses {what} at {road} (major road crossing)"
        notes.append(_note("crossing", at, at, text, "medium", rg.lonlat(node)))
        n_cross += 1

    notes += _climbs(rg, route, ea, start, end, cfg.get("climbs", {}))
    notes += _gap_notes(rg, match)
    notes.sort(key=lambda n: (n["from_m"], _ORDER.get(n["kind"], 9)))
    summary = _summary(route, cfg, n_busy, busy_m, banned_m, n_cross, match, closed_m)
    cf_mi = float(route.extra.get("carfree_miles") or 0.0)
    if cf_mi >= 0.1:
        tpl = (cfg.get("carfree") or {}).get("summary", "{mi} mi car-free")
        summary += " · " + tpl.format(mi=f"{cf_mi:.1f}")
    return {"summary": summary, "notes": notes}


def _beside_road(rg: RoutingGraph, e: int) -> str | None:
    """Name of the road a sidepath runs beside (the nearest class-0 road edge)."""
    if rg._edge_tree is None:
        return None
    c = rg.edge_data(e)["geom_m"].coords
    x, y = c[len(c) // 2][:2]
    _d, idx = rg._edge_tree.query([x, y], k=min(24, len(rg._edge_owner)))
    best = None
    for i in np.atleast_1d(idx):
        o = int(rg._edge_owner[i])
        if rg.cf_cls[o] != 0 or rg.highway[o] in set(rg.cf_cfg.get("offroad_highways", [])):
            continue
        name = _name(rg.edge_data(o))
        if not name.startswith("unnamed"):
            best = name
            break
    return best


def _carfree_notes(rg: RoutingGraph, route: Route, ea, start, cc: dict) -> list[dict]:
    out = []
    min_m = float(cc.get("min_length_m", 160))
    runs = [
        t for t in route.extra.get("trails") or [] if float(t["to_m"]) - float(t["from_m"]) >= min_m
    ]
    # u-turns on a car-free edge anywhere in the route (an applied out-and-back): the
    # turnaround hint goes to the nearest run, even when the turn is on a short end piece
    # that is not part of a listed run
    near_m = float(cc.get("turnaround_within_m", 200))
    turn_run: set[int] = set()
    for k in range(len(ea) - 1):
        if int(rg.reverse[ea[k]]) != int(ea[k + 1]) or rg.cf_cls[ea[k]] < 1:
            continue
        p = float(start[k + 1])
        best, best_d = None, near_m
        for ri, t in enumerate(runs):
            d = max(float(t["from_m"]) - p, p - float(t["to_m"]), 0.0)
            if d <= best_d:
                best, best_d = ri, d
        if best is not None:
            turn_run.add(best)
    for ri, t in enumerate(runs):
        a, b = float(t["from_m"]), float(t["to_m"])
        name = t.get("name") or cc.get("unnamed", "car-free path")
        bits = [cc.get("run", "{trail}: {label}, no cars").format(trail=name, label=t["label"])]
        inside = (start >= a - 0.5) & (start < b - 0.5)
        idx = np.nonzero(inside)[0]
        if t.get("unverified"):
            tpl = cc.get("unverified", "{mi} mi with bike access not confirmed")
            bits.append(tpl.format(mi=f"{float(t.get('unverified_mi') or 0.0):.1f}"))
        if t.get("sidepath") and len(idx):
            road = _beside_road(rg, int(ea[idx[len(idx) // 2]])) or "the road"
            bits.append(cc.get("sidepath", "path beside {road}").format(road=road))
        if ri in turn_run:
            bits.append(cc.get("turnaround", "turn around at the end"))
        k = int(idx[len(idx) // 2]) if len(idx) else 0
        c = rg.edge_data(int(ea[k]))["geometry"].coords
        n = _note("carfree", a, b, "; ".join(bits), "info", c[len(c) // 2])
        n["cls"] = t["cls"]
        out.append(n)
    return out


def _climbs(rg, route: Route, ea, start, end, cc: dict) -> list[dict]:
    prof = np.asarray(route.profile, dtype=float)
    if len(prof) < 3:
        return []
    d, z = prof[:, 0], prof[:, 1]
    # moving average over +-smooth_m/2 along the route (profile points are irregular)
    half = float(cc.get("smooth_m", 60)) / 2
    cs = np.r_[0.0, np.cumsum(z)]
    lo = np.searchsorted(d, d - half, side="left")
    hi = np.searchsorted(d, d + half, side="right")
    zs = (cs[hi] - cs[lo]) / np.maximum(hi - lo, 1)
    drop = float(cc.get("end_drop_m", 6))
    found: list[tuple[int, int]] = []
    s = t = 0  # index of the climb's foot and of its top so far
    for k in range(1, len(zs)):
        if zs[k] > zs[t]:
            t = k
        if zs[t] - zs[k] >= drop:
            if t > s:
                found.append((s, t))
            s = t = k
        elif zs[k] <= zs[s]:
            s = t = k
    if t > s:
        found.append((s, t))
    climbs = []
    for s, t in found:
        gain = float(zs[t] - zs[s])
        run = float(d[t] - d[s])
        if run <= 0 or gain < float(cc.get("min_gain_m", 15)):
            continue
        avg = gain / run
        if avg < float(cc.get("min_avg_grade", 0.03)):
            continue
        inside = (end > d[s]) & (start < d[t])
        steep = float(rg.max_grade[ea[inside]].max()) if inside.any() else avg
        climbs.append(
            {"s": s, "t": t, "gain": gain, "run": run, "avg": avg, "max": max(steep, avg)}
        )
    climbs = sorted(climbs, key=lambda c: -c["gain"])[: int(cc.get("max_notes", 3))]
    if not climbs:
        return []
    steepest = max(climbs, key=lambda c: c["avg"])
    sev = cc.get("severity", {})
    out = []
    for c in climbs:
        label = "steepest climb" if c is steepest and len(climbs) > 1 else "climb"
        if len(climbs) == 1:
            label = "main climb"
        text = (
            f"{label}, {_mi(c['run'])} mi at {c['avg'] * 100:.0f}% avg "
            f"(max {c['max'] * 100:.0f}%), +{c['gain'] * 3.28084:.0f} ft"
        )
        severity = (
            "high"
            if c["avg"] >= float(sev.get("high", 0.09))
            else "medium"
            if c["avg"] >= float(sev.get("medium", 0.06))
            else "info"
        )
        k = (c["s"] + c["t"]) // 2
        ll = route.geometry[k] if k < len(route.geometry) else None
        out.append(_note("climb", float(d[c["s"]]), float(d[c["t"]]), text, severity, ll))
    return out


def _gap_notes(rg: RoutingGraph, match: dict | None) -> list[dict]:
    if not match:
        return []
    radius = rg.G.graph.get("radius_miles", rg.settings.radius_miles)
    out = []
    for g in match.get("gaps", []):
        if g.get("dropout"):  # no GPS points in between: only the straight jump is known
            text = (
                f"the track jumps {_mi(g['length_m'])} mi with no GPS points (a recording "
                "gap); not included in these stats"
            )
            out.append(_note("gap", g["at_m"], g["at_m"], text, "medium"))
            continue
        where = (
            f"outside the {radius:g}-mile map area"
            if g.get("outside")
            else "on paths or roads that are not in the map"
        )
        lead = {"start": "the track starts", "end": "the track ends", "all": "the track is"}.get(
            g.get("where"), "the track leaves the mapped roads"
        )
        if g.get("where") in ("start", "end"):
            text = f"{lead} with {_mi(g['length_m'])} mi {where}; not included in these stats"
        else:
            text = f"{lead} for {_mi(g['length_m'])} mi ({where}); not included in these stats"
        out.append(_note("gap", g["at_m"], g["at_m"], text, "medium"))
    return out


def _summary(
    route: Route,
    cfg: dict,
    n_busy: int,
    busy_m: float,
    banned_m: float,
    n_cross: int,
    match: dict | None,
    closed_m: float = 0.0,
) -> str:
    m = route.miles_by_lts
    total = sum(m.values()) or 1.0
    quiet = (m.get(1, 0.0) + m.get(2, 0.0)) / total
    lead = "Route"
    pct = round(quiet * 100)  # the label agrees with the percentage shown next to it
    for thr, label in cfg.get("summary", {}).get("quiet_labels", [[0, "Route"]]):
        if pct >= round(float(thr) * 100):
            lead = label
            break
    parts = [f"{quiet * 100:.0f}% LTS 1–2"]
    if banned_m > 0:
        parts.append(f"uses {_mi(banned_m)} mi of banned road")
    if closed_m > 0:
        parts.append(f"uses {_mi(closed_m)} mi of trail closed to bikes")
    if n_busy == 0:
        parts.append("no busy stretches")
    elif n_busy == 1:
        parts.append(f"one busy stretch of {_mi(busy_m)} mi")
    else:
        parts.append(
            f"{_count(n_busy, 'busy stretch', 'busy stretches')} totalling {_mi(busy_m)} mi"
        )
    parts.append(_count(n_cross, "major crossing", "major crossings"))
    parts.append(f"{route.gain_m * 3.28084:.0f} ft of climbing")
    if route.unpaved_miles >= 0.05:
        parts.append(f"{route.unpaved_miles:.1f} mi unpaved")
    if match:
        q = float(match.get("quality", 1.0))
        warn = float(cfg.get("summary", {}).get("match_warn", 0.9))
        if q < warn or match.get("gaps"):
            parts.append(
                f"{q * 100:.0f}% of the track matched ({match.get('matched_mi', 0):.1f} of "
                f"{match.get('track_mi', 0):.1f} mi)"
            )
    return f"{lead}: " + "; ".join(parts)
