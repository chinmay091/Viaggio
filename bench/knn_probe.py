"""
Experiments tried for near/ and not kept (BENCHMARKS.md, section 4): execution time only.

    docker compose exec bench_api python /bench/knn_probe.py

For the first 20 dense and 20 sparse centers at 1 km and 25 km, EXPLAIN ANALYZE execution
time (no planning) of near/'s page-1 query written four ways, and of its COUNT two ways:
  page_spheroid   what near/ runs: ST_DWithin (WGS84 spheroid), ORDER BY ST_Distance, id
  page_sphere     distances on the sphere: ST_DWithin(..., false), ORDER BY location <-> point, id
  page_knn_forced page_sphere with ORDER BY location <-> point only, and bitmap scans and sorts
                  disabled for the query, so Postgres must walk the GiST index in distance order
  count_exact     what near/ runs
  count_capped    SELECT count(*) FROM (... LIMIT 1001): a count that stops at 1,001
Each query runs 3 times per center in one backend; the median of the 3 is kept. JIT is off,
as for the app's own connections. Before that, page_knn_forced runs 4 times for the first dense
center at 25 km in a new backend, to show what the first KNN query in a backend costs.
"""
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import RESULTS, postgres_info, setup_django, summarize, write_result  # noqa: E402

setup_django()

from django.db import connection, transaction  # noqa: E402

N, REPEATS, RADII = 20, 3, (1000, 25000)
G = "%(p)s::geography"
QUERIES = {
    "page_spheroid": f"SELECT id, ST_Distance(location, {G}, true) FROM places WHERE is_active "
                     f"AND ST_DWithin(location, {G}, %(r)s) ORDER BY 2, id LIMIT 20",
    "page_sphere": f"SELECT id, location <-> {G} FROM places WHERE is_active "
                   f"AND ST_DWithin(location, {G}, %(r)s, false) ORDER BY 2, id LIMIT 20",
    "page_knn_forced": f"SELECT id, location <-> {G} FROM places WHERE is_active "
                       f"AND ST_DWithin(location, {G}, %(r)s, false) ORDER BY location <-> {G} LIMIT 20",
    "count_exact": f"SELECT count(*) FROM places WHERE is_active AND ST_DWithin(location, {G}, %(r)s)",
    "count_capped": f"SELECT count(*) FROM (SELECT 1 FROM places WHERE is_active "
                    f"AND ST_DWithin(location, {G}, %(r)s) LIMIT 1001) s",
}


def exec_ms(sql, params, forced):
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("SET LOCAL jit = off")
        if forced:
            cur.execute("SET LOCAL enable_bitmapscan = off")
            cur.execute("SET LOCAL enable_sort = off")
        cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
        plan = cur.fetchone()[0]
    plan = plan[0] if isinstance(plan, list) else json.loads(plan)[0]
    return plan["Execution Time"], plan["Plan"]


def main():
    centers = json.loads((RESULTS / "nearby_centers.json").read_text())["areas"]
    connection.close()
    with connection.cursor() as cur:
        c = centers["dense"][0]
        cur.execute("SELECT ST_AsHexEWKB(ST_SetSRID(ST_MakePoint(%s, %s), 4326))", [c["lng"], c["lat"]])
        point = cur.fetchone()[0]
    new_backend_knn = [round(exec_ms(QUERIES["page_knn_forced"], {"p": point, "r": 25000}, True)[0], 2) for _ in range(4)]
    print("page_knn_forced, dense center 0, 25 km, 4 runs in a new backend (ms):", new_backend_knn)
    cells = []
    for area in ("dense", "sparse"):
        for radius in RADII:
            cell = {"area": area, "radius_m": radius}
            for name, sql in QUERIES.items():
                times, node_types = [], set()
                for c in centers[area][:N]:
                    with connection.cursor() as cur:
                        cur.execute("SELECT ST_AsHexEWKB(ST_SetSRID(ST_MakePoint(%s, %s), 4326))", [c["lng"], c["lat"]])
                        point = cur.fetchone()[0]
                    runs = []
                    for _ in range(REPEATS):
                        ms, top = exec_ms(sql, {"p": point, "r": radius}, forced=(name == "page_knn_forced"))
                        runs.append(ms)
                    times.append(statistics.median(runs))
                    node = top
                    while node.get("Plans"):
                        node = node["Plans"][0]
                    node_types.add(node["Node Type"])
                cell[name] = {"exec_ms": summarize(times), "leaf_scan": sorted(node_types)}
            cells.append(cell)
            print(json.dumps({k: (v["exec_ms"]["p50"] if isinstance(v, dict) else v) for k, v in cell.items()}))
    path = write_result("knn_probe", {"postgres": postgres_info(), "centers_per_area": N,
                                      "repeats": REPEATS, "queries": QUERIES,
                                      "knn_forced_new_backend_runs_ms": new_backend_knn, "cells": cells})
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
