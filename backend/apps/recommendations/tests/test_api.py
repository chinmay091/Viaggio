"""
API tests for the recommendations endpoints (P4-F4).

Covers the F4 contract: JWT required on both endpoints, the sync path (200,
ranked items inline, scores in [0, 100], reasons present), top_n clamping,
the 151-candidate async threshold (202 + job_id), ``run_job`` completion /
failure / double-fire guard / 14-day prune (P4-D5), and the user-scoped job
poll endpoint (404 envelope for other users' / unknown / malformed ids).

Same Mumbai anchor (P4-D7); no network in tests; absolute imports only
(P3-F3 lesson).
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock
from urllib.parse import urlencode

import pytest
from django.contrib.gis.geos import Point
from django.utils import timezone

from apps.places.factories import ANCHOR_LAT, ANCHOR_LNG, PlaceFactory
from apps.recommendations.factories import (
    RecommendationFactory,
    RecommendationJobFactory,
)
from apps.recommendations.models import Recommendation, RecommendationJob
from apps.recommendations.tasks import run_job

pytestmark = pytest.mark.django_db

RECOMMENDATIONS_URL = "/api/v1/recommendations/"


@pytest.fixture
def authed_client(api_client, user):
    """DRF test client authenticated as a real user (force_authenticate)."""
    api_client.force_authenticate(user=user)
    return api_client


@pytest.fixture
def other_user(db):
    from apps.accounts.factories import UserFactory

    return UserFactory()


def assert_error_envelope(data):
    assert data["error"] is True
    assert isinstance(data["message"], str) and data["message"]
    assert isinstance(data["code"], str) and data["code"]
    assert "details" in data
    assert "correlation_id" in data


def create_url(lat=ANCHOR_LAT, lng=ANCHOR_LNG, radius_m=25000, top_n=None):
    """POST URL with the query-parameter contract (?lat=&lng=&radius_m=&top_n=)."""
    params = {"lat": lat, "lng": lng, "radius_m": radius_m}
    if top_n is not None:
        params["top_n"] = top_n
    return f"{RECOMMENDATIONS_URL}?{urlencode(params)}"


def job_url(job):
    return f"{RECOMMENDATIONS_URL}{job.pk}/"


class TestAuthentication:
    """Both recommendation endpoints are JWT-protected."""

    def test_post_requires_authentication(self, api_client):
        response = api_client.post(RECOMMENDATIONS_URL)

        assert response.status_code == 401
        assert_error_envelope(response.json())
        assert RecommendationJob.objects.count() == 0

    def test_get_requires_authentication(self, api_client):
        response = api_client.get(RECOMMENDATIONS_URL)

        assert response.status_code == 401
        assert_error_envelope(response.json())


class TestCreateValidation:
    """POST /recommendations/ — lat/lng/top_n validation (400 envelope)."""

    def test_malformed_lat_400(self, authed_client):
        response = authed_client.post(f"{RECOMMENDATIONS_URL}?lat=not-a-number&lng={ANCHOR_LNG}")

        assert response.status_code == 400
        assert_error_envelope(response.json())
        assert RecommendationJob.objects.count() == 0

    def test_out_of_range_lng_400(self, authed_client):
        response = authed_client.post(f"{RECOMMENDATIONS_URL}?lat={ANCHOR_LAT}&lng=200")

        assert response.status_code == 400
        assert_error_envelope(response.json())

    def test_missing_lat_lng_400(self, authed_client):
        response = authed_client.post(RECOMMENDATIONS_URL)

        assert response.status_code == 400
        assert_error_envelope(response.json())

    def test_invalid_top_n_400(self, authed_client):
        PlaceFactory.create_batch(3)

        response = authed_client.post(create_url(top_n="abc"))

        assert response.status_code == 400
        assert_error_envelope(response.json())
        assert RecommendationJob.objects.count() == 0


class TestSyncPath:
    """<= 150 candidates: 200 with the ranked items inline (P4-D4)."""

    def test_sync_path_returns_200_ranked_with_reasons(self, authed_client, user):
        # Within walking distance, so every place has a reason backed by data (its distance).
        places = [
            PlaceFactory(location=Point(ANCHOR_LNG + i * 0.001, ANCHOR_LAT, srid=4326)) for i in range(5)
        ]

        response = authed_client.post(create_url())

        assert response.status_code == 200
        data = response.json()
        job_data = data["job"]
        assert job_data["id"] is not None
        assert job_data["user"] == str(user.pk)
        assert job_data["status"] == "completed"
        assert job_data["provider"] == "rule_based"
        assert job_data["top_n"] == 10
        assert job_data["started_at"] is not None
        assert job_data["completed_at"] is not None

        recs = data["recommendations"]
        assert len(recs) == 5
        assert [r["rank"] for r in recs] == list(range(1, 6))
        scores = [Decimal(r["score"]) for r in recs]
        assert all(Decimal("0") <= s <= Decimal("100") for s in scores)
        assert scores == sorted(scores, reverse=True)
        assert all(r["reasons"] for r in recs)
        # No crowd data exists in this test, so nothing may claim a place is quieter than usual.
        assert not any("less busy than usual" in r["reasons"] for r in recs)
        assert {r["place"]["id"] for r in recs} == {str(p.pk) for p in places}
        assert all("location" in r["place"] and r["place"]["name"] for r in recs)

        job = RecommendationJob.objects.get(pk=job_data["id"])
        assert job.status == RecommendationJob.STATUS_COMPLETED
        assert Recommendation.objects.filter(job=job).count() == 5

    def test_top_n_clamped_to_25(self, authed_client):
        PlaceFactory.create_batch(30)

        response = authed_client.post(create_url(top_n=99))

        assert response.status_code == 200
        data = response.json()
        assert data["job"]["top_n"] == 25
        assert len(data["recommendations"]) == 25
        assert RecommendationJob.objects.get(pk=data["job"]["id"]).top_n == 25

    def test_no_candidates_returns_200_empty(self, authed_client):
        # Anchor the query far from every factory place (jitter is <= ~5.4 km).
        response = authed_client.post(create_url(lat=-33.8688, lng=151.2093))

        assert response.status_code == 200
        data = response.json()
        assert data["job"]["status"] == "completed"
        assert data["recommendations"] == []
        assert Recommendation.objects.count() == 0



class TestAsyncPath:
    """> 150 candidates: 202 + job_id, then run_job completes it (P4-D4)."""

    def test_async_threshold_returns_202_and_defers(self, authed_client, user):
        PlaceFactory.create_batch(151)  # minimal: no tags/photos

        with mock.patch("apps.recommendations.views.run_job.delay") as mock_delay:
            response = authed_client.post(create_url())

        assert response.status_code == 202
        data = response.json()
        mock_delay.assert_called_once()
        (queued_job_id,) = mock_delay.call_args[0]
        assert data["job_id"] == queued_job_id
        assert data["status"] == "pending"

        job = RecommendationJob.objects.get(pk=data["job_id"])
        assert job.user == user
        assert job.status == RecommendationJob.STATUS_PENDING
        assert Recommendation.objects.count() == 0

    def test_run_job_completes_async_job(self, user):
        PlaceFactory.create_batch(151)
        job = RecommendationJobFactory(
            user=user,
            status=RecommendationJob.STATUS_PENDING,
            lat=ANCHOR_LAT,
            lng=ANCHOR_LNG,
            radius_m=25000,
            top_n=10,
        )

        result = run_job(str(job.pk))

        assert result["status"] == "completed"
        job.refresh_from_db()
        assert job.status == RecommendationJob.STATUS_COMPLETED
        assert job.started_at is not None
        assert job.completed_at is not None
        items = list(Recommendation.objects.filter(job=job).order_by("rank"))
        assert items
        assert len(items) <= 10
        assert [item.rank for item in items] == list(range(1, len(items) + 1))
        assert all(item.score >= 0 and item.score <= 100 for item in items)

    def test_run_job_unknown_job_id(self):
        result = run_job(str(uuid.uuid4()))
        assert result == {"status": "skipped", "reason": "job_not_found"}

    def test_run_job_skips_non_pending_job(self, user):
        job = RecommendationJobFactory(
            user=user, status=RecommendationJob.STATUS_PROCESSING, started_at=timezone.now()
        )

        result = run_job(str(job.pk))

        assert result["status"] == "skipped"
        assert Recommendation.objects.filter(job=job).count() == 0



    def test_run_job_marks_failed_with_truncated_error(self, user):
        job = RecommendationJobFactory(user=user, status=RecommendationJob.STATUS_PENDING)

        with mock.patch(
            "apps.recommendations.tasks.fetch_candidates",
            side_effect=RuntimeError("boom" * 400),
        ):
            result = run_job(str(job.pk))

        job.refresh_from_db()
        assert job.status == RecommendationJob.STATUS_FAILED
        assert job.error.startswith("boom")
        assert len(job.error) == 500
        assert job.completed_at is not None
        assert result["status"] == "failed"
        assert Recommendation.objects.filter(job=job).count() == 0

    def test_run_job_prunes_old_terminal_jobs(self, user):
        # P4-D5: 14-day retention on completed/failed jobs (items cascade).
        old_job = RecommendationJobFactory(
            user=user,
            status=RecommendationJob.STATUS_COMPLETED,
            completed_at=timezone.now() - timedelta(days=15),
        )
        old_item = RecommendationFactory(job=old_job)
        keep_job = RecommendationJobFactory(
            user=user,
            status=RecommendationJob.STATUS_FAILED,
            completed_at=timezone.now() - timedelta(days=3),
            error="old but inside retention",
        )
        fresh = RecommendationJobFactory(
            user=user, status=RecommendationJob.STATUS_PENDING, started_at=None, completed_at=None
        )

        run_job(str(fresh.pk))

        assert not RecommendationJob.objects.filter(pk=old_job.pk).exists()
        assert not Recommendation.objects.filter(pk=old_item.pk).exists()
        assert RecommendationJob.objects.filter(pk=keep_job.pk).exists()
        fresh.refresh_from_db()
        assert fresh.status == RecommendationJob.STATUS_COMPLETED


class TestJobGet:
    """GET /recommendations/{job_id}/ — user-scoped polling (P4-D4)."""

    def test_get_completed_job_returns_items(self, authed_client, user):
        job = RecommendationJobFactory(user=user, status=RecommendationJob.STATUS_COMPLETED)
        # explicit ranks — factory-boy sequences are session-global (P3 lesson)
        for rank in (1, 2, 3):
            RecommendationFactory(job=job, rank=rank)

        response = authed_client.get(job_url(job))

        assert response.status_code == 200
        data = response.json()
        assert data["job"]["id"] == str(job.pk)
        assert data["job"]["status"] == "completed"
        assert len(data["recommendations"]) == 3
        assert [r["rank"] for r in data["recommendations"]] == [1, 2, 3]
        assert all(r["place"]["id"] for r in data["recommendations"])

    def test_get_failed_job_includes_error(self, authed_client, user):
        job = RecommendationJobFactory(
            user=user,
            status=RecommendationJob.STATUS_FAILED,
            error="scorer exploded",
            completed_at=timezone.now(),
        )

        response = authed_client.get(job_url(job))

        assert response.status_code == 200
        data = response.json()
        assert data["job"]["status"] == "failed"
        assert data["job"]["error"] == "scorer exploded"
        assert data["recommendations"] == []

    def test_get_pending_job_has_no_items(self, authed_client, user):
        job = RecommendationJobFactory(
            user=user, status=RecommendationJob.STATUS_PENDING, started_at=None, completed_at=None
        )

        response = authed_client.get(job_url(job))

        assert response.status_code == 200
        data = response.json()
        assert data["job"]["status"] == "pending"
        assert data["job"]["error"] == ""
        assert data["recommendations"] == []

    def test_get_other_users_job_404(self, authed_client, user, other_user):
        job = RecommendationJobFactory(user=other_user)

        response = authed_client.get(job_url(job))

        assert response.status_code == 404
        assert_error_envelope(response.json())

    def test_get_unknown_job_404(self, authed_client):
        response = authed_client.get(f"{RECOMMENDATIONS_URL}{uuid.uuid4()}/")

        assert response.status_code == 404
        assert_error_envelope(response.json())

    def test_get_malformed_job_id_404(self, authed_client):
        response = authed_client.get(f"{RECOMMENDATIONS_URL}not-a-uuid/")

        assert response.status_code == 404
        assert_error_envelope(response.json())

