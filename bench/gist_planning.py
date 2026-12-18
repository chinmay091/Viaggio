"""
How much of a near/ GiST query's planning time depends on the backend's earlier work.

    docker compose exec bench_api python /bench/gist_planning.py

For the first 50 dense centers at 1 km, the planning time Postgres reports for near/'s
page query (EXPLAIN ANALYZE), in three states:
  1. a new backend;
  2. the same backend after one unrelated large allocation, SELECT length(repeat('x', 4000000));
  3. a new backend again.
If state 2 plans much faster than 1 and 3, the cost is in the backend's memory allocator,
not in the query: glibc serves allocations above its mmap threshold (128 KB to start) with
mmap/munmap, and raises that threshold after a large mmapped block is freed. This script
shows the effect; it does not prove which allocation inside the planner is responsible.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import RESULTS, postgres_info, setup_django, summarize, write_result  # noqa: E402

setup_django()

from django.contrib.gis.geos import Point  # noqa: E402
from django.db import connection  # noqa: E402
from django.http import QueryDict  # noqa: E402

from apps.places.views import _spatial_queryset  # noqa: E402

N, RADIUS_M = 50, 1000


def planning_ms(centers) -> list:
    out = []
    for c in centers:
        qs = _spatial_queryset(Point(c["lng"], c["lat"], srid=4326), RADIUS_M, QueryDict(""), strategy="gist")
        captured = []
        with connection.execute_wrapper(lambda ex, sql, params, many, ctx: captured.append((sql, params)) or ex(sql, params, many, ctx)):
            list(qs[:20])
        sql, params = captured[0]
        with connection.cursor() as cur:
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
            plan = cur.fetchone()[0]
        plan = plan[0] if isinstance(plan, list) else json.loads(plan)[0]
        out.append(plan["Planning Time"])
    return out


def main():
    centers = json.loads((RESULTS / "nearby_centers.json").read_text())["areas"]["dense"][:N]
    states = {}
    connection.close()
    states["1_new_backend"] = summarize(planning_ms(centers))
    with connection.cursor() as cur:
        cur.execute("SELECT length(repeat('x', 4000000))")
    states["2_same_backend_after_4MB_allocation"] = summarize(planning_ms(centers))
    connection.close()
    states["3_new_backend_again"] = summarize(planning_ms(centers))
    for name, s in states.items():
        print(f"{name:40s} planning p50 {s['p50']:.3f} ms  p95 {s['p95']:.3f} ms")
    path = write_result("gist_planning", {
        "postgres": postgres_info(), "query": f"near/ page query, gist, {RADIUS_M} m, first {N} dense centers",
        "planning_ms": states,
    })
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
