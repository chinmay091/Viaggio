"""
Tests for recommendations models (P4-F1).

Covers RecommendationJob (AuditModel/UUID, user- or session-scoped, status choices),
Recommendation (BigAutoField, unique (job, rank), cascades), and
UserInteraction (BigAutoField, type choices, metadata default).
"""

import uuid
from decimal import Decimal

import pytest
from django.contrib.admin import site
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.places.factories import PlaceFactory
from apps.places.models import Place
from apps.recommendations.admin import (
    RecommendationAdmin,
    RecommendationJobAdmin,
    UserInteractionAdmin,
)
from apps.recommendations.factories import (
    RecommendationFactory,
    RecommendationJobFactory,
    UserInteractionFactory,
)
from apps.recommendations.models import Recommendation, RecommendationJob, UserInteraction

pytestmark = pytest.mark.django_db


class TestRecommendationJobModel:
    def test_creation_and_defaults(self):
        """RecommendationJob uses UUID PK, audit timestamps, and job defaults."""
        job = RecommendationJobFactory()

        assert isinstance(job.id, uuid.UUID)
        assert job.user is not None
        assert job.status == RecommendationJob.STATUS_COMPLETED  # factory default
        assert job.provider == "rule_based"
        assert job.top_n == 10
        assert job.lat == pytest.approx(18.94)
        assert job.lng == pytest.approx(72.835)
        assert job.created_at is not None
        assert job.updated_at is not None
        assert "pending" not in str(job)

    def test_pending_job_defaults(self):
        """A fresh job starts pending with no run timestamps and no error."""
        job = RecommendationJob.objects.create(lat=18.94, lng=72.835, radius_m=1000)

        assert job.status == RecommendationJob.STATUS_PENDING
        assert job.started_at is None
        assert job.completed_at is None
        assert job.error == ""

    def test_status_choices_validation(self):
        """Invalid status fails full_clean."""
        job = RecommendationJob(lat=18.94, lng=72.835, radius_m=1000, status="bogus")
        with pytest.raises(ValidationError):
            job.full_clean()

    def test_session_scoped_job_persists(self):
        """user=None + session_id set is a valid (anonymous) job."""
        job = RecommendationJobFactory(
            user=None,
            session_id="sess-abc123",
            status=RecommendationJob.STATUS_PENDING,
        )
        reloaded = RecommendationJob.objects.get(pk=job.pk)

        assert reloaded.user is None
        assert reloaded.session_id == "sess-abc123"


class TestRecommendationModel:
    def test_creation_and_defaults(self):
        """Recommendation uses BigAutoField PK and stores rank/score/reasons."""
        item = RecommendationFactory()

        assert isinstance(item.id, int)
        assert item.rank >= 1
        assert isinstance(item.score, Decimal)
        assert isinstance(item.reasons, list)
        assert item.reasons == []

    def test_rank_unique_per_job(self):
        """(job, rank) is unique — a duplicate rank on one job violates the constraint."""
        job = RecommendationJobFactory()
        place = PlaceFactory()
        Recommendation.objects.create(
            job=job, place=place, rank=1, score=Decimal("10.00"), reasons=[]
        )

        with pytest.raises(IntegrityError):
            with transaction.atomic():
                Recommendation.objects.create(
                    job=job, place=place, rank=1, score=Decimal("11.00"), reasons=[]
                )

    def test_same_rank_across_jobs_allowed(self):
        """The same rank value is fine on different jobs."""
        job_a = RecommendationJobFactory()
        job_b = RecommendationJobFactory()
        a = Recommendation.objects.create(
            job=job_a, place=PlaceFactory(), rank=1, score=Decimal("10.00"), reasons=[]
        )
        b = Recommendation.objects.create(
            job=job_b, place=PlaceFactory(), rank=1, score=Decimal("20.00"), reasons=[]
        )

        assert a.rank == b.rank == 1

    def test_cascade_delete_job(self):
        """Deleting a job removes all its items."""
        item = RecommendationFactory()
        job_id = item.job_id

        RecommendationJob.objects.get(pk=job_id).delete()
        assert not Recommendation.objects.filter(pk=item.pk).exists()

    def test_cascade_delete_place(self):
        """Deleting a place removes its recommendation items."""
        item = RecommendationFactory()
        place_id = item.place_id

        Place.objects.get(pk=place_id).delete()
        assert not Recommendation.objects.filter(pk=item.pk).exists()


class TestUserInteractionModel:
    def test_creation_and_defaults(self):
        """UserInteraction uses BigAutoField PK and defaults metadata to {}."""
        interaction = UserInteractionFactory()

        assert isinstance(interaction.id, int)
        assert interaction.interaction_type == UserInteraction.TYPE_VIEW
        assert interaction.metadata == {}
        assert interaction.created_at is not None

    def test_type_choices_validation(self):
        """Invalid interaction type fails full_clean; all six types are valid."""
        valid = {
            UserInteraction.TYPE_VIEW,
            UserInteraction.TYPE_SEARCH_CLICK,
            UserInteraction.TYPE_SAVE,
            UserInteraction.TYPE_UNSAVE,
            UserInteraction.TYPE_BOOK,
            UserInteraction.TYPE_REVIEW,
        }
        assert valid == {"view", "search_click", "save", "unsave", "book", "review"}

        bad = UserInteraction(
            user=UserInteractionFactory().user,
            place=PlaceFactory(),
            interaction_type="bogus",
        )
        with pytest.raises(ValidationError):
            bad.full_clean()

    def test_cascade_delete_user_and_place(self):
        """Deleting the user or the place removes the interaction."""
        interaction = UserInteractionFactory()
        user_id, place_id = interaction.user_id, interaction.place_id

        from apps.accounts.models import User

        User.objects.get(pk=user_id).delete()
        assert not UserInteraction.objects.filter(pk=interaction.pk).exists()

        other = UserInteractionFactory()
        other_place_id = other.place_id
        Place.objects.get(pk=other_place_id).delete()
        assert not UserInteraction.objects.filter(pk=other.pk).exists()
        # the first place id is still valid (only user deleted above)
        assert Place.objects.filter(pk=place_id).exists()


class TestAdminRegistration:
    def test_all_models_registered(self):
        """All three models are registered on the admin site (P4-F1 smoke)."""
        assert isinstance(site._registry[RecommendationJob], RecommendationJobAdmin)
        assert isinstance(site._registry[Recommendation], RecommendationAdmin)
        assert isinstance(site._registry[UserInteraction], UserInteractionAdmin)
