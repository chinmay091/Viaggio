# Benchmarks

Every number below comes from a committed script in [`bench/`](bench/) and its JSON record in
[`bench/results/`](bench/results/). Each record stores its commit, run time and machine.
Numbers are reported as measured; nothing was tuned to reach a target. The nearby-query results taken
before the fixes in sections 4 and 5 are kept in [`bench/results/baseline/`](bench/results/baseline/).

## Environment

| | |
|---|---|
| Commits | Ingestion: `28e9b3c`. Nearby queries before the fix (sections 2 and 3): `1fcdd97`. After the fix (section 4): `2c9158b`. Next stop (section 5): `28fe9a9`, after its fix `0e83912` |
| Machine | AMD Ryzen 9 270, Windows 11 host (15.3 GB RAM), Docker Desktop 28.4.0 (WSL2 VM: 16 vCPUs, 7.4 GB RAM) |
| Software | Python 3.12.16, Django 5.2.20, PostgreSQL 16.4 with PostGIS 3.4.3 (`postgis/postgis:16-3.4` defaults: `shared_buffers` 128 MB, `work_mem` 4 MB), h3 4.5.1, k6 v1.2.3 |
| API server | gunicorn 27.0.1, 4 sync workers, `config.settings.production`, on its own database `viaggio_bench` in the same Postgres (`docker compose --profile bench`) |
| Cache | `near/` has no application cache. Postgres buffers are warm: every run has a warm-up pass, and in every EXPLAIN below all blocks were shared-buffer hits (0 read) |
| Background | The dev stack (runserver, Celery worker and beat on the dev database) kept running against the same Postgres server; its beat jobs run hourly |

## Dataset

Real places from OpenStreetMap, not synthetic points: the Geofabrik extracts for India's western zone
(Maharashtra, Gujarat, Goa, ...) and southern zone (Karnataka, Kerala, Tamil Nadu, Andhra Pradesh,
Telangana, ...), both dated 2026-12-17. © OpenStreetMap contributors, ODbL.

| | |
|---|---|
| Source files | `western-zone-261217.osm.pbf` (225,518,112 bytes, md5 `571791ba29d6d63f1a273cfbaa89e4ae`), `southern-zone-261217.osm.pbf` (561,866,369 bytes, md5 `c2322549e9e15f91b2c657d78d65aa7f`), both checked against Geofabrik's `.md5` files |
| Extraction | [`bench/osm_extract.py`](bench/osm_extract.py): every named object with one of the provider's POI keys (`amenity`, `tourism`, `shop`, `leisure`, `historic`, `healthcare`, `office`, `craft`). Nodes keep their point; ways get the center of their bounding box, as Overpass's `out center` does. Output is Overpass JSON, the format the OSM provider reads |
| Places | **482,645** (352,369 nodes, 130,276 ways). 1,210 named relations skipped (no geometry without resolving members). 268 objects present in both extracts kept once. Output sha256 `3372000c48a963cf4a6f79e3b349cdefd75f08022400beefa9c252c9644f7e6c` |
| Target | The brief asked for 100k. The western zone alone has 90,112 named POIs, short of that, so the southern zone was added; both zones are used whole rather than cropped to an arbitrary 100k |
| On disk | `places` table with indexes: 324 MB. GiST index on `location`: 33 MB. B-tree on `h3_index_res9`: 10 MB; on `h3_index_res8`: 7.6 MB |

Query centers ([`bench/results/nearby_centers.json`](bench/results/nearby_centers.json), made by
`nearby_latency.py centers`): 4,000 places taken in a fixed order (md5 of the slug), each one's neighbours
within 1 km counted. Across the 4,000: p10 3, p50 58, p90 399, max 1,738 neighbours.
**Dense** = 200 centers from the top decile (407 to 1,423 neighbours within 1 km, median 574).
**Sparse** = 200 from the bottom decile (0 to 3, median 1).

## 1. Ingestion

### Places

`docker compose exec bench_api python /bench/ingestion.py places` runs the real job path
(`run_ingestion_job`, as `ingest_places --sync` does) twice on the same extract, starting from an empty
`places` table. Batches of 500 features, each batch one transaction under the provider's advisory lock.
"Postgres counters" are `pg_stat_user_tables` deltas for `places` and `place_sources`, read after each run,
so "nothing was written" is checked by the database, not by the code under test.

| Run | Wall time | Created | Updated | Unchanged | Skipped | Throughput | Postgres counters (inserts / updates / deletes, per table) |
|---|---|---|---|---|---|---|---|
| 1, empty table | 268.3 s | 482,645 | 0 | 0 | 0 | 1,799 places/s (each a `places` row and a `place_sources` row) | 482,645 / 0 / 0 |
| 2, identical input | 92.5 s | 0 | 0 | 482,645 | 0 | 5,216 places/s compared | **0 / 0 / 0** |

Parsing the 118 MB JSON file took 3.8 s and is included in both wall times. Run 2 still reads every
existing source row in batches and compares it; it writes nothing.

### Weather and air quality

`ingestion.py weather --city Mumbai` and `ingestion.py air_quality --city Mumbai`: the city's places give
112 H3 res-7 cells, so 112 x 48 hours = 5,376 rows per job. Run 1 calls Open-Meteo live and records every
response; run 2 replays those exact responses with the same clock (an identical second run); run 3 calls
the live API again straight away.

| Job | Run | Wall time | HTTP time | Requests | Inserted | Updated | Unchanged | Postgres counters (ins / upd / del) |
|---|---|---|---|---|---|---|---|---|
| Weather | 1, live | 1.04 s | 0.70 s | 1 | 5,376 | 0 | 0 | 5,376 / 0 / 0 |
| Weather | 2, replay | 0.40 s | 0 | 1 | 0 | 0 | 5,376 | **0 / 0 / 0** |
| Weather | 3, live again | 1.04 s | 0.66 s | 1 | 0 | 0 | 5,376 | 0 / 0 / 0 |
| Air quality | 1, live | 2.38 s | 2.01 s | 6 | 5,376 | 0 | 0 | 5,376 / 0 / 0 |
| Air quality | 2, replay | 0.31 s | 0 | 6 | 0 | 0 | 5,376 | **0 / 0 / 0** |
| Air quality | 3, live again | 21.09 s | 20.77 s | 6 | 0 | 0 | 5,376 | 0 / 0 / 0 |

- Database work (mapping plus the upsert) took 0.31 to 0.40 s per run: about 15,600 rows/s written for
  weather and 14,500 rows/s for air quality on run 1.
- These jobs are bound by the HTTP calls. Air-quality run 3 waited 20.8 s on Open-Meteo against 2.0 s
  on run 1; the script records time per call, not whether the client retried inside it.
- Run 3 changed nothing because Open-Meteo returned the same values a minute later. A later live run
  can legitimately update rows: only run 2 is a controlled identical input.

## 2. Nearby queries in-process: PostGIS GiST vs H3

`docker compose exec bench_api python /bench/nearby_latency.py run` measures the database work `near/` does,
through the same `_spatial_queryset` the view calls: the paginator's `COUNT`, then page 1 (20 rows) with the
tags prefetch. No HTTP, auth or serialization (section 3 covers those).

- **gist** (the default): `ST_DWithin` on the GiST index of `location` (geography), ordered by `ST_Distance`.
- **h3**: `h3_index_res9 IN (cover)` for radius up to 1 km, else `h3_index_res8`, where the cover is the
  k-ring of cells around the center that contains the circle; then the exact distance check.
- 200 centers per area. Each strategy runs on its own Postgres backend, new for every area x radius
  (the reason is in the findings). One warm-up pass, then one measured pass with the two strategies back to
  back per center, alternating which goes first. Concurrency 1. All 1,600 measured pairs returned the same
  count and the same page-1 ids from both strategies.
- EXPLAIN (ANALYZE, BUFFERS) of the captured COUNT and page SQL for every center. The plan of the
  center with the median execution time is in [`bench/results/baseline/explain/`](bench/results/baseline/explain/).

Database time per request (COUNT + page + prefetch), milliseconds, commit `1fcdd97`:

| Area | Radius | Matches (p50) | GiST p50 / p95 / p99 | H3 p50 / p95 / p99 | H3 cells |
|---|---|---|---|---|---|
| dense | 500 m | 239 | 9.0 / 11.0 / 12.4 | 8.3 / 33.4 / 35.3 | 61 (res 9) |
| dense | 1,000 m | 574 | 10.6 / 13.6 / 14.5 | 34.3 / 37.2 / 40.1 | 127 (res 9) |
| dense | 5,000 m | 3,066 | 22.9 / 60.0 / 62.2 | 46.7 / 73.3 / 79.9 | 271 (res 8) |
| dense | 25,000 m | 16,291 | 100.4 / 125.7 / 133.0 | 243.4 / 429.6 / 443.6 | 3,781 (res 8) |
| sparse | 500 m | 1 | 6.5 / 8.0 / 8.8 | 4.0 / 5.0 / 5.9 | 61 (res 9) |
| sparse | 1,000 m | 2 | 7.5 / 9.7 / 11.1 | 6.0 / 8.2 / 9.1 | 127 (res 9) |
| sparse | 5,000 m | 13 | 7.9 / 10.8 / 14.4 | 36.5 / 39.2 / 42.9 | 271 (res 8) |
| sparse | 25,000 m | 501 | 11.4 / 75.4 / 88.1 | 206.1 / 292.2 / 319.3 | 3,781 (res 8) |

From EXPLAIN (ANALYZE, BUFFERS), medians over the 200 centers, milliseconds:

| Area | Radius | GiST page exec | GiST count exec | GiST planning | H3 page exec | H3 count exec | H3 planning | Buffers hit, page (GiST / H3) |
|---|---|---|---|---|---|---|---|---|
| dense | 500 m | 0.68 | 0.41 | 1.65 | 1.61 | 1.44 | 0.24 | 210 / 463 |
| dense | 1,000 m | 1.43 | 0.80 | 1.76 | 13.67 | 13.84 | 0.45 | 482 / 777 |
| dense | 5,000 m | 9.18 | 5.65 | 1.90 | 23.06 | 15.36 | 0.79 | 1,548 / 2,982 |
| dense | 25,000 m | 52.23 | 36.84 | 1.94 | 124.46 | 65.36 | 8.42 | 3,956 / 15,392 |
| sparse | 500 m | 0.07 | 0.07 | 1.69 | 0.20 | 0.21 | 0.21 | 12 / 186 |
| sparse | 1,000 m | 0.09 | 0.08 | 1.77 | 0.41 | 0.41 | 0.41 | 13 / 365 |
| sparse | 5,000 m | 0.14 | 0.12 | 1.70 | 14.12 | 14.12 | 0.81 | 55 / 883 |
| sparse | 25,000 m | 1.56 | 0.98 | 1.84 | 56.98 | 57.28 | 8.77 | 636 / 12,420 |

**H3 gives no benefit here.** It executes slower than the GiST index in all 16 cells and reads more
buffers in all of them. Its cover is a hexagon-shaped set of cells around a circle, so it fetches more
candidates than the GiST index's box, and every candidate still needs the exact distance check. The only
cells where H3's end-to-end p50 is lower (sparse at 500 m and 1 km, dense at 500 m by 0.7 ms) come from
planning, not from H3: GiST queries spend about 1.8 ms in the planner, H3 queries 0.2 to 0.4 ms, and the
gap is the allocator effect below. GiST stays the default; `?strategy=h3` is kept only so this comparison
can be rerun.

Findings:

- **The H3 path was wrong at 25 km** in the first run: it returned fewer places than GiST for 383 of
  the 400 centers at 25 km (none at 500 m, 1 km or 5 km). The cover formula assumed the k-ring reaches
  k x sqrt(3) x edge in every direction; its hexagonal outline only reaches 1.5 x k x edge towards its sides.
  Fixed in `1fcdd97` with a test of places at 99% of the radius every 5 degrees (it fails on the old
  formula at 25 km). All tables above are after that fix.
- **GiST planning time depends on what the backend did earlier.**
  [`bench/gist_planning.py`](bench/gist_planning.py) ([result](bench/results/gist_planning.json)) plans
  near/'s page query for 50 dense centers at 1 km: p50 1.82 ms in a new backend, 0.30 ms in the same backend
  after one unrelated `SELECT length(repeat('x', 4000000))`, and 1.80 ms in a new backend again. That pattern
  fits glibc's malloc, which serves large allocations with mmap/munmap until a large block is freed and then
  raises its threshold; the script shows the effect, not which allocation in the planner causes it. In the
  first runs, H3's 25 km queries (3,781-value IN lists) flipped the shared backend and GiST's planning dropped
  to 0.3 ms for the rest of the run, which is why each strategy now gets its own backend.
- **The planner picks parallel plans for small H3 results.** It estimates an H3 IN list from average
  rows per value: 1,593 index rows for a dense 1 km cover (1,277 actual), 4,534 for a sparse 5 km cover
  (18 actual). Above its threshold it launches parallel workers, and their startup is most of the
  execution time: in the median plans, 14.3 ms in total for 523 rows (dense, 1 km) and for 2 rows
  (sparse, 5 km), against 2.1 ms for H3's dense 500 m page, which ran without workers.
- **GiST's estimate is fixed at about 48 rows** whatever the radius (PostGIS's selectivity for the
  `ST_DWithin` recheck), against 945 actual rows at 1 km and 37,209 at 25 km for the same center (one dense Bengaluru point). At
  large radii the plan is a parallel bitmap scan that computes the distance of every match to keep 20.

## 3. HTTP load on near/ (k6)

`sh bench/k6_matrix.sh` restarts the API and runs [`bench/k6/nearby.js`](bench/k6/nearby.js) against
`GET /api/v1/places/near/` for each strategy, area, radius and number of virtual users. Each run: 100
warm-up requests (excluded), then 2,000 measured requests shared by the virtual users, center *i* mod 200.
Latency is k6's own client-side measurement. Throughput is over the whole run (2,101 requests: login,
warm-up and measured). Live view: Grafana on http://localhost:3001 (dashboard "Viaggio: nearby places",
server-side histogram from `/metrics` next to k6's client-side numbers).

Commit `1fcdd97`:

| Strategy | Area | Radius | VUs | p50 | p95 | p99 | max | Failed | Throughput |
|---|---|---|---|---|---|---|---|---|---|
| gist | dense | 1,000 m | 1 | 14.7 ms | 18.2 ms | 21.5 ms | 365.2 ms | 0.00% | 61 req/s |
| h3 | dense | 1,000 m | 1 | 38.0 ms | 41.7 ms | 45.7 ms | 121.3 ms | 0.00% | 31 req/s |
| gist | sparse | 1,000 m | 1 | 10.1 ms | 12.5 ms | 13.7 ms | 37.5 ms | 0.00% | 89 req/s |
| h3 | sparse | 1,000 m | 1 | 8.6 ms | 10.9 ms | 12.1 ms | 85.4 ms | 0.00% | 104 req/s |
| gist | dense | 1,000 m | 10 | 40.4 ms | 52.6 ms | 63.3 ms | 180.4 ms | 0.00% | 228 req/s |
| h3 | dense | 1,000 m | 10 | 83.4 ms | 109.0 ms | 124.6 ms | 181.5 ms | 0.00% | 116 req/s |
| gist | sparse | 1,000 m | 10 | 30.7 ms | 38.8 ms | 43.6 ms | 141.5 ms | 0.00% | 318 req/s |
| h3 | sparse | 1,000 m | 10 | 24.8 ms | 36.8 ms | 43.3 ms | 110.9 ms | 0.00% | 373 req/s |
| gist | dense | 25,000 m | 10 | 304.1 ms | 380.4 ms | 409.0 ms | 485.9 ms | 0.00% | 33 req/s |
| h3 | dense | 25,000 m | 10 | 920.9 ms | 1189.5 ms | 1260.2 ms | 1350.5 ms | 0.00% | 11 req/s |
| gist | sparse | 25,000 m | 10 | 86.8 ms | 167.0 ms | 207.7 ms | 246.1 ms | 0.00% | 104 req/s |
| h3 | sparse | 25,000 m | 10 | 600.9 ms | 746.5 ms | 817.1 ms | 987.5 ms | 0.00% | 17 req/s |

- At the default radius (1 km) with one user, near/ answers in 14.7 ms p50 / 18.2 ms p95 in dense areas.
  About 10.6 ms of that is the database work in section 2, of which execution is 2.2 ms and planning 3.6 ms.
- With 10 users and 4 sync workers, requests queue: dense p95 rises to 52.6 ms at 228 req/s.
- H3 is slower in every dense run. In sparse areas at 1 km it is 1.5 ms faster at p50 and 1.6 ms at p95
  with one user: the planning difference from section 2, not an H3 advantage in finding places.

## 4. Fix and re-measure

### 4.1 Postgres JIT turned off for the app (`2c9158b`)

Finding: every dense 25 km median plan in section 2 included JIT compilation. GiST spent 12.9 ms of its
count and 18.5 ms of its page query compiling; H3 up to 187 ms. Postgres JIT-compiles any query whose
*estimated* cost passes `jit_above_cost` (100,000). These are short queries: they pay the compile time
and gain nothing from it.

Fix: `-c jit=off` on the app's database connections
([`config/settings/base.py`](backend/config/settings/base.py)), pinned by
[`apps/common/tests/test_db_settings.py`](backend/apps/common/tests/test_db_settings.py), which fails without
the setting. After the fix, none of the 32 median plans contains JIT.

In-process, database time per request (section 2 method), milliseconds:

| Area | Radius | Strategy | Before p50 / p95 / p99 | After p50 / p95 / p99 | Page exec before → after | Count exec before → after |
|---|---|---|---|---|---|---|
| dense | 25,000 m | gist | 100.4 / 125.7 / 133.0 | 66.0 / 84.9 / 99.0 | 52.2 → 32.6 | 36.8 → 24.3 |
| sparse | 25,000 m | gist | 11.4 / 75.4 / 88.1 | 11.2 / 46.5 / 66.1 | 1.6 → 1.5 | 1.0 → 1.0 |
| dense | 25,000 m | h3 | 243.4 / 429.6 / 443.6 | 168.2 / 223.5 / 233.4 | 124.5 → 54.6 | 65.4 → 47.7 |
| sparse | 25,000 m | h3 | 206.1 / 292.2 / 319.3 | 121.9 / 184.7 / 197.4 | 57.0 → 32.2 | 57.3 → 32.0 |
| dense | 1,000 m | gist | 10.6 / 13.6 / 14.5 | 10.6 / 13.8 / 14.7 | 1.4 → 1.4 | 0.8 → 0.8 |
| sparse | 1,000 m | gist | 7.5 / 9.7 / 11.1 | 6.6 / 8.4 / 8.9 | 0.1 → 0.1 | 0.1 → 0.1 |

The sparse 25 km GiST tail fell too although its median plan never used JIT: matches within 25 km of a
sparse center range from 14 to 31,809, and the p95 page execution fell from 32.9 to 22.8 ms and the p95
count from 30.9 to 21.4 ms. The records keep JIT timings for the median plan only, so which centers
compiled is inferred, not recorded. Full after-fix records: [`bench/results/nearby_latency.json`](bench/results/nearby_latency.json),
plans in [`bench/results/explain/`](bench/results/explain/).

HTTP (section 3 method, `sh bench/k6_matrix.sh`):

| Strategy | Area | Radius | VUs | Before p50 / p95 / p99 | After p50 / p95 / p99 | Throughput before → after |
|---|---|---|---|---|---|---|
| gist | dense | 25,000 m | 10 | 304.1 / 380.4 / 409.0 ms | 213.6 / 283.2 / 332.7 ms | 33 → 46 req/s |
| h3 | dense | 25,000 m | 10 | 920.9 / 1189.5 / 1260.2 ms | 533.1 / 640.4 / 686.4 ms | 11 → 19 req/s |
| gist | sparse | 25,000 m | 10 | 86.8 / 167.0 / 207.7 ms | 61.1 / 115.2 / 150.5 ms | 104 → 144 req/s |
| h3 | sparse | 25,000 m | 10 | 600.9 / 746.5 / 817.1 ms | 414.7 / 504.3 / 538.5 ms | 17 → 24 req/s |
| gist | dense | 1,000 m | 10 | 40.4 / 52.6 / 63.3 ms | 42.2 / 54.4 / 67.3 ms | 228 → 213 req/s |
| h3 | dense | 1,000 m | 10 | 83.4 / 109.0 / 124.6 ms | 82.9 / 107.3 / 120.5 ms | 116 → 116 req/s |
| gist | sparse | 1,000 m | 10 | 30.7 / 38.8 / 43.6 ms | 32.0 / 40.3 / 44.7 ms | 318 → 304 req/s |
| h3 | sparse | 1,000 m | 10 | 24.8 / 36.8 / 43.3 ms | 26.2 / 36.8 / 41.4 ms | 373 → 359 req/s |
| gist | dense | 1,000 m | 1 | 14.7 / 18.2 / 21.5 ms | 14.9 / 19.7 / 24.1 ms | 61 → 60 req/s |
| h3 | dense | 1,000 m | 1 | 38.0 / 41.7 / 45.7 ms | 38.0 / 42.7 / 48.9 ms | 31 → 31 req/s |
| gist | sparse | 1,000 m | 1 | 10.1 / 12.5 / 13.7 ms | 10.3 / 12.7 / 15.0 ms | 89 → 89 req/s |
| h3 | sparse | 1,000 m | 1 | 8.6 / 10.9 / 12.1 ms | 8.9 / 11.1 / 12.3 ms | 104 → 102 req/s |

- At 25 km, the default GiST path's p95 dropped 26% in dense areas (380 → 283 ms) and 31% in sparse
  areas (167 → 115 ms), and throughput rose 39% (33 → 46 req/s) and 38% (104 → 144 req/s).
- The 1 km runs never used JIT, before or after. They moved by up to 4 ms at p99 and up to 7% in
  throughput, in both directions. Runs were not repeated to measure run-to-run variation, so read
  differences of that size as noise, not as an effect of the change.

### 4.2 Measured and not changed

[`bench/knn_probe.py`](bench/knn_probe.py) ([result](bench/results/knn_probe.json)): EXPLAIN ANALYZE execution
time only, median of 3 runs per center, 20 centers per area, JIT off. Milliseconds, p50 over the centers:

| Area | Radius | Page, as near/ runs it | Page, sphere distances | Page, KNN forced | Count, exact | Count, stops at 1,001 |
|---|---|---|---|---|---|---|
| dense | 1,000 m | 1.15 | 0.80 | 0.20 | 0.74 | 0.72 |
| dense | 25,000 m | 34.41 | 24.68 | 0.44 | 24.30 | 21.70 |
| sparse | 1,000 m | 0.07 | 0.06 | 0.07 | 0.07 | 0.07 |
| sparse | 25,000 m | 1.52 | 0.86 | 0.17 | 0.88 | 0.88 |

- **Nearest-first through the GiST index (KNN), not done.** Ordering by `location <-> point` lets the
  index return rows already in distance order, so page 1 reads about 20 rows: 0.44 ms against 34.41 ms at
  dense 25 km. Postgres does not choose that plan by itself. It expects about 48 matches whatever the
  radius (section 2), and near/ also orders by `id` to keep pagination stable when two places are at the
  same distance, which the index cannot provide. Getting the plan needs per-request planner overrides
  (`enable_bitmapscan`, `enable_sort` off) and distances on the sphere instead of the WGS84 ellipsoid (up to
  about 0.5% apart). The first KNN query in a new backend also took 7.78 ms, then 0.65 to 0.84 ms. It would
  cut the 25 km page cost but not the count (24.3 ms), and does nothing measurable at the default 1 km.
  This is the next step if large radii matter; it changes distance semantics and how the query is planned,
  so it is left as a decision rather than made here.
- **Sphere distances alone, not done.** Without the KNN plan they save about 10 ms of page execution at
  dense 25 km (34.41 → 24.68) and nothing at 1 km. Not worth changing what `distance_m` means.
- **A count that stops at 1,001, not done.** 24.30 → 21.70 ms at dense 25 km: the bitmap index scan
  still collects every candidate first. It would also change the `count` and `total_pages` fields every
  paginated endpoint shares.
- **Planning overhead in new backends, not fixed.** About 1.5 ms of every GiST plan (section 2,
  `gist_planning.py`). The usual lever is a fixed glibc mmap threshold for the Postgres server
  (`MALLOC_MMAP_THRESHOLD_`), a server-wide setting that was not tested here because the benchmark database
  shares its Postgres server with the dev database.

## 5. Next stop: `GET /recommendations/next/`

Where to go next, near you, right now: places worth visiting within walking distance that will be open
when you arrive and for 30 minutes after, ranked by distance, listed opening hours, current weather and
air quality, and the user's preferences. How it ranks: [README](README.md#where-to-go-next) and
[`next_stop.py`](backend/apps/recommendations/next_stop.py).

### 5.1 Opening hours in the data

[`bench/opening_hours_coverage.py`](bench/opening_hours_coverage.py), commit `28fe9a9`
([result](bench/results/opening_hours_coverage.json)):

| | |
|---|---|
| Active places | 482,645 |
| With an OSM `opening_hours` tag | 28,271 (5.9%), in 5,169 distinct strings |
| Understood by the parser | 26,445: 93.5% of those, 5.5% of all places |
| Not understood | 1,826. Most common: `sunrise-sunset` (280), bare times such as `09:00`, month and date rules, `Sa[1,3,5]`, `8:00 AM - 6:00 PM` |

Hours the parser does not understand count as unknown, like the 94.1% of places with no tag. Those places
use typical hours for their kind, and the response marks them `"hours": "assumed"`.

### 5.2 Weather coverage: city name or city boundary

The ranking needs weather where the user stands. Weather cells were chosen from places whose `city` text
equals the configured name; with a boundary loaded they are now chosen by location (`4b7e6b7`).
[`bench/weather_coverage.py`](bench/weather_coverage.py), commit `28fe9a9`
([result](bench/results/weather_coverage.json)), boundaries from Nominatim: Mumbai `relation/7888990`
(475 km²), Bengaluru `relation/7902476` (716 km²).

| City | Places tagged with the name | Places inside the boundary | Untagged inside | Weather cells by name / by boundary / in both | Places inside with weather, by name → by boundary | Tagged places outside the boundary |
|---|---|---|---|---|---|---|
| Mumbai | 1,689 | 11,831 | 9,557 | 112 / 112 / 91 | 11,775 → 11,831 (+0.5%) | 35 |
| Bengaluru | 1,847 | 35,080 | 30,338 | 154 / 154 / 116 | 33,846 → 35,080 (+3.5%) | 90 |

- **The coverage gain is small.** Most places inside the city carry no city tag, but they mostly share
  weather cells with places that do. By name, 99.5% (Mumbai) and 96.5% (Bengaluru) of the places inside
  the city already had weather.
- **The larger effect is where the requests go.** By name, 21 of Mumbai's 112 cells and 38 of Bengaluru's
  154 lay outside the city, behind places tagged with its name elsewhere. The boundary fetches the city's
  own cells instead. Both ways give the same number of cells in both cities; a separate count in SQL and
  h3 gave the same totals.
- **Found on the way:** `load_city` crashed on Nominatim's answer for Mumbai, a MultiPolygon (two parts),
  and dropped holes from single polygons. Fixed in `4b7e6b7` with a test that fails on the old code.

### 5.3 Latency in-process

[`bench/next_stop_latency.py`](bench/next_stop_latency.py): `rank_next_stops`, the function `next/` runs,
for the 200 dense and 200 sparse centers (section 2); no HTTP, auth or serialization. Radius 2,000 m (a new
user's walking distance), top 10, no user preferences, clock fixed at Saturday 19 Dec 2026, 13:00 and 21:00
IST. A new Postgres backend per area and clock, one warm-up pass, one measured pass of 200 calls. Database
time is measured around each query; the rest is Python (opening hours, scoring, sorting).

Finding: [cProfile](https://docs.python.org/3/library/profile.html) over 40 dense centers put a third of
the time in loading tags for every candidate (about 250), which only cuisine and dietary preferences use.
Fix `0e83912`: tags are loaded for every candidate only when the user has such preferences, otherwise for
the 10 returned places. A test pins it.

Milliseconds. Before `28fe9a9` ([result](bench/results/baseline/next_stop_latency.json)), after `0e83912`
([result](bench/results/next_stop_latency.json)):

| Area | Clock | Before p50 / p95 / p99 | After p50 / p95 / p99 | Database p50 | Python p50 | Candidates p50 (max) | Left out as closed, p50 |
|---|---|---|---|---|---|---|---|
| dense | 13:00 | 26.0 / 113.7 / 130.9 | 17.8 / 30.0 / 76.3 | 7.1 → 5.7 | 19.0 → 12.1 | 251.5 (500) | 1 |
| dense | 21:00 | 25.2 / 110.8 / 124.3 | 17.3 / 29.9 / 73.9 | 6.9 → 5.7 | 18.1 → 11.7 | 251.5 (500) | 51 |
| sparse | 13:00 | 5.2 / 7.2 / 8.7 | 5.0 / 6.7 / 7.8 | 3.0 → 3.0 | 2.2 → 2.2 | 0 (23) | 0 |
| sparse | 21:00 | 6.6 / 9.1 / 10.6 | 5.1 / 7.5 / 8.9 | 3.7 → 3.0 | 2.9 → 2.2 | 0 (23) | 0 |

- In dense areas p95 fell from 114 to 30 ms. Python is still most of the time: building about 250 place
  objects and checking their hours.
- The sparse centers have a median of 0 visitable places within 2 km (they were picked for having almost
  no places of any kind nearby), so the sparse rows measure an empty search.
- Weather or air quality was found for 7 of the 200 dense centers (the benchmark database has weather
  for Mumbai only), so the weather term rarely changed a score here. Its cost, two indexed lookups, is in
  every request's database time.
- With cuisine or dietary preferences, tags are still loaded for every candidate; that case was not
  measured.

### 5.4 HTTP load (k6)

`sh bench/k6_matrix.sh next` (same k6 script as section 3, `ENDPOINT=next`), commit `0e83912`, radius
2,000 m. It ran from 01:17 to 01:19 IST (Saturday). The server uses its own clock, so most places were
closed (typical restaurant hours end at 23:00): less scoring work than the 13:00 run in 5.3. Summary:
[`bench/results/k6_next_summary.txt`](bench/results/k6_next_summary.txt).

| Area | VUs | p50 | p95 | p99 | max | Failed | Throughput |
|---|---|---|---|---|---|---|---|
| dense | 1 | 20.8 ms | 33.7 ms | 86.1 ms | 399.5 ms | 0.00% | 41 req/s |
| sparse | 1 | 8.8 ms | 11.8 ms | 14.3 ms | 72.3 ms | 0.00% | 100 req/s |
| dense | 10 | 59.2 ms | 91.7 ms | 136.4 ms | 173.2 ms | 0.00% | 154 req/s |
| sparse | 10 | 26.6 ms | 35.7 ms | 44.5 ms | 55.4 ms | 0.00% | 358 req/s |

For comparison, `near/` at 1 km in dense areas with 10 VUs: p95 54.4 ms, 213 req/s (section 4.1).

## Not measured

- **Cold cache.** Every number is with warm Postgres buffers. The OS page cache sits in the Docker VM that
  also runs other projects' containers, so it was not dropped.
- **Other endpoints and the write path under load.** Only `near/` and `recommendations/next/` were load-tested.
- **Next stop in daytime over HTTP, and with preferences.** The k6 run in 5.4 was at night; the daytime figures
  are in-process only (5.3). Users with cuisine or dietary preferences were not measured.
- **One machine.** Everything ran on one laptop under Docker Desktop; absolute numbers will differ on a server.

## Reproduce

```sh
# 1. Data (787 MB download, not committed: bench/data/ is git-ignored). Geofabrik keeps dated
#    files for a limited time; a -latest extract is newer and gives different counts.
curl -LO https://download.geofabrik.de/asia/india/western-zone/western-zone-261217.osm.pbf
curl -LO https://download.geofabrik.de/asia/india/southern-zone/southern-zone-261217.osm.pbf
#    move both into bench/data/, then:
docker run --rm -v "$PWD/bench:/bench" python:3.12-slim sh -c \
  "apt-get update -qq && apt-get install -y -qq libexpat1 && pip install -q osmium==4.0.2 &&
   python /bench/osm_extract.py /bench/data/western-zone-261217.osm.pbf \
   /bench/data/southern-zone-261217.osm.pbf --bbox 60,5,100,40 --out /bench/data/osm_pois.json"

# 2. Stack: a separate database, then the API (gunicorn), Prometheus and Grafana
docker compose up -d postgres redis
docker compose exec postgres psql -U viaggio_user -d viaggio -c "CREATE DATABASE viaggio_bench"
docker compose --profile bench up -d --build
# manage.py runs under production settings, which need a secret key; the bench scripts make their own.
export BENCH_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(50))')"
docker compose exec -e DJANGO_SECRET_KEY="$BENCH_KEY" bench_api python manage.py shell -c "from apps.accounts.models import User; \
  u, _ = User.objects.get_or_create(email='bench@example.com', defaults={'username': 'bench'}); \
  u.set_password('bench-local-only'); u.save()"   # local-only login for k6

# 3. Benchmarks
docker compose exec bench_api python /bench/ingestion.py places --fixture /bench/data/osm_pois.json
docker compose exec bench_api python /bench/ingestion.py weather --city Mumbai
docker compose exec bench_api python /bench/ingestion.py air_quality --city Mumbai
docker compose exec postgres psql -U viaggio_user -d viaggio_bench -c "VACUUM ANALYZE places"
docker compose exec bench_api python /bench/nearby_latency.py centers
docker compose exec bench_api python /bench/nearby_latency.py run
docker compose exec bench_api python /bench/gist_planning.py
docker compose exec bench_api python /bench/knn_probe.py
sh bench/k6_matrix.sh

# 4. Next stop (section 5): boundaries (one Nominatim request each), then the scripts
docker compose exec -e DJANGO_SECRET_KEY="$BENCH_KEY" bench_api python manage.py load_city --name Mumbai --source nominatim
docker compose exec -e DJANGO_SECRET_KEY="$BENCH_KEY" bench_api python manage.py load_city --name Bengaluru --source nominatim
docker compose exec bench_api python /bench/opening_hours_coverage.py
docker compose exec bench_api python /bench/weather_coverage.py Mumbai Bengaluru
docker compose exec bench_api python /bench/next_stop_latency.py
sh bench/k6_matrix.sh next
```
