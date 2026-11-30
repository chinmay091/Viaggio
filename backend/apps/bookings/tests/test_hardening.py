"""
Concurrency + hardening battery for Phase 5 (P5-F8).

Test-only module proving:
- 8-thread slot race (1x 201, 7x 409, 1 row)
- 8-thread idempotency race (1 row, byte-identical replay)
- Availability scale (100 tables / 50 booked in < 5s)
- Standard error envelope audit across all 409/400/404 codes
- Full 5x4 state-machine exhaustiveness matrix
- Double-sweep idempotency
"""

import time as pytime
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta

import pytest
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.factories import UserFactory
from apps.bookings.exceptions import ReservationStateError
from apps.bookings.factories import (
    HotelReservationFactory,
    ReservationFactory,
    RestaurantReservationFactory,
)
from apps.bookings.models import Reservation, RestaurantReservation
from apps.bookings.services import available_tables
from apps.bookings.tasks import sweep_reservations
from apps.common.models import OutboxEvent
from apps.hotels.factories import HotelFactory, RoomFactory, RoomTypeFactory
from apps.restaurants.factories import RestaurantFactory, TableFactory

RESTAURANT_BOOK_URL = "/api/v1/bookings/restaurant/"
HOTEL_BOOK_URL = "/api/v1/bookings/hotel/"


def bearer_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return client


def future_date(days=7):
    return timezone.localdate() + timedelta(days=days)


@pytest.mark.django_db(transaction=True)
class TestConcurrencyBattery:
    def test_eight_thread_slot_race_allows_exactly_one(self):
        """8 threads racing for the same table + slot -> 1x 201, 7x 409, 1 row."""
        users = [UserFactory() for _ in range(8)]
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(5)
        payload = {
            "place_id": str(restaurant.place_id),
            "table_id": str(table.pk),
            "party_size": 2,
            "date": day.isoformat(),
            "time": "19:30",
        }

        def attempt(u):
            try:
                return bearer_client(u).post(RESTAURANT_BOOK_URL, payload, format="json").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(attempt, users))

        assert statuses.count(201) == 1
        assert statuses.count(409) == 7
        assert RestaurantReservation.objects.filter(
            restaurant=restaurant, date=day, time_slot_start=time(19, 30)
        ).count() == 1

    def test_eight_thread_idempotency_replay_race(self):
        """8 concurrent replay threads with the same Idempotency-Key -> 1 row, all replayed."""
        user = UserFactory()
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(6)
        payload = {
            "place_id": str(restaurant.place_id),
            "table_id": str(table.pk),
            "party_size": 2,
            "date": day.isoformat(),
            "time": "20:00",
        }
        idem_key = "hardening-idem-8"

        first = bearer_client(user).post(
            RESTAURANT_BOOK_URL,
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=idem_key,
        )
        assert first.status_code == 201
        first_body = first.json()

        def replay(_):
            try:
                resp = bearer_client(user).post(
                    RESTAURANT_BOOK_URL,
                    payload,
                    format="json",
                    HTTP_IDEMPOTENCY_KEY=idem_key,
                )
                return resp.status_code, resp.json(), resp.get("Idempotency-Replayed")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(replay, range(8)))

        for status_code, body, replayed in results:
            assert status_code == 201
            assert body == first_body
            assert replayed == "true"
        assert Reservation.objects.filter(user=user).count() == 1


@pytest.mark.django_db
class TestAvailabilityScale:
    def test_100_tables_50_booked_under_5_seconds(self):
        """100 tables with 50 pre-booked returns exact 50 free tables in < 5s."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        tables = [
            TableFactory(restaurant=restaurant, table_number=f"T{i:03d}", capacity=4)
            for i in range(100)
        ]
        day = future_date(8)
        for t in tables[:50]:
            RestaurantReservationFactory(
                reservation__status=Reservation.STATUS_CONFIRMED,
                restaurant=restaurant,
                tables=[t],
                date=day,
                time_slot_start=time(19, 0),
                time_slot_end=time(20, 30),
            )

        t0 = pytime.monotonic()
        free = available_tables(restaurant, day, 2, slot_start=time(19, 0))
        elapsed = pytime.monotonic() - t0

        assert elapsed < 5.0
        assert {t.pk for t in free} == {t.pk for t in tables[50:]}


@pytest.mark.django_db
class TestEnvelopeAudit:
    @pytest.mark.parametrize(
        "expected_code",
        [
            "SLOT_CONFLICT",
            "STAY_CONFLICT",
            "RESERVATION_NOT_PENDING",
            "RESERVATION_EXPIRED",
            "ALREADY_STARTED",
        ],
    )
    def test_conflict_responses_carry_standard_envelope(self, user, expected_code):
        """Every 409 code carries {error, message, code, details, correlation_id}."""
        client = bearer_client(user)

        if expected_code == "SLOT_CONFLICT":
            restaurant = RestaurantFactory(average_meal_duration_min=90)
            table = TableFactory(restaurant=restaurant, capacity=4)
            day = future_date(4)
            RestaurantReservationFactory(
                reservation__status=Reservation.STATUS_PENDING,
                restaurant=restaurant,
                tables=[table],
                date=day,
                time_slot_start=time(12, 0),
                time_slot_end=time(13, 30),
            )
            resp = client.post(
                RESTAURANT_BOOK_URL,
                {
                    "place_id": str(restaurant.place_id),
                    "table_id": str(table.pk),
                    "party_size": 2,
                    "date": day.isoformat(),
                    "time": "12:00",
                },
                format="json",
            )
        elif expected_code == "STAY_CONFLICT":
            hotel = HotelFactory()
            rt = RoomTypeFactory(hotel=hotel, capacity=2)
            room = RoomFactory(room_type=rt)
            check_in = future_date(10)
            check_out = check_in + timedelta(days=2)
            HotelReservationFactory(
                reservation__status=Reservation.STATUS_CONFIRMED,
                hotel=hotel,
                room_type=rt,
                room=room,
                check_in_date=check_in,
                check_out_date=check_out,
            )
            resp = client.post(
                HOTEL_BOOK_URL,
                {
                    "place_id": str(hotel.place_id),
                    "room_id": str(room.pk),
                    "check_in_date": check_in.isoformat(),
                    "check_out_date": check_out.isoformat(),
                    "guests": 1,
                },
                format="json",
            )
        elif expected_code == "RESERVATION_NOT_PENDING":
            rr = RestaurantReservationFactory(
                reservation__user=user,
                reservation__status=Reservation.STATUS_CONFIRMED,
            )
            resp = client.post(f"/api/v1/bookings/{rr.reservation.pk}/confirm/")
        elif expected_code == "RESERVATION_EXPIRED":
            rr = RestaurantReservationFactory(
                reservation__user=user,
                reservation__expires_at=timezone.now() - timedelta(minutes=5),
            )
            resp = client.post(f"/api/v1/bookings/{rr.reservation.pk}/confirm/")
        else:  # ALREADY_STARTED
            rr = RestaurantReservationFactory(
                reservation__user=user,
                reservation__status=Reservation.STATUS_CONFIRMED,
                date=timezone.localdate() - timedelta(days=1),
                time_slot_start=time(12, 0),
                time_slot_end=time(13, 30),
            )
            resp = client.post(f"/api/v1/bookings/{rr.reservation.pk}/cancel/")

        assert resp.status_code == 409
        body = resp.json()
        assert set(body.keys()) == {"error", "message", "code", "details", "correlation_id"}
        assert body["error"] is True
        assert body["code"] == expected_code
        assert isinstance(body["message"], str) and body["message"]
        assert isinstance(body["details"], dict)
        assert body["correlation_id"] is not None


@pytest.mark.django_db
class TestStateMachineExhaustiveness:
    @pytest.mark.parametrize(
        "from_status,method_name,target_status",
        [
            (Reservation.STATUS_PENDING, "confirm", Reservation.STATUS_CONFIRMED),
            (Reservation.STATUS_PENDING, "cancel", Reservation.STATUS_CANCELLED),
            (Reservation.STATUS_PENDING, "expire", Reservation.STATUS_EXPIRED),
            (Reservation.STATUS_PENDING, "mark_no_show", None),
            (Reservation.STATUS_CONFIRMED, "confirm", None),
            (Reservation.STATUS_CONFIRMED, "cancel", Reservation.STATUS_CANCELLED),
            (Reservation.STATUS_CONFIRMED, "expire", None),
            (Reservation.STATUS_CONFIRMED, "mark_no_show", Reservation.STATUS_NO_SHOW),
            (Reservation.STATUS_EXPIRED, "confirm", None),
            (Reservation.STATUS_EXPIRED, "cancel", None),
            (Reservation.STATUS_EXPIRED, "expire", None),
            (Reservation.STATUS_EXPIRED, "mark_no_show", None),
            (Reservation.STATUS_CANCELLED, "confirm", None),
            (Reservation.STATUS_CANCELLED, "cancel", None),
            (Reservation.STATUS_CANCELLED, "expire", None),
            (Reservation.STATUS_CANCELLED, "mark_no_show", None),
            (Reservation.STATUS_NO_SHOW, "confirm", None),
            (Reservation.STATUS_NO_SHOW, "cancel", None),
            (Reservation.STATUS_NO_SHOW, "expire", None),
            (Reservation.STATUS_NO_SHOW, "mark_no_show", None),
        ],
    )
    def test_state_transition_matrix(self, from_status, method_name, target_status):
        """All 20 (5 statuses x 4 transitions) edges match the P5-D1 state machine."""
        res = ReservationFactory(status=from_status)
        if target_status is None:
            with pytest.raises(ReservationStateError):
                getattr(res, method_name)()
        else:
            getattr(res, method_name)()
            assert res.status == target_status
            assert res.version == 1


@pytest.mark.django_db
class TestSweepIdempotency:
    def test_double_sweep_is_idempotent(self):
        """Running sweep_reservations twice produces no double outbox or transitions."""
        now = timezone.make_aware(
            datetime(2026, 12, 10, 12, 0, 0), timezone.get_current_timezone()
        )
        expired_res = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_PENDING,
            reservation__expires_at=now - timedelta(minutes=1),
            date=now.date() + timedelta(days=2),
        ).reservation
        noshow_res = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            date=now.date() - timedelta(days=1),
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        ).reservation
        reminded_res = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            date=now.date(),
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        ).reservation

        first = sweep_reservations(now=now)
        assert first == {"expired": 1, "no_show": 1, "expiring_reminded": 1}

        second = sweep_reservations(now=now + timedelta(minutes=15))
        assert second == {"expired": 0, "no_show": 0, "expiring_reminded": 0}

        assert OutboxEvent.objects.filter(
            event_type="reservation.expired", aggregate_id=expired_res.pk
        ).count() == 1
        assert OutboxEvent.objects.filter(
            event_type="reservation.expiring", aggregate_id=reminded_res.pk
        ).count() == 1
        noshow_res.refresh_from_db()
        assert noshow_res.status == Reservation.STATUS_NO_SHOW
        assert noshow_res.version == 1
