# Viaggio

A Django + PostGIS backend that ingests places, weather and air quality from external
sources and answers "where should I go next, near here, right now?"

The focus of this repository is three things:

1. **Ingestion that survives retries and overlapping runs.** Re-running a job, delivering it
   twice, or running two at once never creates duplicate rows or half-written data.
2. **Fast nearby-place queries** on PostGIS (`ST_DWithin` on a GiST index).
3. **Where to go next:** places within walking distance that will be open when you get there,
   ranked with the current weather and air quality. It is built only from data that exists
   without users, so it works from the first request.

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
    API -->|"current hour, user's cell"| W & A
    Client["Clients"] --> API
```

Weather and air quality are stored per [H3](https://h3geo.org/) resolution-7 cell (about 5 km²).
The cells to fetch are those of the places inside the city's boundary (`load_city`), or, without a
boundary, of the places tagged with the city's name.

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

## Where to go next

`GET /api/v1/recommendations/next/?lat=&lng=` answers in one request; nothing is stored.

1. **Candidates:** places worth visiting within the user's walking distance (default 2 km, at most
   5 km): food, drink, sights, malls and markets, cinemas and theatres. Hospitals, schools, banks and
   other everyday services are never suggested.
2. **Open when you get there:** a place is left out if it is closed on arrival or closes within 30
   minutes after. Arrival is now plus the walk (straight-line distance at 70 m a minute). Hours come from
   the place's OpenStreetMap `opening_hours` when the parser understands them (`"hours": "listed"`).
   Otherwise they are the typical hours for its kind (`"hours": "assumed"`), an assumption, not data:

   | Kind | Assumed hours |
   |---|---|
   | Restaurants | 08:00–23:00 |
   | Cafés | 08:00–22:00 |
   | Bars / nightclubs | 12:00–23:30 / 20:00–01:00 |
   | Outdoor sights (parks, viewpoints, monuments, forts) | 06:00–19:00 |
   | Museums and galleries | 10:00–17:00 |
   | Malls, bookshops, gift and craft shops / markets | 10:00–21:00 / 09:00–21:00 |
   | Cinemas, theatres, arts centres | 10:00–23:00 |

   The full table, with aquariums, arcades and water parks, is `KINDS` in
   [`next_stop.py`](backend/apps/recommendations/next_stop.py).

3. **Score (0 to 100):** distance 35 (falling to 0 at the radius); listed hours that confirm it is open
   15; suits current conditions 20; preferred category 15, cuisine 10, dietary 5. Conditions are poor
   when rain is likely (probability 50% or more, 0.5 mm or more, or a rain code), at 40 °C or above (the
   India Meteorological Department's heat-wave floor for the plains), or above US AQI 150 ("Unhealthy").
   Then outdoor places get 0 for conditions and mixed ones 10. With no weather or air quality stored for
   the area, every place gets 0, so the order is unchanged.
4. **Response:** the places in order with walk time, hours source, closing time and the reasons behind
   each score, plus the conditions used and how many places were left out as closed.

What it does not use, and why:
- **Crowd levels.** Check-ins from our own users cannot produce them: a small app has nobody checking in
  at most places at any given moment. Licensed sources exist (BestTime, Foursquare) but are paid.
- **Price and rating.** No place in the OpenStreetMap data has either.

Only 5.9% of places list opening hours (5.5% in a form the parser understands), so most results use
assumed hours. Measured latency and coverage: [BENCHMARKS.md, section 5](BENCHMARKS.md#5-next-stop-get-recommendationsnext).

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
| `next/`, 2 km, dense area, ranking in-process at 13:00 | p50 17.8 ms, p95 30.0 ms (p95 was 113.7 ms before loading tags only for the results) |
| `next/`, 2 km, dense area, 10 clients (k6, at night) | p50 59.2 ms, p95 91.7 ms, 154 req/s |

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

# Weather and air quality (Celery Beat also runs these for VIAGGIO_WEATHER_CITIES).
# Optional first: the city's boundary, so weather cells follow it instead of the places' city tags
docker compose exec web python manage.py load_city --name Mumbai --source nominatim
docker compose exec web python manage.py fetch_weather --city Mumbai
docker compose exec web python manage.py fetch_air_quality --city Mumbai
```

API docs: <http://localhost:8000/api/docs/>. Main read endpoints (JWT required):

| Endpoint | What it returns |
|---|---|
| `GET /api/v1/places/near/?lat=&lng=&radius_m=&category=&q=` | Places within `radius_m` (100 to 25,000 m), nearest first, with `distance_m` |
| `GET /api/v1/places/{id}/nearby/` | Places near another place |
| `GET /api/v1/recommendations/next/?lat=&lng=&radius_m=&top_n=&exclude=` | Where to go next: open on arrival, ranked with weather and air quality ([how](#where-to-go-next)) |
| `GET /api/v1/geo/weather/now/?lat=&lng=` | Latest weather for the point's H3 cell |
| `GET /api/v1/geo/weather/forecast/?lat=&lng=&hours=` | Hourly forecast, up to 48 h |

## Tests

```bash
docker compose exec web python -m pytest
```

The suite runs against a real PostGIS database (Django creates and drops `test_viaggio`):
568 tests: 98 on the three ingestion jobs (duplicate delivery, overlapping runs, a run dying halfway,
upstream timeouts, HTTP 429 and partial responses) and 54 on where to go next (opening hours, weather,
air quality, preferences, the API contract).
CI runs the same suite on every push: [.github/workflows/ci.yml](.github/workflows/ci.yml).

## Repository layout

| Path | Contents |
|---|---|
| `backend/apps/ingestion` | Provider framework (OSM, Overture fixture), job model, Celery task |
| `backend/apps/geo` | Weather and air-quality pipelines, city boundaries, geo read endpoints |
| `backend/apps/places` | Place model, the nearby endpoints, the opening-hours parser |
| `backend/apps/recommendations` | Where to go next (`next_stop.py`), and the older preference-only recommendation jobs |
| `bench/` | Benchmark scripts, the k6 load test, Prometheus and Grafana config, and results ([BENCHMARKS.md](BENCHMARKS.md)) |
| `backend/apps/activity`, `discovery`, `bookings`, `restaurants`, `hotels`, `notifications`, `trips` | Other modules of the app (check-ins and busy-area detection, saved places, reservations). Not the focus of this README |
| `viaggio/` | The original 2023 React prototype. Not maintained |
