"""
Next-stop ranking latency on the loaded places, dense vs sparse.

    docker compose exec bench_api python /bench/next_stop_latency.py

Calls rank_next_stops, the function GET /recommendations/next/ runs, for the 200 dense and
200 sparse centers in bench/results/nearby_centers.json. No HTTP, auth or serialization;
k6 covers those (bench/k6/nearby.js with ENDPOINT=next).
  - radius 2,000 m (a new user's walking distance), top 10, no user preferences;
  - a fixed clock, so opening hours and weather give the same answer on every run:
    Saturday 19 Dec 2026 at 13:00 and at 21:00 IST;
  - a new Postgres backend for every area x time, then one unmeasured warm-up pass over
    the centers and one measured pass;
  - per call: total time, and the part of it spent in the database (execute_wrapper),
    so the rest is Python: opening-hours checks, scoring and sorting.
There is no application cache; Postgres buffers are warm after the warm-up.
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import RESULTS, postgres_info, setup_django, summarize, write_result  # noqa: E402

setup_django()

from django.contrib.gis.geos import Point  # noqa: E402
from django.db import connection  # noqa: E402

from apps.recommendations.next_stop import rank_next_stops  # noqa: E402

RADIUS_M = 2000
TOP_N = 10
IST = ZoneInfo("Asia/Kolkata")
CLOCKS = {"13:00": datetime(2026, 12, 19, 13, 0, tzinfo=IST), "21:00": datetime(2026, 12, 19, 21, 0, tzinfo=IST)}

centers = json.loads((RESULTS / "nearby_centers.json").read_text())["areas"]


def timed_call(point, now):
    db_seconds = 0.0

    def wrapper(execute, sql, params, many, context):
        nonlocal db_seconds
        started = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            db_seconds += time.perf_counter() - started

    started = time.perf_counter()
    with connection.execute_wrapper(wrapper):
        result = rank_next_stops(None, point, RADIUS_M, top_n=TOP_N, now=now)
    total_ms = (time.perf_counter() - started) * 1000
    return total_ms, db_seconds * 1000, result


cells = []
for area, rows in centers.items():
    points = [Point(c["lng"], c["lat"], srid=4326) for c in rows]
    for label, now in CLOCKS.items():
        connection.close()
        for point in points:  # warm-up
            timed_call(point, now)
        total, db, considered, closed, returned, with_conditions = [], [], [], [], [], 0
        for point in points:
            total_ms, db_ms, result = timed_call(point, now)
            total.append(total_ms)
            db.append(db_ms)
            considered.append(result.considered)
            closed.append(result.left_out_closed)
            returned.append(len(result.results))
            with_conditions += result.conditions.known
        cell = {
            "area": area,
            "clock": label,
            "centers": len(points),
            "total_ms": summarize(total),
            "db_ms": summarize(db),
            "python_ms": summarize([t - d for t, d in zip(total, db)]),
            "considered": {"p50": median(considered), "max": max(considered)},
            "left_out_closed": {"p50": median(closed), "max": max(closed)},
            "results_returned": {"p50": median(returned), "min": min(returned)},
            "centers_with_weather_or_aqi": with_conditions,
        }
        cells.append(cell)
        t = cell["total_ms"]
        print(f"{area:6} {label}  total p50/p95/p99 {t['p50']}/{t['p95']}/{t['p99']} ms  "
              f"db p50 {cell['db_ms']['p50']}  python p50 {cell['python_ms']['p50']}  "
              f"considered p50 {cell['considered']['p50']}  closed p50 {cell['left_out_closed']['p50']}  "
              f"returned min {cell['results_returned']['min']}  with conditions {with_conditions}")

path = write_result("next_stop_latency", {
    "method": "rank_next_stops in-process; new backend per area x clock; one warm-up pass, one measured pass",
    "radius_m": RADIUS_M,
    "top_n": TOP_N,
    "clocks": {k: v.isoformat() for k, v in CLOCKS.items()},
    "postgres": postgres_info(),
    "cells": cells,
})
print(f"wrote {path}")
