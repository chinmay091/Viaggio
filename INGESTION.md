# Ingestion guarantees

Viaggio runs three ingestion jobs. For each one, this page gives the idempotency key, what
happens when runs overlap or a run fails halfway, and the test that checks it.

| Job | Source | Trigger | Rows |
|---|---|---|---|
| Places | OpenStreetMap: Overpass API, or an extract file | `manage.py ingest_places` (Celery task `ingestion.run_job`) | `places` + `place_sources` |
| Weather | Open-Meteo forecast API | Celery Beat, hourly at :05 | `geo_weatherdata` |
| Air quality | Open-Meteo air-quality API | Celery Beat, every 6 h | `geo_airqualitydata` |

## Places

**Idempotency key:** `place_sources (provider, provider_id)`, unique constraint
`uniq_place_source_provider_id`. For OpenStreetMap the id is `<type>/<id>`, for example
`node/123`. OSM ids are stable, so the same object always maps to the same row.

**Write path** ([`providers/base.py`](backend/apps/ingestion/providers/base.py)). Features are
processed in batches of 500. For each batch the job looks up the existing sources for those ids,
then in one transaction:

- creates a `Place` and its `PlaceSource` for new ids;
- updates the mapped fields of places whose data changed;
- skips places whose data is identical (counted as `unchanged`, nothing written).

The slug of a new place is its name plus a hash of `(provider, provider_id)`. It is deterministic,
needs no query per row, and fits the 50-character column.

**Same job delivered twice.** Celery can deliver a message more than once. `IngestionJob.mark_running`
is a conditional `UPDATE ... WHERE status IN ('pending', 'failed')`, so only one delivery runs;
the other returns `skipped`.

**Overlapping runs.** Two different jobs for the same provider (any regions, since regions can
share places) take a Postgres advisory lock, `pg_advisory_lock(crc32('ingestion:<PROVIDER>'))`,
for the whole write. The second job waits, then finds every place `unchanged`. If the lock were
missing, the unique constraints on `place_sources (provider, provider_id)` and `places (slug)`
reject the second insert and its batch rolls back. One job then fails, and nothing is duplicated.

**Fetch failures** ([`providers/osm.py`](backend/apps/ingestion/providers/osm.py)). Each 0.1°
tile gets 3 attempts, 5 s and 30 s apart (longer if Overpass sends `Retry-After`). These count as
a failed attempt: HTTP 429 or 5xx, a timeout, a body that is not JSON (Overpass sometimes returns
an HTML error page with status 200), and a JSON body whose `remark` reports a runtime error
(Overpass returns partial data that way when a query times out). A tile that fails 3 times is
written to the job's `error_log` and skipped. The job still completes, with `error_count` set.
Running the job again fetches that tile.

**A run that dies halfway.**

| How it dies | Data | Job row | Recovery |
|---|---|---|---|
| An exception (database error, bug) | Committed batches stay, each complete. The current batch is rolled back, so there is never a place without its source | `failed`; Celery retries up to 2 times, 30 s apart | The retry starts from the first feature. Committed rows come back `unchanged` |
| The worker process is killed (OOM, SIGKILL) | Same as above | Stays `running`, and the Celery message is gone (Celery acknowledges on receipt by default) | Not automatic: create a new job for the same region. That is safe for the same reasons |

**Limits.** Places removed from OSM are not deactivated. A completed job can be missing tiles;
`error_count` says how many.

## Weather and air quality

**Idempotency key:** `(h3_index, timestamp, source)`, one row per H3 resolution-7 cell, hour
and provider. Unique constraints `uniq_geo_weather_h3_ts_src` and `uniq_geo_aq_h3_ts_src`.

**Which cells:** those of the active places inside the city's boundary when one is loaded
(`load_city`), otherwise those of the places whose `city` equals the configured name. Measured on
Mumbai and Bengaluru: [BENCHMARKS.md, section 5.2](BENCHMARKS.md#52-weather-coverage-city-name-or-city-boundary).

Until 18 Dec 2026 the weather key also contained `is_forecast`, which is computed from the clock
(`timestamp > now`). When an hour passed, the next run stored a second row for that hour. The dev
database had 104 rows for 96 keys. Migration `geo.0005` removes the duplicates (it keeps the newest
row) and replaces the key. `is_forecast` is now an ordinary column that the upsert updates.

**Write path** ([`geo/services.py`](backend/apps/geo/services.py)). All HTTP requests for a city
run first. Only when every one has succeeded does the job write, in one transaction:

```sql
INSERT INTO geo_weatherdata AS t (...) VALUES (...)
ON CONFLICT (h3_index, timestamp, source) DO UPDATE SET ...
WHERE (t.temperature_c, ...) IS DISTINCT FROM (EXCLUDED.temperature_c, ...)
```

followed by the 14-day prune. A row whose values did not change is not rewritten. Rows are sorted
by key, so two overlapping runs lock rows in the same order and cannot deadlock.

**Overlapping runs.** The second run's insert waits on the first run's row locks. After the first
commits, it finds the rows identical and writes nothing. No extra lock is needed.

**Retries** ([`common/http.py`](backend/apps/common/http.py)). Connection errors, read timeouts
(30 s), HTTP 429 and 5xx are retried 3 times with 2 s, 4 s and 8 s waits; `Retry-After` is
honoured. After that the run fails.

**Partial responses.** These raise `PartialResponseError` and nothing is written:

- fewer locations in the response than were requested;
- hourly arrays shorter than the list of hours.

Null values inside complete arrays are expected. A weather hour with any null metric is skipped.
For air quality, nulls are stored, and an hour where every pollutant is null (outside the model's
coverage) is dropped.

**A run that dies halfway.** Before the write, nothing has been written. During the write, the
transaction rolls back. Either way the next scheduled run (within 1 h for weather, 6 h for air
quality) fetches the full window again. If one city fails, the task still runs the other cities,
then fails with the list of failed cities.

**Fixed on 18 Dec 2026:**

- With more than one cell per request, every cell received the last location's air-quality values.
- Open-Meteo reports carbon monoxide in µg/m³, and Mumbai's forecast reached 1,108. The
  `numeric(5,2)` columns (maximum 999.99) would have failed the whole insert. They are now
  `numeric(8,2)`.

## Tests

| Guarantee | Test |
|---|---|
| Same places job delivered twice runs once | `ingestion/tests/test_places_guarantees.py::TestSequential::test_same_job_delivered_twice_runs_once` |
| Identical re-run writes nothing (places) | `test_places_guarantees.py::TestSequential::test_same_input_as_a_new_job_writes_nothing`, `test_osm_provider.py::TestOSMFixtureUpsert::test_identical_rerun_writes_nothing` |
| Two places jobs at once: no extra rows | `test_places_guarantees.py::TestOverlappingRuns::test_two_jobs_at_once_produce_no_extra_rows` |
| Without the lock, constraint + batch transaction still hold | `test_places_guarantees.py::TestOverlappingRuns::test_without_the_lock_the_constraint_and_batch_transaction_still_hold` |
| Places run dies halfway, re-run completes | `test_places_guarantees.py::TestSequential::test_run_that_dies_halfway_keeps_whole_batches_and_rerun_completes` |
| Overpass 429, 504, timeout, HTML error page, partial `remark` | `ingestion/tests/test_osm_provider.py::TestOverpassLive` (real HTTP, scripted local server) |
| Weather/AQ identical re-run writes nothing | `geo/tests/test_ingestion_guarantees.py::TestWeather::test_identical_rerun_writes_nothing`, `TestAirQuality::test_identical_rerun_writes_nothing` |
| An hour passing updates instead of duplicating | `test_ingestion_guarantees.py::TestWeather::test_hour_passing_updates_the_row_instead_of_adding_one` |
| Two weather / AQ runs at once: no extra rows | `test_ingestion_guarantees.py::TestOverlappingRuns` |
| Missing location, truncated arrays, failed variable: nothing written | `test_ingestion_guarantees.py::TestWeather::test_missing_location_writes_nothing`, `test_truncated_hourly_arrays_write_nothing`, `TestAirQuality::test_one_variable_failing_writes_nothing` |
| Open-Meteo 429, timeout, persistent 503 | `test_ingestion_guarantees.py::TestOverRealHTTP` (real HTTP, scripted local server) |
| Each cell keeps its own values; CO above 999 | `test_ingestion_guarantees.py::TestAirQuality` |
| One city failing does not stop the others | `test_ingestion_guarantees.py::TestWeather::test_one_city_failing_does_not_stop_the_others` |

### The overlap test fails without the lock

To check that `test_two_jobs_at_once_produce_no_extra_rows` really detects the race, the body of
`provider_lock` was replaced with a bare `yield` and the test was run 5 times. It failed 5 times
out of 5:

```text
E       AssertionError: [IntegrityError('duplicate key value violates unique constraint "places_slug_key"
E         DETAIL:  Key (slug)=(place-0-d3f7f2da27) already exists.'), {'status': 'completed', 'city_assignment': [], 'created': 1200, 'updated': 0, ...}]
```

Both jobs read "nothing exists yet" and inserted the same places. The deterministic slug made the
second insert fail on `places_slug_key`, and its batch rolled back, so no duplicates were stored.
With the lock restored, the test passes. `test_without_the_lock_the_constraint_and_batch_transaction_still_hold`
keeps that failure mode in the suite: it removes the lock and forces the interleaving with a barrier.

## Measured

On 482,645 OpenStreetMap places, a first run created every place in 268 s and an identical second
run wrote nothing, by Postgres's own row counters; the same holds for 5,376 weather and 5,376
air-quality rows. Method and numbers: [BENCHMARKS.md, section 1](BENCHMARKS.md#1-ingestion).
