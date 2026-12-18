"""
Nearby-query benchmark: PostGIS GiST (ST_DWithin) vs the H3 candidate path, dense vs sparse.

    docker compose exec bench_api python /bench/nearby_latency.py centers
    docker compose exec bench_api python /bench/nearby_latency.py run

`centers` picks query centers from the loaded places and writes
bench/results/nearby_centers.json (k6 reads the same file). It samples 4,000 places in a
fixed order (md5 of the slug, which is derived from the OSM id, so it does not depend on
row ids), counts each one's neighbours within 1 km, and keeps the top decile as "dense"
and the bottom decile as "sparse" (200 of each).

`run` measures, for every strategy x area x radius, exactly the database work near/ does:
the paginator's COUNT and page 1 (20 rows, with the tags prefetch), through the same
_spatial_queryset the view calls. No HTTP, auth or serialization; k6 covers those.
  - each strategy runs on its own Postgres backend, and both backends are new for every
    area x radius: a backend's earlier queries change how much planning costs (see
    gist_planning.py), so one strategy must not run in a state the other one created;
  - warm-up: one unmeasured pass over all centers;
  - measured: one pass; for each center gist and h3 run back to back, alternating which
    goes first, so neither strategy gets systematically warmer buffers;
  - every center's result count and page-1 ids must match between the strategies;
  - EXPLAIN (ANALYZE, BUFFERS) of the captured COUNT and page SQL for every center:
    execution time, shared buffers hit/read, index used. The plan of the median center
    is saved under bench/results/explain/.
There is no application cache on near/; Postgres buffers are warm after the warm-up.
"""
import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import RESULTS, percentile, postgres_info, setup_django, summarize, write_result  # noqa: E402

setup_django()

from django.contrib.gis.geos import Point  # noqa: E402
from django.db import connection, connections  # noqa: E402
from django.http import QueryDict  # noqa: E402

from apps.places.models import Place  # noqa: E402
from apps.places.views import _spatial_queryset, h3_cover  # noqa: E402

CENTERS = RESULTS / "nearby_centers.json"
EXPLAIN_DIR = RESULTS / "explain"
SAMPLE, PER_AREA, DENSITY_RADIUS_M = 4000, 200, 1000
RADII = (500, 1000, 5000, 25000)
STRATEGIES = ("gist", "h3")
PAGE_SIZE = 20
NO_PARAMS = QueryDict("")
# A second alias to the same database, so each strategy gets its own backend.
connections.settings["h3"] = dict(connections.settings["default"])
ALIAS = {"gist": "default", "h3": "h3"}


def make_centers():
    with connection.cursor() as cur:
        cur.execute(
            "SELECT p.slug, ST_Y(p.location::geometry), ST_X(p.location::geometry), "
            "  (SELECT count(*) FROM places n WHERE n.is_active "
            "     AND ST_DWithin(n.location, p.location, %s)) - 1 "
            "FROM (SELECT slug, location FROM places WHERE is_active ORDER BY md5(slug) LIMIT %s) p",
            [DENSITY_RADIUS_M, SAMPLE])
        rows = cur.fetchall()  # md5(slug) order
    md5_order = {r[0]: i for i, r in enumerate(rows)}
    by_density = sorted(rows, key=lambda r: (r[3], md5_order[r[0]]))
    decile = len(rows) // 10
    sparse_pool, dense_pool = by_density[:decile], by_density[-decile:]

    def pick(pool):  # back to md5 order inside the decile, then the first PER_AREA
        return sorted(pool, key=lambda r: md5_order[r[0]])[:PER_AREA]
    counts = [r[3] for r in by_density]
    out = {
        "method": f"{SAMPLE} places in md5(slug) order; neighbours within {DENSITY_RADIUS_M} m; "
                  f"dense = top decile, sparse = bottom decile; first {PER_AREA} of each",
        "total_active_places": Place.objects.filter(is_active=True).count(),
        "neighbours_within_1km": {"p10": percentile(counts, 10), "p50": percentile(counts, 50),
                                  "p90": percentile(counts, 90), "max": max(counts)},
        "areas": {
            area: [{"slug": s, "lat": round(lat, 7), "lng": round(lng, 7), "neighbours_1km": n} for s, lat, lng, n in pick(pool)]
            for area, pool in (("dense", dense_pool), ("sparse", sparse_pool))
        },
    }
    for area in ("dense", "sparse"):
        n = [c["neighbours_1km"] for c in out["areas"][area]]
        out[f"{area}_neighbours_1km"] = {"min": min(n), "p50": percentile(n, 50), "max": max(n)}
    CENTERS.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps({k: v for k, v in out.items() if k != "areas"}, indent=1))


def queryset(point, radius, strategy):
    return _spatial_queryset(point, radius, NO_PARAMS, strategy=strategy).using(ALIAS[strategy])


def run_once(point, radius, strategy):
    """What near/ asks of the database: COUNT, then page 1 with the tags prefetch."""
    qs = queryset(point, radius, strategy)
    count = qs.count()
    page = list(qs[:PAGE_SIZE])
    return count, [p.pk for p in page]


def captured_sql(evaluate, alias="default"):
    """(sql, params) of every query Django sends while evaluate() runs."""
    captured = []

    def wrapper(execute, sql, params, many, context):
        captured.append((sql, params))
        return execute(sql, params, many, context)

    with connections[alias].execute_wrapper(wrapper):
        evaluate()
    return captured


def explain(sql, params, alias="default"):
    with connections[alias].cursor() as cur:
        cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
        plan = cur.fetchone()[0]
        plan = plan[0] if isinstance(plan, list) else json.loads(plan)[0]
    return plan


def plan_text(sql, params, alias="default"):
    with connections[alias].cursor() as cur:
        cur.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params)
        return "\n".join(r[0] for r in cur.fetchall())


def index_names(node, acc):
    if node.get("Index Name"):
        acc.add(node["Index Name"])
    for child in node.get("Plans", []):
        index_names(child, acc)
    return acc


def run():
    centers = json.loads(CENTERS.read_text())
    EXPLAIN_DIR.mkdir(parents=True, exist_ok=True)
    cells = []
    mismatches = []
    for area in ("dense", "sparse"):
        points = [Point(c["lng"], c["lat"], srid=4326) for c in centers["areas"][area]]
        for radius in RADII:
            for alias in ALIAS.values():
                connections[alias].close()
            for point in points:  # warm-up
                for strategy in STRATEGIES:
                    run_once(point, radius, strategy)
            times = {s: [] for s in STRATEGIES}
            counts = []
            for i, point in enumerate(points):
                order = STRATEGIES if i % 2 == 0 else STRATEGIES[::-1]
                got = {}
                for strategy in order:
                    started = time.perf_counter()
                    got[strategy] = run_once(point, radius, strategy)
                    times[strategy].append((time.perf_counter() - started) * 1000)
                if got["gist"] != got["h3"]:
                    mismatches.append({"area": area, "radius": radius, "center": i,
                                       "gist_count": got["gist"][0], "h3_count": got["h3"][0]})
                counts.append(got["gist"][0])
            for strategy in STRATEGIES:
                plans = {"count": [], "page": []}
                alias = ALIAS[strategy]
                for point in points:
                    qs = queryset(point, radius, strategy)
                    count_q = captured_sql(qs.count, alias)[0]
                    page_q = captured_sql(lambda: list(qs[:PAGE_SIZE]), alias)[0]  # [1] is the tags prefetch
                    for kind, (sql, params) in (("count", count_q), ("page", page_q)):
                        p = explain(sql, params, alias)
                        plans[kind].append({
                            "sql": sql, "params": params, "exec_ms": p["Execution Time"], "plan_ms": p["Planning Time"],
                            "hit": p["Plan"].get("Shared Hit Blocks", 0), "read": p["Plan"].get("Shared Read Blocks", 0),
                            "indexes": sorted(index_names(p["Plan"], set())),
                        })
                explain_summary = {}
                for kind, rows in plans.items():
                    by_exec = sorted(rows, key=lambda r: r["exec_ms"])
                    median = by_exec[len(by_exec) // 2]
                    name = f"{strategy}_{area}_{radius}m_{kind}.txt"
                    readable = connection.ops.compose_sql(median["sql"], median["params"])
                    (EXPLAIN_DIR / name).write_text(
                        f"-- {strategy}, {area}, radius {radius} m, {kind} query; the center with the median "
                        f"execution time of {len(rows)}\n{readable}\n\n{plan_text(median['sql'], median['params'], alias)}\n")
                    explain_summary[kind] = {
                        "exec_ms": summarize([r["exec_ms"] for r in rows]),
                        "planning_ms_p50": round(percentile([r["plan_ms"] for r in rows], 50), 3),
                        "shared_hit_blocks_mean": round(sum(r["hit"] for r in rows) / len(rows), 1),
                        "shared_read_blocks_mean": round(sum(r["read"] for r in rows) / len(rows), 1),
                        "indexes_used": dict(Counter(i for r in rows for i in r["indexes"])),
                        "median_plan": f"bench/results/explain/{name}",
                    }
                column, cover = h3_cover(points[0], radius) if strategy == "h3" else (None, [])
                cell = {
                    "area": area, "radius_m": radius, "strategy": strategy,
                    "results_per_query": {"min": min(counts), "p50": percentile(counts, 50), "max": max(counts)},
                    "db_ms": summarize(times[strategy]),
                    "explain": explain_summary,
                }
                if strategy == "h3":
                    cell["h3_cover"] = {"column": column, "cells": len(cover)}
                cells.append(cell)
                print(json.dumps({k: cell[k] for k in ("area", "radius_m", "strategy")}
                                 | {"results_p50": cell["results_per_query"]["p50"], "db_ms": cell["db_ms"],
                                    "page_exec_p50": explain_summary["page"]["exec_ms"]["p50"],
                                    "count_exec_p50": explain_summary["count"]["exec_ms"]["p50"]}))
    path = write_result("nearby_latency", {
        "postgres": postgres_info(),
        "dataset": {"active_places": centers["total_active_places"], "centers_file": "bench/results/nearby_centers.json",
                    "centers_per_area": PER_AREA},
        "method": "in-process: _spatial_queryset COUNT + page 1 (20 rows, tags prefetch); one backend per "
                  "strategy, new for every area x radius; warm-up pass, then one measured pass with strategies "
                  "interleaved per center; no application cache",
        "mismatches": mismatches,
        "cells": cells,
    })
    print(f"mismatches: {len(mismatches)}; wrote {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=["centers", "run"])
    {"centers": make_centers, "run": run}[parser.parse_args().step]()
