"""
Ingestion benchmark: throughput of a first run, and what an identical second run writes.

    docker compose exec bench_api python /bench/ingestion.py places --fixture /bench/data/osm_pois.json
    docker compose exec bench_api python /bench/ingestion.py weather --city Mumbai
    docker compose exec bench_api python /bench/ingestion.py air_quality --city Mumbai

places: runs the real job path (run_ingestion_job, as `ingest_places --sync` does) twice
on the same extract. Run 1 is expected to start from an empty places table.

weather / air_quality: run 1 calls Open-Meteo live and records every response; run 2
replays those exact responses with the same clock (an identical second run); run 3 calls
the live API again straight away, where upstream values may legitimately have changed.

Besides the job's own counters, every run reads Postgres's per-table counters
(pg_stat_user_tables n_tup_ins / n_tup_upd / n_tup_del) before and after, so "nothing was
written" is checked by the database, not by the code under test.
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import postgres_info, setup_django, write_result  # noqa: E402

setup_django()

from django.db import connection  # noqa: E402
from django.utils import timezone  # noqa: E402

TABLES = {
    "places": ["places", "place_sources"],
    "weather": ["geo_weatherdata"],
    "air_quality": ["geo_airqualitydata"],
}


def table_counters(tables: list[str]) -> dict:
    # A backend flushes its table counters when it exits: close first so the numbers
    # include everything this process just wrote, then read them from a new backend.
    connection.close()
    time.sleep(1.5)
    with connection.cursor() as cur:
        cur.execute("SELECT pg_stat_clear_snapshot()")
        cur.execute(
            "SELECT relname, n_tup_ins, n_tup_upd, n_tup_del, n_live_tup FROM pg_stat_user_tables "
            "WHERE relname = ANY(%s)", [tables])
        return {r[0]: {"ins": r[1], "upd": r[2], "del": r[3], "live": r[4]} for r in cur.fetchall()}


def counter_delta(before: dict, after: dict) -> dict:
    return {t: {k: after[t][k] - before[t][k] for k in ("ins", "upd", "del")} | {"live": after[t]["live"]}
            for t in after}


# --- places -----------------------------------------------------------------------------

def bench_places(fixture: str, city: str) -> dict:
    from apps.ingestion.models import IngestionJob
    from apps.ingestion.providers.osm import load_elements
    from apps.ingestion.tasks import run_ingestion_job
    from apps.places.models import Place

    started = time.perf_counter()
    elements = load_elements(fixture)
    parse_s = time.perf_counter() - started
    existing = Place.objects.count()
    print(f"extract: {len(elements)} unique elements, parsed in {parse_s:.1f}s; places before run 1: {existing}")

    region = f"fixture:{fixture}" + (f"|city:{city}" if city else "")
    runs = []
    for n in (1, 2):
        before = table_counters(TABLES["places"])
        job = IngestionJob.objects.create(provider="OSM", job_type="full_import", region=region, status="pending")
        started = time.perf_counter()
        run_ingestion_job(str(job.pk))
        wall_s = time.perf_counter() - started
        job.refresh_from_db()
        delta = counter_delta(before, table_counters(TABLES["places"]))
        processed = job.created_records + job.updated_records + job.unchanged_records + job.skipped_records
        run = {
            "run": n, "status": job.status, "wall_s": round(wall_s, 2),
            "created": job.created_records, "updated": job.updated_records,
            "unchanged": job.unchanged_records, "skipped": job.skipped_records, "errors": job.error_count,
            "elements_per_s": round(processed / wall_s, 1),
            "created_per_s": round(job.created_records / wall_s, 1),
            "postgres_row_counters": delta,
        }
        runs.append(run)
        print(json.dumps(run))
    return {"fixture": fixture, "unique_elements": len(elements), "parse_s": round(parse_s, 2),
            "places_before_run1": existing, "runs": runs}


# --- weather / air quality ----------------------------------------------------------------

class RecordingSession:
    """Wraps the service's retrying session: times every request and keeps the responses."""

    def __init__(self, inner):
        self.inner, self.recorded, self.http_s, self.requests = inner, [], 0.0, 0

    def get(self, url, params=None, timeout=None):
        started = time.perf_counter()
        resp = self.inner.get(url, params=params, timeout=timeout)
        self.http_s += time.perf_counter() - started
        self.requests += 1
        self.recorded.append({"url": url, "params": params, "status": resp.status_code, "body": resp.content.decode()})
        return resp


class _Replayed:
    def __init__(self, rec):
        self.status_code, self._body = rec["status"], rec["body"]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"replayed HTTP {self.status_code}")

    def json(self):
        return json.loads(self._body)


class ReplaySession:
    """Returns the recorded responses for the same (url, params), in the recorded order."""

    def __init__(self, recorded):
        self.queue = {}
        for rec in recorded:
            self.queue.setdefault(self._key(rec["url"], rec["params"]), []).append(rec)
        self.http_s, self.requests = 0.0, 0

    @staticmethod
    def _key(url, params):
        return url + "?" + json.dumps(params, sort_keys=True)

    def get(self, url, params=None, timeout=None):
        self.requests += 1
        return _Replayed(self.queue[self._key(url, params)].pop(0))


def bench_geo(kind: str, city: str) -> dict:
    from apps.common.http import retrying_session
    from apps.geo import services
    from apps.geo.models import AirQualityData, WeatherData

    fetch = services.fetch_weather_for_city if kind == "weather" else services.fetch_air_quality_for_city
    model = WeatherData if kind == "weather" else AirQualityData
    cells = services.city_weather_cells(city)
    print(f"{kind}: {city} has {len(cells)} H3 res7 cells; rows before run 1: {model.objects.count()}")

    now = timezone.now()
    runs = []
    plan = [("live, recording", lambda: RecordingSession(retrying_session()), now),
            ("replay of run 1, same clock", None, now),
            ("live again", lambda: RecordingSession(retrying_session()), None)]
    recorded = None
    for n, (label, make_session, clock) in enumerate(plan, start=1):
        session = make_session() if make_session else ReplaySession(recorded)
        before = table_counters(TABLES[kind])
        started = time.perf_counter()
        result = fetch(city, now=clock, session=session)
        wall_s = time.perf_counter() - started
        delta = counter_delta(before, table_counters(TABLES[kind]))
        if n == 1:
            recorded = session.recorded
        written = result["inserted"] + result["updated"]
        run = {
            "run": n, "mode": label, "wall_s": round(wall_s, 2), "http_requests": session.requests,
            "http_s": round(session.http_s, 2), "db_and_mapping_s": round(wall_s - session.http_s, 2),
            **{k: result[k] for k in ("cells", "rows", "inserted", "updated", "unchanged", "pruned")},
            "rows_per_s_end_to_end": round(result["rows"] / wall_s, 1),
            "rows_written_per_s_excluding_http": round(written / (wall_s - session.http_s), 1) if written else None,
            "postgres_row_counters": delta,
        }
        runs.append(run)
        print(json.dumps(run))
    return {"city": city, "cells": len(cells), "runs": runs}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("job", choices=["places", "weather", "air_quality"])
    parser.add_argument("--fixture", default="/bench/data/osm_pois.json")
    parser.add_argument("--city", default="")
    args = parser.parse_args()
    if args.job == "places":
        result = bench_places(args.fixture, args.city)
    else:
        if not args.city:
            parser.error("--city is required for weather and air_quality")
        result = bench_geo(args.job, args.city)
    path = write_result(f"ingestion_{args.job}", {"job": args.job, "postgres": postgres_info(), **result})
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
