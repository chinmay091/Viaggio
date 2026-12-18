"""
Scale + concurrency hardening for the recommendations pipeline (P4-F5).

Two hermetic proxies for the production shape (P2-F7 / P3-F9 precedent):

1. a full ``run_job`` run over 150 candidate places (the sync/async
   threshold, P4-D4) must finish < 15 s in-container — the scorer is the
   per-job cost and the pulse lookup runs once per job (P4-F2, risk #1);
2. a Celery double-fire of ``run_job`` on one job: exactly one
   claim (conditional pending -> processing, P2-F3b pattern) wins and
   persists items, the other skips, and the unique ``(job_id, rank)``
   constraint (P4-D1) holds (risk #3).
"""

import threading
import time

import pytest
from django.db import connections

from apps.places.factories import ANCHOR_LAT, ANCHOR_LNG, PlaceFactory
from apps.recommendations.factories import RecommendationJobFactory
from apps.recommendations.models import Recommendation, RecommendationJob
from apps.recommendations.tasks import run_job

pytestmark = pytest.mark.django_db


class TestScoringScale:
    """150-candidate job (the P4-D4 threshold) completes < 15 s in-container."""

    def test_150_candidates_full_job_under_15s(self, user):
        PlaceFactory.create_batch(150)  # minimal: no tags/photos
        job = RecommendationJobFactory(
            user=user,
            status=RecommendationJob.STATUS_PENDING,
            lat=ANCHOR_LAT,
            lng=ANCHOR_LNG,
            radius_m=25000,
        )

        start = time.monotonic()
        result = run_job(str(job.pk))
        elapsed = time.monotonic() - start

        assert elapsed < 15, f"150-candidate job took {elapsed:.1f}s (budget 15s)"
        assert result["status"] == "completed"
        job.refresh_from_db()
        assert job.status == RecommendationJob.STATUS_COMPLETED
        assert Recommendation.objects.filter(job=job).count() == job.top_n


class TestDoubleRunConcurrency:
    """Two threads racing one pending job: exactly one claim wins (risk #3)."""

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_double_run_single_winner(self, user):
        """
        transaction=True so both threads' connections see the job + places
        (P2-F3b / P3-F9 precedent).
        """
        PlaceFactory.create_batch(5)  # minimal: no tags/photos
        job = RecommendationJobFactory(
            user=user,
            status=RecommendationJob.STATUS_PENDING,
            lat=ANCHOR_LAT,
            lng=ANCHOR_LNG,
            radius_m=25000,
        )
        barrier = threading.Barrier(2)
        outcomes: list = []

        def worker():
            try:
                barrier.wait(timeout=30)
                outcomes.append(run_job(str(job.pk)))
            except Exception as exc:  # pragma: no cover - test harness
                outcomes.append(exc)
            finally:
                connections.close_all()  # this thread's connection; lets the test DB be dropped

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)

        assert all(isinstance(o, dict) for o in outcomes), f"thread raised: {outcomes}"
        assert sorted(o["status"] for o in outcomes) == ["completed", "skipped"]

        job.refresh_from_db()
        assert job.status == RecommendationJob.STATUS_COMPLETED
        ranks = [item.rank for item in Recommendation.objects.filter(job=job).order_by("rank")]
        assert len(ranks) == len(set(ranks)), "unique (job_id, rank) violated"
        assert ranks == list(range(1, len(ranks) + 1))
