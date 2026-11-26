"""
Factory-boy factories for the recommendations app (P4-F1).

All synthetic jobs are anchored on the Mumbai anchor (18.94 / 72.835, P4-D7).
"""

from decimal import Decimal

import factory
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.places.factories import ANCHOR_LAT, ANCHOR_LNG, PlaceFactory

from .models import Recommendation, RecommendationJob, UserInteraction


class RecommendationJobFactory(factory.django.DjangoModelFactory):
    """Recommendation run factory (Mumbai anchor, status completed)."""

    class Meta:
        model = RecommendationJob

    user = factory.SubFactory(UserFactory)
    session_id = ""
    lat = ANCHOR_LAT
    lng = ANCHOR_LNG
    radius_m = 2000
    provider = "rule_based"
    top_n = 10
    status = RecommendationJob.STATUS_COMPLETED
    started_at = factory.LazyFunction(timezone.now)
    completed_at = factory.LazyFunction(timezone.now)
    error = ""


class RecommendationFactory(factory.django.DjangoModelFactory):
    """Ranked recommendation item factory (explicit rank)."""

    class Meta:
        model = Recommendation

    job = factory.SubFactory(RecommendationJobFactory)
    place = factory.SubFactory(PlaceFactory)
    rank = factory.Sequence(lambda n: n + 1)
    score = Decimal("75.00")
    reasons = factory.LazyFunction(list)


class UserInteractionFactory(factory.django.DjangoModelFactory):
    """User interaction factory (default type view)."""

    class Meta:
        model = UserInteraction

    user = factory.SubFactory(UserFactory)
    place = factory.SubFactory(PlaceFactory)
    interaction_type = UserInteraction.TYPE_VIEW
    metadata = factory.LazyFunction(dict)
