"""
Factory-boy factories for the bookings app (P5-F1).

``ReservationFactory`` defaults to a fresh PENDING hold that expires
``VIAGGIO_HOLD_MINUTES`` from now (P5-D2). All timestamps use ``timezone.now``
via ``LazyFunction`` so frozen-time tests can override them explicitly.
"""

import uuid
from datetime import time
from datetime import timedelta
from decimal import Decimal

import factory
from django.conf import settings
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.hotels.factories import HotelFactory, RoomFactory, RoomTypeFactory
from apps.restaurants.factories import RestaurantFactory, TableFactory

from .models import (
    HotelReservation,
    IdempotencyKey,
    Payment,
    Reservation,
    RestaurantReservation,
)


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


class RestaurantReservationFactory(factory.django.DjangoModelFactory):
    """
    Restaurant slot submodel (P5-D3): PENDING reservation on a single table,
    12:00–13:30 by default. ``tables`` takes an explicit list or creates one.
    """

    class Meta:
        model = RestaurantReservation

    reservation = factory.SubFactory(
        ReservationFactory, reservation_type=Reservation.TYPE_RESTAURANT
    )
    restaurant = factory.SubFactory(RestaurantFactory)
    party_size = 2
    date = factory.LazyFunction(lambda: timezone.now().date())
    time_slot_start = time(12, 0)
    time_slot_end = time(13, 30)
    special_requests = ""

    @factory.post_generation
    def tables(self, create, extracted, **kwargs):
        if create:
            tables = list(extracted) if extracted else [TableFactory(restaurant=self.restaurant)]
            self.tables.set(tables)


class HotelReservationFactory(factory.django.DjangoModelFactory):
    """
    Hotel stay submodel (P5-D5): PENDING reservation for two nights starting
    tomorrow on a single room.
    """

    class Meta:
        model = HotelReservation

    reservation = factory.SubFactory(
        ReservationFactory, reservation_type=Reservation.TYPE_HOTEL
    )
    hotel = factory.SubFactory(HotelFactory)
    room_type = factory.SubFactory(RoomTypeFactory)
    room = factory.LazyAttribute(lambda o: RoomFactory(room_type=o.room_type))
    check_in_date = factory.LazyFunction(lambda: timezone.now().date() + timedelta(days=1))
    check_out_date = factory.LazyAttribute(lambda o: o.check_in_date + timedelta(days=2))
    guests = 2
    special_requests = ""
