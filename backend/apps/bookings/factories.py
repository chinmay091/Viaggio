"""
Factory-boy factories for the bookings app (P5-F1).

``ReservationFactory`` defaults to a fresh PENDING hold that expires
``VIAGGIO_HOLD_MINUTES`` from now (P5-D2). All timestamps use ``timezone.now``
via ``LazyFunction`` so frozen-time tests can override them explicitly.
"""

import uuid
from decimal import Decimal
from datetime import timedelta

import factory
from django.conf import settings
from django.utils import timezone

from apps.accounts.factories import UserFactory

from .models import IdempotencyKey, Payment, Reservation


class ReservationFactory(factory.django.DjangoModelFactory):
    """A PENDING reservation; ``expires_at`` = now + VIAGGIO_HOLD_MINUTES."""

    class Meta:
        model = Reservation

    user = factory.SubFactory(UserFactory)
    reservation_type = Reservation.TYPE_RESTAURANT
    status = Reservation.STATUS_PENDING
    idempotency_key = None
    total_amount = Decimal("0.00")
    currency = "INR"
    held_at = factory.LazyFunction(timezone.now)
    expires_at = factory.LazyFunction(
        lambda: timezone.now() + timedelta(minutes=settings.VIAGGIO_HOLD_MINUTES)
    )
    confirmed_at = None
    cancelled_at = None
    cancellation_reason = None
    version = 0


class PaymentFactory(factory.django.DjangoModelFactory):
    """A simulated, successful payment stub (P5-D7)."""

    class Meta:
        model = Payment

    reservation = factory.SubFactory(ReservationFactory)
    amount = Decimal("0.00")
    currency = "INR"
    payment_method = Payment.METHOD_SIMULATED
    status = Payment.STATUS_SUCCESS
    provider_transaction_id = factory.LazyFunction(lambda: "sim-" + uuid.uuid4().hex[:12])
    attempted_at = factory.LazyFunction(timezone.now)
    completed_at = factory.LazyFunction(timezone.now)
    failure_reason = None
    metadata = factory.LazyFunction(dict)


class IdempotencyKeyFactory(factory.django.DjangoModelFactory):
    """A stored idempotency key (24 h TTL)."""

    class Meta:
        model = IdempotencyKey

    key = factory.Sequence(lambda n: f"test-key-{n}")
    user = factory.SubFactory(UserFactory)
    endpoint = "/api/v1/bookings/restaurant/"
    method = "POST"
    status_code = 201
    response_body = factory.LazyFunction(dict)
    created_at = factory.LazyFunction(timezone.now)
    expires_at = factory.LazyFunction(lambda: timezone.now() + timedelta(hours=24))
