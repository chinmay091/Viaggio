# Viaggio

A Django + PostGIS backend that ingests places, weather and air quality from external
sources and answers "what is near this point?" queries.

The focus of this repository is two things:

1. **Ingestion that survives retries and overlapping runs.** Re-running a job, delivering it
   twice, or running two at once never creates duplicate rows or half-written data.
2. **Fast nearby-place queries** on PostGIS (`ST_DWithin` on a GiST index).

## Architecture

```mermaid
flowchart LR
    subgraph sources[External sources]
        OSM["OpenStreetMap<br/>Overpass API, or a Geofabrik extract"]
        OMF["Open-Meteo<br/>forecast API"]
        OMA["Open-Meteo<br/>air-quality API"]
    end

    subgraph workers[Celery workers]
        PJ["ingest_places job<br/>(on demand)"]
        WJ["refresh_weather<br/>(hourly)"]
        AJ["refresh_air_quality<br/>(every 6 h)"]
    end

    Beat["Celery Beat"] -->|schedules| WJ & AJ
    Redis[("Redis<br/>broker")] --- workers
    OSM --> PJ
    OMF --> WJ
    OMA --> AJ

    subgraph db[PostgreSQL 16 + PostGIS]
        P[("places<br/>geography point, GiST index,<br/>H3 res 8/9 columns")]
        S[("place_sources<br/>unique (provider, provider_id)")]
        W[("geo_weatherdata<br/>unique (h3_index, timestamp, source)")]
        A[("geo_airqualitydata<br/>unique (h3_index, timestamp, source)")]
    end

    PJ -->|"advisory lock per provider,<br/>one transaction per batch"| P & S
    WJ -->|"INSERT .. ON CONFLICT,<br/>one transaction per city"| W
    AJ -->|"INSERT .. ON CONFLICT,<br/>one transaction per city"| A

    API["Django REST API<br/>(JWT)"] -->|"ST_DWithin + ST_Distance"| P
    API --> W
    Client["Clients"] --> API
```

Weather and air quality are stored per [H3](https://h3geo.org/) resolution-7 cell (about 5 km²).
The cells to fetch are derived from where the city's places are.

## Ingestion guarantees

| Job | Source | Idempotency key | Overlapping runs | A run that dies halfway |
|---|---|---|---|---|
| Places (`ingest_places`) | OpenStreetMap: Overpass API per 0.1° tile, or an extract file | `place_sources (provider, provider_id)`, e.g. `OSM` + `node/123` | Serialised by a Postgres advisory lock per provider; the unique constraint is the backstop | Committed batches stay, each complete (place + source). Re-running finishes the rest |
| Weather (`refresh_weather`) | Open-Meteo forecast | `geo_weatherdata (h3_index, timestamp, source)` | `ON CONFLICT DO UPDATE`; rows written in key order | Nothing is written: every request must succeed first, then one transaction |
| Air quality (`refresh_air_quality`) | Open-Meteo air quality | `geo_airqualitydata (h3_index, timestamp, source)` | Same as weather | Same as weather |

An identical re-run writes nothing: places compare every mapped field before updating, and the
weather and air-quality upserts only update rows whose values changed (`IS DISTINCT FROM`).
Timeouts, HTTP 429 and 5xx are retried with backoff; a response with missing locations or
truncated hourly arrays is rejected instead of stored. Details, failure cases and the tests
that cover each one: [INGESTION.md](INGESTION.md).

## Measured

On 482,645 real OpenStreetMap places (India's western and southern zones), on one laptop.
[BENCHMARKS.md](BENCHMARKS.md) has the method, the machine and every run.

| | |
|---|---|
| Place ingestion, first run | 482,645 places in 268 s (1,799 places/s) |
| Identical second run | 0 rows inserted, updated or deleted, by Postgres's own counters |
| Weather / air quality, identical second run | 0 of 5,376 rows written each |
| `near/`, default 1 km radius, dense area, 1 client (k6) | p50 14.9 ms, p95 19.7 ms |
| `near/`, 25 km radius, dense area, 10 clients (k6) | p95 380 ms → 283 ms after turning off Postgres JIT |
| H3 cells instead of the GiST index | No benefit: slower to execute in all 16 area and radius cases |

## Quick start

Requires Docker.

```bash
cp .env.example .env            # dev defaults; set DJANGO_SECRET_KEY for anything shared
docker compose up -d --build    # postgres (PostGIS), redis, web, celery worker + beat
docker compose exec web python manage.py migrate

# Load places: the bundled OSM sample, then (optionally) a live Overpass bbox
docker compose exec web python manage.py ingest_places --provider osm --sync \
    --fixture apps/ingestion/fixtures/osm_sample_response.json --city Mumbai
docker compose exec web python manage.py ingest_places --provider osm --sync \
    --bbox 72.82,18.92,72.84,18.94 --city Mumbai

# Weather and air quality (Celery Beat also runs these for VIAGGIO_WEATHER_CITIES)
docker compose exec web python manage.py fetch_weather --city Mumbai
docker compose exec web python manage.py fetch_air_quality --city Mumbai
```

API docs: <http://localhost:8000/api/docs/>. Main read endpoints (JWT required):

| Endpoint | What it returns |
|---|---|
| `GET /api/v1/places/near/?lat=&lng=&radius_m=&category=&q=` | Places within `radius_m` (100 to 25,000 m), nearest first, with `distance_m` |
| `GET /api/v1/places/{id}/nearby/` | Places near another place |
| `GET /api/v1/geo/weather/now/?lat=&lng=` | Latest weather for the point's H3 cell |
| `GET /api/v1/geo/weather/forecast/?lat=&lng=&hours=` | Hourly forecast, up to 48 h |

## Tests

```bash
docker compose exec web python -m pytest
```

The suite runs against a real PostGIS database (Django creates and drops `test_viaggio`):
510 tests, 97 of them on the three ingestion jobs (duplicate delivery, overlapping runs, a run
dying halfway, upstream timeouts, HTTP 429 and partial responses).
CI runs the same suite on every push: [.github/workflows/ci.yml](.github/workflows/ci.yml).

## Repository layout

| Path | Contents |
|---|---|
| `backend/apps/ingestion` | Provider framework (OSM, Overture fixture), job model, Celery task |
| `backend/apps/geo` | Weather and air-quality pipelines, city boundaries, geo read endpoints |
| `backend/apps/places` | Place model and the nearby endpoints |
| `bench/` | Benchmark scripts, the k6 load test, Prometheus and Grafana config, and results ([BENCHMARKS.md](BENCHMARKS.md)) |
| `backend/apps/activity`, `discovery`, `recommendations`, `bookings`, `restaurants`, `hotels`, `notifications`, `trips` | Other modules of the app (check-ins and busy-area detection, saved places, rule-based recommendations, reservations). Not the focus of this README |
| `viaggio/` | The original 2023 React prototype. Not maintained |
