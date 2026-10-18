"""Command line: build, layers, carfree, stats, loops, route, import, library, explain, serve."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from functools import lru_cache
from pathlib import Path

from .config import MILE_M, load_lts_rules, load_settings, load_user_prefs
from .graph import Prefs, RoutingGraph

log = logging.getLogger("quietloops")


@lru_cache(maxsize=1)
def routing_graph() -> RoutingGraph:
    from .ingest import load_graph

    settings = load_settings()
    if not settings.graph_path.exists():
        sys.exit("No graph yet: run `quietloops build` (make build) first.")
    t0 = time.time()
    G = load_graph(settings)
    rg = RoutingGraph(
        G, settings, load_lts_rules(settings.root), layers_path=settings.layers_geojson_path
    )
    log.info(
        "graph loaded: %d nodes, %d routable edges (%.1fs)",
        len(rg.node_ids),
        rg.n_edges,
        time.time() - t0,
    )
    return rg


def cmd_build(args: argparse.Namespace) -> None:
    from . import ingest

    settings = load_settings()
    t0 = time.time()
    G = ingest.build(settings, radius_miles=args.radius)
    ingest.save_graph(G, settings)
    ingest.export_stress_geojson(G, settings)
    print(
        f"built graph: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges "
        f"in {time.time() - t0:.0f}s -> {settings.graph_path}"
    )
    print(f"ban matches: {G.graph['ban_counts']}; elevation: {G.graph['elevation_source']}")
    cmd_stats(args)
    # browse layers are optional: a failure here is logged and never fails the build
    try:
        _build_layers(settings, refresh=False)
    except Exception as e:  # noqa: BLE001
        log.warning("trail/route layers not built: %s", e)
    _write_carfree(settings)


def _build_layers(settings, refresh: bool) -> None:
    from .layers import build_layers

    t0 = time.time()
    res = build_layers(settings, refresh=refresh)
    print(f"trail/route layers -> {res['path']} ({time.time() - t0:.0f}s)")
    for sid, m in res["sources"].items():
        status = "" if m["status"] == "ok" else f"  [{m['status']}]"
        print(
            f"  {sid:12s} {m['kind'] or '':16s} in area {m['raw']:5d}  kept {m['kept']:5d}  "
            f"dropped as duplicates {m['dropped']:5d}{status}"
        )


def _write_carfree(settings) -> None:
    """Classify the graph's edges car-free / closed / woods now (data/derived/carfree.json),
    so the first route request does not pay the few seconds."""
    from .carfree import classify_cached, load_carfree_config
    from .ingest import load_graph

    if not settings.graph_path.exists():
        return
    t0 = time.time()
    res = classify_cached(
        load_graph(settings),
        settings,
        load_carfree_config(settings.root),
        settings.layers_geojson_path,
    )
    print(f"car-free classification: {len(res)} edges ({time.time() - t0:.0f}s)")


def cmd_layers(args: argparse.Namespace) -> None:
    settings = load_settings()
    _build_layers(settings, refresh=args.refresh)
    _write_carfree(settings)


def cmd_carfree(_args: argparse.Namespace) -> None:
    from .carfree import report

    print(report(routing_graph()))


def cmd_stats(_args: argparse.Namespace) -> None:
    rg = routing_graph()
    G = rg.G
    print(
        f"radius {G.graph.get('radius_miles')} mi, built {G.graph.get('built_at')}, "
        f"elevation {G.graph.get('elevation_source')}"
    )
    print(
        f"nodes: {len(rg.node_ids)}  routable directed edges: {rg.n_edges}  "
        f"home node: {rg.home_node}"
    )
    miles = rg.stats_by_lts()
    counts = {c: int((rg.lts == c).sum()) for c in (1, 2, 3, 4)}
    print("edges by LTS class (routable, undirected miles):")
    for c in (1, 2, 3, 4):
        print(f"  LTS {c}: {counts[c]:6d} directed edges  {miles[c]:8.1f} mi")
    banned = rg.banned.sum()
    print(
        f"banned edges: {banned} ({rg.length[rg.banned].sum() / MILE_M:.1f} directed mi); "
        f"per ban: {G.graph.get('ban_counts')}"
    )


def _prefs(args: argparse.Namespace) -> Prefs:
    p = Prefs.from_dict(
        {
            "hill_tolerance": getattr(args, "hills", 0.5),
            "stress_cap": getattr(args, "cap", 4),
            "carfree": getattr(args, "carfree", 0.0),
        },
        load_user_prefs(),
    )
    return p


def print_candidates(cands: list[dict]) -> None:
    for c in cands:
        m = c["miles_by_lts"]
        viol = (
            "none"
            if not c["violations"]
            else "; ".join(f"{v['road']} {v['miles']} mi" for v in c["violations"])
        )
        print(f"#{c['rank']}  {c['name']}  score {c['score']}")
        print(
            f"     distance {c['distance_mi']:.2f} mi   gain {c['gain_ft']} ft   "
            f"max grade {c['max_grade_pct']}%   turns {c['turn_count']}   "
            f"crossings {c['crossings']}"
        )
        print(
            f"     miles by LTS: 1={m['1']}  2={m['2']}  3={m['3']}  4={m['4']}   "
            f"repeated {c['repeated_fraction'] * 100:.0f}%"
        )
        print(f"     banned-road violations: {viol}")
        if "carfree_miles" in c:
            opts = (c.get("trail_options") or {}).get("options") or []
            print(
                f"     car-free {c['carfree_miles']:.2f} mi "
                f"(closed {c.get('closed_miles', 0):.2f}, "
                f"woods {c.get('excluded_trail_miles', 0):.2f})   trail options {len(opts)}"
            )
            for o in opts:
                print(f"       option: {o['text']}")
        print(f"     why: {'; '.join(c['reasons'])}")
        if c.get("explain"):
            print(f"     expect: {c['explain']['summary']}")


def cmd_loops(args: argparse.Namespace) -> None:
    from .gpx import write_gpx
    from .loops import LoopRequest, generate

    rg = routing_graph()
    req = LoopRequest(
        distance_mi=args.distance,
        hill_tolerance=args.hills,
        stress_cap=args.cap,
        mode="out_and_back" if args.out_and_back else "loop",
        bearing=args.bearing,
        n=args.n,
    )
    t0 = time.time()
    cands = generate(rg, req, _prefs(args))
    dt = time.time() - t0
    print(
        f"{len(cands)} candidates for {args.distance} mi {req.mode} from "
        f"{rg.settings.home_name} ({dt:.1f}s)"
    )
    print_candidates(cands)
    if args.gpx:
        out = Path(args.gpx)
        for c in cands:
            print("wrote", write_gpx(c, out))
    if args.json:
        Path(args.json).write_text(json.dumps(cands, indent=1), encoding="utf-8")


def cmd_route(args: argparse.Namespace) -> None:
    from .gpx import write_gpx
    from .routing import route_points

    rg = routing_graph()
    pts = []
    for s in args.points:
        lat, lon = s.split(",")
        pts.append((float(lat), float(lon)))
    r = route_points(rg, pts, _prefs(args))
    if r is None:
        sys.exit("no route")
    d = r.to_dict()
    print(
        f"{d['distance_mi']} mi, {d['gain_ft']} ft gain, miles by LTS {d['miles_by_lts']}, "
        f"violations: {d['violations'] or 'none'}"
    )
    for t in d["turns"]:
        print(f"  {t['at_mi']:6.2f} mi  {t['type']:12s} {t['name']}  ({t['distance_mi']} mi)")
    if args.gpx:
        print("wrote", write_gpx(d, Path(args.gpx), "route"))


def cmd_import(args: argparse.Namespace) -> None:
    """Files, folders and Strava archives into data/library (no size cap here)."""
    from .library import Library

    lib = Library(load_settings())
    for raw in args.paths:
        path = Path(raw).expanduser()
        if not path.exists():
            print(f"{path}: not found")
            continue
        t0 = time.time()
        report = lib.import_path(path, args.kind)
        print(f"{path}: {report.summary()} ({time.time() - t0:.1f}s)")
        for e in report.imported[:20]:
            print(
                f"  + {e['id']}  {e['date'] or '':10s}  {e['length_m'] / MILE_M:6.1f} mi  "
                f"{e['kind']:11s} {e['name']}"
            )
        if len(report.imported) > 20:
            print(f"  ... and {len(report.imported) - 20} more")
        for s in report.skipped[: args.show_skipped]:
            print(f"  - skipped {s['name']}: {s['reason']}")


def cmd_library(_args: argparse.Namespace) -> None:
    from .library import Library

    lib = Library(load_settings())
    rows = lib.entries()
    print(f"{len(rows)} routes in {lib.dir}")
    for e in rows:
        print(
            f"  {e['id']}  {e['date'] or '':10s}  {e['length_m'] / MILE_M:6.1f} mi  "
            f"{e['kind']:11s} {e['source']:6s} {e['name']}"
        )
    for b in lib.bookmarks():
        print(f"  {b['id']}  bookmark ({b['site']}): {b['url']}")


def cmd_explain(args: argparse.Namespace) -> None:
    """Map-match a library route and print the What to expect notes."""
    from .explain import explain_route
    from .library import Library
    from .matching import match_track

    lib = Library(load_settings())
    entry = lib.get(args.id)
    if entry is None:
        sys.exit(f"no library entry {args.id!r} (see `quietloops library`)")
    rg = routing_graph()
    prefs = _prefs(args)
    t0 = time.time()
    m = match_track(rg, entry["lines"], prefs, lib.cfg)
    if m.route is None:
        sys.exit("none of this track is on the mapped roads")
    md = m.to_dict()
    ex = explain_route(rg, m.route, prefs, match=md)
    print(
        f"{entry['name']}: track {md['track_mi']} mi, matched {md['matched_mi']} mi, "
        f"quality {md['quality'] * 100:.0f}% ({time.time() - t0:.1f}s)"
    )
    print(ex["summary"])
    for n in ex["notes"]:
        print(f"  {n['text']}")


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    uvicorn.run("quietloops.api:app", host=args.host, port=args.port, reload=False)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("pyrosm").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(prog="quietloops")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="rebuild graph + stress.geojson from cached data")
    b.add_argument("--radius", type=float, default=None, help="miles (default from settings)")
    b.set_defaults(func=cmd_build)

    ly = sub.add_parser("layers", help="rebuild trail/route browse layers only")
    ly.add_argument("--refresh", action="store_true", help="re-download every layer source")
    ly.set_defaults(func=cmd_layers)

    cf = sub.add_parser("carfree", help="car-free / closed / woods trail report")
    cf.set_defaults(func=cmd_carfree)

    s = sub.add_parser("stats", help="edge counts by LTS class")
    s.set_defaults(func=cmd_stats)

    lp = sub.add_parser("loops", help="ranked loop candidates from home")
    lp.add_argument("--distance", type=float, default=10.0)
    lp.add_argument("--hills", type=float, default=0.5, help="hill tolerance 0-1")
    lp.add_argument("--cap", type=int, default=4, help="stress cap (max LTS without extra penalty)")
    lp.add_argument("--bearing", type=float, default=None)
    lp.add_argument("--out-and-back", action="store_true")
    lp.add_argument("-n", type=int, default=5)
    lp.add_argument("--gpx", default=None, help="directory to write GPX files into")
    lp.add_argument("--json", default=None, help="write candidates JSON here")
    lp.add_argument(
        "--carfree",
        type=float,
        default=0.5,
        choices=[0.0, 0.5, 1.0],
        help="car-free path preference: 0 off, 0.5 prefer (default), 1 seek out",
    )
    lp.set_defaults(func=cmd_loops)

    rt = sub.add_parser("route", help="route through lat,lon points")
    rt.add_argument("points", nargs="+", help="lat,lon ...")
    rt.add_argument("--hills", type=float, default=0.5)
    rt.add_argument("--cap", type=int, default=4)
    rt.add_argument("--gpx", default=None)
    rt.set_defaults(func=cmd_route)

    im = sub.add_parser("import", help="import GPX/FIT/TCX/KML files, folders, Strava zips")
    im.add_argument("paths", nargs="+")
    im.add_argument("--kind", choices=["own_ride", "saved_route", "club_route"], default=None)
    im.add_argument("--show-skipped", type=int, default=10, help="list this many skipped files")
    im.set_defaults(func=cmd_import)

    li = sub.add_parser("library", help="list imported routes and bookmarks")
    li.set_defaults(func=cmd_library)

    ex = sub.add_parser("explain", help="match a library route and print What to expect")
    ex.add_argument("id")
    ex.add_argument("--hills", type=float, default=0.5)
    ex.add_argument("--cap", type=int, default=4)
    ex.set_defaults(func=cmd_explain)

    sv = sub.add_parser("serve", help="run the web app")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8000)
    sv.set_defaults(func=cmd_serve)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
