"""
Places ingestion guarantees (see INGESTION.md):

- the same job delivered twice runs once;
- re-running the same input as a new job writes nothing;
- two overlapping jobs for the same provider produce no extra rows;
- without the lock, the unique constraint and the per-batch transaction still
  prevent duplicates and orphans (one run fails instead);
- a run that dies halfway leaves whole batches only, and a re-run completes it.
"""

import json
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from django.db import IntegrityError, connections, transaction

from apps.ingestion.models import IngestionJob
from apps.ingestion.providers import base
from apps.ingestion.providers.base import Region
from apps.ingestion.providers.osm import OSMProvider
from apps.ingestion.tasks import run_ingestion_job
from apps.places.models import Place, PlaceSource

N = 1200  # three batches of 500, 500 and 200


def osm_elements(n: int = N, suffix: str = "") -> list[dict]:
    return [
        {
            "type": "node",
            "id": i,
            "lat": 18.90 + (i % 100) * 0.001,
            "lon": 72.80 + (i // 100) * 0.001,
            "tags": {"name": f"Place {i}{suffix}", "amenity": "cafe"},
        }
        for i in range(n)
    ]


@pytest.fixture
def fixture_region(tmp_path):
    path = tmp_path / "osm.json"
    path.write_text(json.dumps({"elements": osm_elements()}), encoding="utf-8")
    return f"fixture:{path}|city:Mumbai"


def new_job(region: str) -> IngestionJob:
    return IngestionJob.objects.create(provider=PlaceSource.OSM, region=region, status="pending")


def orphan_places() -> int:
    return Place.objects.filter(sources__isnull=True).count()


def run_in_threads(*targets) -> list:
    """Start the targets together; return each one's result or exception."""
    barrier = threading.Barrier(len(targets))
    outcomes: list = [None] * len(targets)

    def wrap(i, target):
        try:
            barrier.wait(timeout=30)
            outcomes[i] = target()
        except Exception as exc:
            outcomes[i] = exc
        finally:
            connections.close_all()  # this thread's connection; lets the test DB be dropped

    threads = [threading.Thread(target=wrap, args=(i, t)) for i, t in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    return outcomes


@pytest.mark.django_db
class TestSequential:
    def test_same_job_delivered_twice_runs_once(self, fixture_region):
        job = new_job(fixture_region)
        first = run_ingestion_job(str(job.pk))
        second = run_ingestion_job(str(job.pk))  # broker redelivery of the same message

        assert first["status"] == "completed" and first["created"] == N
        assert second == {"status": "skipped"}
        assert Place.objects.count() == PlaceSource.objects.count() == N

    def test_same_input_as_a_new_job_writes_nothing(self, fixture_region):
        run_ingestion_job(str(new_job(fixture_region).pk))
        rerun = new_job(fixture_region)
        result = run_ingestion_job(str(rerun.pk))

        rerun.refresh_from_db()
        assert (result["created"], result["updated"], result["unchanged"]) == (0, 0, N)
        assert (rerun.created_records, rerun.unchanged_records, rerun.processed_records) == (0, N, N)
        assert Place.objects.count() == PlaceSource.objects.count() == N

    def test_run_that_dies_halfway_keeps_whole_batches_and_rerun_completes(self, fixture_region, monkeypatch):
        real_bulk_create = PlaceSource.objects.bulk_create
        calls = {"n": 0}

        def dies_on_second_batch(objs, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("worker lost")
            return real_bulk_create(objs, *args, **kwargs)

        job = new_job(fixture_region)
        monkeypatch.setattr(PlaceSource.objects, "bulk_create", dies_on_second_batch)
        with pytest.raises(RuntimeError, match="worker lost"):
            run_ingestion_job(str(job.pk))
        monkeypatch.undo()

        job.refresh_from_db()
        assert job.status == "failed"
        # Batch 1 committed whole; batch 2 rolled back with its places.
        assert Place.objects.count() == PlaceSource.objects.count() == 500
        assert orphan_places() == 0

        result = run_ingestion_job(str(job.pk))  # retry of the failed job
        job.refresh_from_db()
        assert job.status == "completed"
        assert (result["created"], result["unchanged"]) == (N - 500, 500)
        assert Place.objects.count() == PlaceSource.objects.count() == N
        assert orphan_places() == 0


@pytest.mark.django_db(transaction=True)
class TestOverlappingRuns:
    def test_two_jobs_at_once_produce_no_extra_rows(self, fixture_region):
        a, b = new_job(fixture_region), new_job(fixture_region)
        outcomes = run_in_threads(
            lambda: run_ingestion_job(str(a.pk)),
            lambda: run_ingestion_job(str(b.pk)),
        )

        assert all(isinstance(o, dict) and o["status"] == "completed" for o in outcomes), outcomes
        assert Place.objects.count() == PlaceSource.objects.count() == N
        assert orphan_places() == 0
        # One job created everything; the other found it all unchanged.
        assert sorted(o["created"] for o in outcomes) == [0, N]
        assert sorted(o["unchanged"] for o in outcomes) == [0, N]

    def test_without_the_lock_the_constraint_and_batch_transaction_still_hold(self, monkeypatch):
        """
        Remove the advisory lock and force both runs to read "nothing exists yet"
        before either writes. The unique constraint rejects the second insert and
        its whole batch rolls back: one run fails, nothing is duplicated or orphaned.
        """
        monkeypatch.setattr(base, "provider_lock", lambda provider: nullcontext())
        both_have_read = threading.Barrier(2, timeout=30)

        def atomic_after_both_read(*args, **kwargs):
            both_have_read.wait()
            return transaction.atomic(*args, **kwargs)

        monkeypatch.setattr(base, "transaction", SimpleNamespace(atomic=atomic_after_both_read))
        elements = {f"node/{e['id']}": e for e in osm_elements(300)}
        region = Region(city="Mumbai")

        outcomes = run_in_threads(
            lambda: OSMProvider().upsert(region, elements, log=lambda *a: None),
            lambda: OSMProvider().upsert(region, elements, log=lambda *a: None),
        )

        failures = [o for o in outcomes if isinstance(o, Exception)]
        assert len(failures) == 1 and isinstance(failures[0], IntegrityError), outcomes
        assert Place.objects.count() == PlaceSource.objects.count() == 300
        assert orphan_places() == 0
