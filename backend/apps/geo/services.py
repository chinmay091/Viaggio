"""
Geo domain services: weather and air-quality ingestion, and city boundaries (P2-F4, P2-F5, P2-F6).
"""

from datetime import datetime, timedelta, timezone as dt_timezone
import math
from typing import Optional

import h3
import requests
from django.db import connection, transaction
from django.utils import timezone

from apps.common.http import retrying_session
from apps.geo.models import AirQualityData, City, WeatherData
from apps.places.models import Place

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
HTTP_TIMEOUT_S = 30
WEATHER_RETENTION_DAYS = 14
METRIC_UPDATE_FIELDS = [
    "temperature_c",
    "humidity_pct",
    "precipitation_probability",
    "precipitation_mm",
    "wind_speed_kmh",
    "weather_code",
]
# One row per (cell, hour, source). is_forecast is a value, not part of the key:
# it flips when the hour passes, and keying on it stored a second row per hour.
WEATHER_KEY = ("h3_index", "timestamp", "source")
WEATHER_VALUE_FIELDS = METRIC_UPDATE_FIELDS + ["is_forecast"]
UPSERT_CHUNK = 500


class PartialResponseError(ValueError):
    """The provider answered, but with fewer locations or hours than requested."""


def _locations(data: dict | list, batch: list, url: str) -> list[dict]:
    """Per-location payloads, in request order; refuses a response missing locations."""
    locations = data if isinstance(data, list) else [data]
    if len(locations) != len(batch):
        raise PartialResponseError(
            f"{url} returned {len(locations)} location(s) for {len(batch)} requested"
        )
    return locations


def _upsert(model, rows: list[dict], key: tuple[str, ...], values: list[str]) -> tuple[int, int]:
    """
    INSERT .. ON CONFLICT (key) DO UPDATE .. WHERE the values differ.

    Returns (inserted, updated). A row whose values are identical is not
    rewritten (no new tuple version), so an identical re-run writes nothing.
    Rows are sorted by key so two overlapping runs lock rows in the same order.
    """
    table = model._meta.db_table
    columns = list(key) + values + ["fetched_at"]
    now = timezone.now()
    rows = sorted(rows, key=lambda r: tuple(r[k] for k in key))
    set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in values + ["fetched_at"])
    changed = "({}) IS DISTINCT FROM ({})".format(
        ", ".join(f"t.{c}" for c in values), ", ".join(f"EXCLUDED.{c}" for c in values)
    )
    row_sql = "(" + ", ".join(["%s"] * len(columns)) + ")"
    inserted = updated = 0
    with connection.cursor() as cursor:
        for start in range(0, len(rows), UPSERT_CHUNK):
            chunk = rows[start:start + UPSERT_CHUNK]
            params = [
                now if c == "fetched_at" else row[c] for row in chunk for c in columns
            ]
            cursor.execute(
                f"INSERT INTO {table} AS t ({', '.join(columns)}) "
                f"VALUES {', '.join([row_sql] * len(chunk))} "
                f"ON CONFLICT ({', '.join(key)}) DO UPDATE SET {set_clause} "
                f"WHERE {changed} RETURNING (xmax = 0)",
                params,
            )
            written = [r[0] for r in cursor.fetchall()]
            inserted += sum(1 for r in written if r)
            updated += sum(1 for r in written if not r)
    return inserted, updated


def city_weather_cells(city: str) -> list[str]:
    """
    Derive canonical weather grid cells (H3 res7) from active places in the city (P2-D6).

    With a cached boundary (``load_city``), places are picked by location, so places with
    no ``addr:city`` tag or another spelling of the name are covered too. Without one,
    by the city name.
    """
    places = Place.objects.filter(is_active=True, h3_index_res8__gt="")
    boundary = City.objects.filter(name=city).values_list("boundary", flat=True).first()
    places = places.filter(location__within=boundary) if boundary else places.filter(city=city)
    res8 = set(places.values_list("h3_index_res8", flat=True))
    return sorted({h3.cell_to_parent(c, 7) for c in res8})


def _chunks(lst: list, n: int):
    """Yield successive n-sized chunks from lst."""
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def _map_weather_response(
    data: dict | list,
    batch: list[tuple[float, float, str]],
    now: datetime,
) -> list[WeatherData]:
    """
    Map Open-Meteo response into WeatherData model instances.
    Normalizes single-point (dict) and multi-point (list) responses.
    Drops rows with any NULL metrics.
    """
    locations_data = data if isinstance(data, list) else [data]
    rows: list[WeatherData] = []

    for loc_idx, loc_data in enumerate(locations_data):
        if loc_idx >= len(batch):
            break
        _, _, cell = batch[loc_idx]
        hourly = loc_data.get("hourly") or {}
        times = hourly.get("time") or []
        temps = hourly.get("temperature_2m") or []
        humidities = hourly.get("relative_humidity_2m") or []
        precip_probs = hourly.get("precipitation_probability") or []
        precips = hourly.get("precipitation") or []
        weather_codes = hourly.get("weather_code") or []
        wind_speeds = hourly.get("wind_speed_10m") or []

        num_entries = len(times)
        if any(len(series) != num_entries for series in (temps, humidities, precip_probs, precips, weather_codes, wind_speeds)):
            raise PartialResponseError(f"weather for {cell}: hourly arrays shorter than {num_entries} hours")
        for i in range(num_entries):
            # If any metric is None, skip row (P2-F4: never store NULL metrics)
            t = temps[i] if i < len(temps) else None
            h = humidities[i] if i < len(humidities) else None
            pp = precip_probs[i] if i < len(precip_probs) else None
            p = precips[i] if i < len(precips) else None
            wc = weather_codes[i] if i < len(weather_codes) else None
            ws = wind_speeds[i] if i < len(wind_speeds) else None

            if any(val is None for val in (t, h, pp, p, wc, ws)):
                continue

            time_str = times[i]
            dt = datetime.fromisoformat(time_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=dt_timezone.utc)

            is_forecast = dt > now

            rows.append(
                WeatherData(
                    h3_index=cell,
                    timestamp=dt,
                    temperature_c=t,
                    humidity_pct=h,
                    precipitation_probability=pp,
                    precipitation_mm=p,
                    wind_speed_kmh=ws,
                    weather_code=int(wc),
                    is_forecast=is_forecast,
                    source="open_meteo",
                )
            )

    return rows


def fetch_weather_for_city(
    city: str,
    hours_ahead: int = 48,
    now: Optional[datetime] = None,
    session: Optional[requests.Session] = None,
) -> dict:
    """
    Fetch and store weather forecast for city's H3 res7 cells.

    Every request must succeed (with retries) before anything is written; then
    the upsert on (h3_index, timestamp, source) and the 14-day prune commit in
    one transaction. A failed run writes nothing; the next run catches up.
    """
    now = now or timezone.now()
    session = session or retrying_session()
    cells = city_weather_cells(city)
    if not cells:
        return {"cells": 0, "rows": 0, "upserted": 0, "pruned": 0}

    points = [(h3.cell_to_latlng(c)[0], h3.cell_to_latlng(c)[1], c) for c in cells]
    forecast_days = max(1, math.ceil(hours_ahead / 24))
    all_rows: list[WeatherData] = []

    for batch in _chunks(points, 500):
        lats = ",".join(str(round(p[0], 4)) for p in batch)
        lngs = ",".join(str(round(p[1], 4)) for p in batch)
        params = {
            "latitude": lats,
            "longitude": lngs,
            "hourly": "temperature_2m,relative_humidity_2m,precipitation_probability,precipitation,weather_code,wind_speed_10m",
            "forecast_days": forecast_days,
            "timezone": "UTC",
        }
        resp = session.get(OPEN_METEO_FORECAST_URL, params=params, timeout=HTTP_TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        _locations(data, batch, OPEN_METEO_FORECAST_URL)
        all_rows.extend(_map_weather_response(data, batch, now))

    fields = list(WEATHER_KEY) + WEATHER_VALUE_FIELDS
    rows = [{f: getattr(row, f) for f in fields} for row in all_rows]
    cutoff = now - timedelta(days=WEATHER_RETENTION_DAYS)
    with transaction.atomic():
        inserted, updated = _upsert(WeatherData, rows, WEATHER_KEY, WEATHER_VALUE_FIELDS)
        pruned = WeatherData.objects.filter(timestamp__lt=cutoff).delete()[0]

    return {
        "cells": len(cells),
        "rows": len(rows),
        "upserted": len(rows),
        "inserted": inserted,
        "updated": updated,
        "unchanged": len(rows) - inserted - updated,
        "pruned": pruned,
    }


# --- P2-F5: Air quality (Open-Meteo Air Quality API, keyless) ----------------
#
# Probed live 2026-10-05/06: the combined multi-variable request
# (?hourly=us_aqi,pm2_5,...) is rejected with HTTP 400, and `sulfur_dioxide`
# is not a supported hourly variable at all (400). The service therefore
# issues one light request per supported variable per batch and merges the
# hourly arrays by timestamp below.
OPEN_METEO_AQ_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
AQ_RETENTION_DAYS = 14
# API variable -> model field
AQ_VARIABLES = {
    "us_aqi": "us_aqi",
    "pm2_5": "pm2_5",
    "pm10": "pm10",
    "ozone": "ozone",
    "nitrogen_dioxide": "nitrogen_dioxide",
    "carbon_monoxide": "carbon_monoxide",
}
AQ_UPDATE_FIELDS = list(AQ_VARIABLES.values())
AQ_KEY = ("h3_index", "timestamp", "source")


def _merge_aq_into(merged, cell, loc_data, var):
    """Merge one location's hourly series for ``var`` into merged[cell][time_str][field]."""
    times = (loc_data.get("hourly") or {}).get("time") or []
    series = (loc_data.get("hourly") or {}).get(var) or []
    if len(series) != len(times):
        raise PartialResponseError(f"{var} for {cell}: {len(series)} values for {len(times)} hours")
    per_cell = merged.setdefault(cell, {})
    for t, value in zip(times, series):
        per_cell.setdefault(t, {})[AQ_VARIABLES[var]] = value


def fetch_air_quality_for_city(
    city: str,
    hours_ahead: int = 48,
    now: Optional[datetime] = None,
    session: Optional[requests.Session] = None,
) -> dict:
    """
    Fetch and store hourly air quality for the city's H3 res7 cells.
    One request per AQ variable per 500-point batch (combined set returns 400);
    responses are merged per cell/timestamp. Rows where every pollutant is NULL
    (cell outside model coverage) are dropped. Every request must succeed
    before anything is written; the upsert on (h3_index, timestamp, source)
    and the 14-day prune then commit in one transaction.
    """
    now = now or timezone.now()
    session = session or retrying_session()
    cells = city_weather_cells(city)
    if not cells:
        return {"cells": 0, "rows": 0, "upserted": 0, "pruned": 0}

    points = [(h3.cell_to_latlng(c)[0], h3.cell_to_latlng(c)[1], c) for c in cells]
    forecast_days = max(1, math.ceil(hours_ahead / 24))
    merged: dict[str, dict[str, dict]] = {}

    for batch in _chunks(points, 500):
        lats = ",".join(str(round(p[0], 4)) for p in batch)
        lngs = ",".join(str(round(p[1], 4)) for p in batch)
        for var in AQ_VARIABLES:
            params = {
                "latitude": lats,
                "longitude": lngs,
                "hourly": var,
                "forecast_days": forecast_days,
                "timezone": "UTC",
            }
            resp = session.get(OPEN_METEO_AQ_URL, params=params, timeout=HTTP_TIMEOUT_S)
            resp.raise_for_status()
            locations = _locations(resp.json(), batch, OPEN_METEO_AQ_URL)
            for (_, _, cell), loc_data in zip(batch, locations):
                _merge_aq_into(merged, cell, loc_data, var)

    rows = []
    for cell, per_time in merged.items():
        for t, values in per_time.items():
            if all(v is None for v in values.values()):
                continue  # outside coverage
            dt = datetime.fromisoformat(t)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=dt_timezone.utc)
            row = {"h3_index": cell, "timestamp": dt, "source": "open_meteo_aq"}
            for field in AQ_UPDATE_FIELDS:
                row[field] = values.get(field)
            rows.append(row)

    cutoff = now - timedelta(days=AQ_RETENTION_DAYS)
    with transaction.atomic():
        inserted, updated = _upsert(AirQualityData, rows, AQ_KEY, AQ_UPDATE_FIELDS)
        pruned = AirQualityData.objects.filter(timestamp__lt=cutoff).delete()[0]

    return {
        "cells": len(cells),
        "rows": len(rows),
        "upserted": len(rows),
        "inserted": inserted,
        "updated": updated,
        "unchanged": len(rows) - inserted - updated,
        "pruned": pruned,
    }


def assign_cities(city_name: Optional[str] = None) -> list[dict]:
    """
    Assign cached city names to active places with a BLANK city (P2-F6, P2-D3).

    ``location__within`` on geography = ST_Within(location, boundary),
    GiST-backed by ``idx_geocity_boundary_gist``. Provider-provided locality
    always wins: only rows with ``city=""`` are touched.
    """
    cities = City.objects.all()
    if city_name:
        cities = cities.filter(name=city_name)
    results = []
    for city in cities:
        assigned = (
            Place.objects.filter(is_active=True, city="", location__within=city.boundary)
            .update(city=city.name)
        )
        results.append({"city": city.name, "assigned": assigned})
    return results
