"""
Tests for the booking write & my-bookings API (P5-F5).

Covers restaurant/hotel create, row-lock parallel double-booking proof,
boundary validations, confirm (Payment stub + OutboxEvent), cancel (before/after
slot start + ownership), my/ listing + ordering, and idempotent create replay.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.factories import UserFactory
from apps.bookings.factories import (
    HotelReservationFactory,
    ReservationFactory,
    RestaurantReservationFactory,
)
from apps.bookings.models import Payment, Reservation, RestaurantReservation
from apps.common.models import OutboxEvent
from apps.hotels.factories import HotelFactory, RoomFactory, RoomTypeFactory
from apps.places.factories import PlaceFactory
from apps.restaurants.factories import RestaurantFactory, TableFactory

RESTAURANT_BOOK_URL = "/api/v1/bookings/restaurant/"
HOTEL_BOOK_URL = "/api/v1/bookings/hotel/"
MY_BOOKINGS_URL = "/api/v1/bookings/my/"

pytestmark = pytest.mark.django_db


def bearer_client(user):
    """Fresh DRF client authenticated with a real JWT (middleware-visible)."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return client


def future_date(days=7) -> date:
    return timezone.localdate() + timedelta(days=days)


class TestRestaurantBookingCreate:
    def test_create_restaurant_booking_pending_hold(self, user):
        """POST /bookings/restaurant/ creates PENDING hold + 1 table in M2M."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4, table_number="T7")
        booking_day = future_date(3)

        resp = bearer_client(user).post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 4,
                "date": booking_day.isoformat(),
                "time": "19:00",
                "special_requests": "Window seat",
            },
            format="json",
        )

        assert resp.status_code == 201
        body = resp.json()
        assert body["reservation_type"] == "restaurant"
        assert body["status"] == "PENDING"
        assert body["total_amount"] == "0.00"
        assert body["hotel"] is None
        assert body["restaurant"]["restaurant_name"] == restaurant.place.name
        assert body["restaurant"]["table_number"] == "T7"
        assert body["restaurant"]["party_size"] == 4
        assert body["restaurant"]["time_slot_start"] == "19:00:00"
        assert body["restaurant"]["time_slot_end"] == "20:30:00"

        res = Reservation.objects.get(pk=body["id"])
        delta_sec = (res.expires_at - res.held_at).total_seconds()
        assert 14 * 60 < delta_sec <= 15 * 60 + 5
        assert list(res.restaurant_reservation.tables.all()) == [table]

    def test_adjacent_slots_both_succeed(self, user):
        """12:00 and 13:30 (90-min meal) share a touching endpoint and both succeed."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(4)
        client = bearer_client(user)

        r1 = client.post(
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
        r2 = client.post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 2,
                "date": day.isoformat(),
                "time": "13:30",
            },
            format="json",
        )

        assert r1.status_code == 201
        assert r2.status_code == 201

    def test_overlapping_slot_returns_409_envelope(self, user):
        """Overlapping slot on the same table returns 409 SLOT_CONFLICT."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(4)
        client = bearer_client(user)

        first = client.post(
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
        assert first.status_code == 201

        conflict = client.post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 2,
                "date": day.isoformat(),
                "time": "13:00",
            },
            format="json",
        )
        assert conflict.status_code == 409
        body = conflict.json()
        assert body["error"] is True
        assert body["code"] == "SLOT_CONFLICT"

    def test_cancelled_reservation_frees_slot(self, user):
        """A CANCELLED reservation does not block re-booking the same slot."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(4)
        RestaurantReservationFactory(
            reservation__user=user,
            reservation__status=Reservation.STATUS_CANCELLED,
            restaurant=restaurant,
            tables=[table],
            date=day,
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        )

        resp = bearer_client(user).post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 2,
                "date": day.isoformat(),
                "time": "19:00",
            },
            format="json",
        )
        assert resp.status_code == 201

    def test_validation_errors_return_400(self, user):
        """Party > capacity, off-boundary time, cross-midnight, and past date -> 400."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(4)
        client = bearer_client(user)

        # party > capacity
        r_cap = client.post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 5,
                "date": day.isoformat(),
                "time": "12:00",
            },
            format="json",
        )
        assert r_cap.status_code == 400

        # off-boundary 12:20
        r_boundary = client.post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 2,
                "date": day.isoformat(),
                "time": "12:20",
            },
            format="json",
        )
        assert r_boundary.status_code == 400

        # cross-midnight 23:00 + 90m
        r_midnight = client.post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 2,
                "date": day.isoformat(),
                "time": "23:00",
            },
            format="json",
        )
        assert r_midnight.status_code == 400

        # past date
        r_past = client.post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(restaurant.place_id),
                "table_id": str(table.pk),
                "party_size": 2,
                "date": (timezone.localdate() - timedelta(days=1)).isoformat(),
                "time": "12:00",
            },
            format="json",
        )
        assert r_past.status_code == 400

    def test_unknown_place_returns_404_and_unauth_returns_401(self, api_client, user):
        """Missing restaurant returns 404; unauthenticated returns 401."""
        place = PlaceFactory()
        table = TableFactory()

        unauth = api_client.post(RESTAURANT_BOOK_URL, {}, format="json")
        assert unauth.status_code == 401

        missing = bearer_client(user).post(
            RESTAURANT_BOOK_URL,
            {
                "place_id": str(place.pk),
                "table_id": str(table.pk),
                "party_size": 2,
                "date": future_date(2).isoformat(),
                "time": "12:00",
            },
            format="json",
        )
        assert missing.status_code == 404


@pytest.mark.django_db(transaction=True)
class TestConcurrentDoubleBooking:
    def test_parallel_double_booking_allows_exactly_one(self):
        """Two threads racing for the same table + slot -> one 201, one 409, one row."""
        user_a = UserFactory()
        user_b = UserFactory()
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(5)
        payload = {
            "place_id": str(restaurant.place_id),
            "table_id": str(table.pk),
            "party_size": 2,
            "date": day.isoformat(),
            "time": "20:00",
        }

        def attempt(u):
            try:
                resp = bearer_client(u).post(RESTAURANT_BOOK_URL, payload, format="json")
                return resp.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(attempt, [user_a, user_b]))

        assert sorted(statuses) == [201, 409]
        assert RestaurantReservation.objects.filter(
            restaurant=restaurant, date=day, time_slot_start=time(20, 0)
        ).count() == 1


class TestHotelBookingCreate:
    def test_hotel_create_overlap_and_night_cap(self, user):
        """Hotel create computes total_amount; overlap -> 409; 31 nights -> 400."""
        hotel = HotelFactory()
        room_type = RoomTypeFactory(hotel=hotel, capacity=2, base_price_per_night=Decimal("4500.00"))
        room = RoomFactory(room_type=room_type, room_number="201")
        check_in = future_date(10)
        check_out = check_in + timedelta(days=3)
        client = bearer_client(user)

        created = client.post(
            HOTEL_BOOK_URL,
            {
                "place_id": str(hotel.place_id),
                "room_id": str(room.pk),
                "check_in_date": check_in.isoformat(),
                "check_out_date": check_out.isoformat(),
                "guests": 2,
            },
            format="json",
        )
        assert created.status_code == 201
        body = created.json()
        assert body["reservation_type"] == "hotel"
        assert body["status"] == "PENDING"
        assert Decimal(body["total_amount"]) == Decimal("13500.00")
        assert body["hotel"]["room_number"] == "201"
        assert body["hotel"]["room_type_name"] == room_type.name

        # Overlapping stay -> 409 STAY_CONFLICT
        overlap = client.post(
            HOTEL_BOOK_URL,
            {
                "place_id": str(hotel.place_id),
                "room_id": str(room.pk),
                "check_in_date": (check_in + timedelta(days=1)).isoformat(),
                "check_out_date": (check_out + timedelta(days=1)).isoformat(),
                "guests": 1,
            },
            format="json",
        )
        assert overlap.status_code == 409
        assert overlap.json()["code"] == "STAY_CONFLICT"

        # 31 nights -> 400
        too_long = client.post(
            HOTEL_BOOK_URL,
            {
                "place_id": str(hotel.place_id),
                "room_id": str(room.pk),
                "check_in_date": (check_out + timedelta(days=5)).isoformat(),
                "check_out_date": (check_out + timedelta(days=36)).isoformat(),
                "guests": 1,
            },
            format="json",
        )
        assert too_long.status_code == 400


class TestConfirmAndCancel:
    def test_confirm_creates_payment_stub_and_outbox(self, user):
        """Confirm transitions PENDING -> CONFIRMED + Payment stub + OutboxEvent."""
        rr = RestaurantReservationFactory(reservation__user=user)
        res = rr.reservation
        client = bearer_client(user)

        resp = client.post(f"/api/v1/bookings/{res.pk}/confirm/")
        assert resp.status_code == 200
        assert resp.json()["status"] == "CONFIRMED"
        assert resp.json()["confirmed_at"] is not None

        payment = Payment.objects.get(reservation=res)
        assert payment.payment_method == Payment.METHOD_SIMULATED
        assert payment.status == Payment.STATUS_SUCCESS
        assert payment.provider_transaction_id.startswith("sim-")

        outbox = OutboxEvent.objects.get(
            event_type="reservation.confirmed", aggregate_id=res.pk
        )
        assert outbox.published is False

        # Confirming again -> 409 RESERVATION_NOT_PENDING
        again = client.post(f"/api/v1/bookings/{res.pk}/confirm/")
        assert again.status_code == 409
        assert again.json()["code"] == "RESERVATION_NOT_PENDING"

    def test_confirm_expired_hold_returns_409(self, user):
        """A PENDING hold whose expires_at has passed returns 409 RESERVATION_EXPIRED."""
        expired_at = timezone.now() - timedelta(minutes=1)
        rr = RestaurantReservationFactory(
            reservation__user=user,
            reservation__expires_at=expired_at,
        )
        resp = bearer_client(user).post(f"/api/v1/bookings/{rr.reservation.pk}/confirm/")
        assert resp.status_code == 409
        assert resp.json()["code"] == "RESERVATION_EXPIRED"

    def test_cancel_before_start_succeeds_and_emits_outbox(self, user):
        """Cancel before slot start -> CANCELLED + OutboxEvent."""
        rr = RestaurantReservationFactory(
            reservation__user=user,
            date=future_date(2),
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        )
        resp = bearer_client(user).post(
            f"/api/v1/bookings/{rr.reservation.pk}/cancel/",
            {"reason": "Change of plans"},
            format="json",
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "CANCELLED"
        assert resp.json()["cancelled_at"] is not None

        res = Reservation.objects.get(pk=rr.reservation.pk)
        assert res.cancellation_reason == "Change of plans"
        assert OutboxEvent.objects.filter(
            event_type="reservation.cancelled", aggregate_id=res.pk
        ).exists()

    def test_cancel_after_start_returns_409(self, user):
        """Cancel after slot start (backdated) -> 409 ALREADY_STARTED."""
        rr = RestaurantReservationFactory(
            reservation__user=user,
            reservation__status=Reservation.STATUS_CONFIRMED,
            date=timezone.localdate() - timedelta(days=1),
            time_slot_start=time(12, 0),
            time_slot_end=time(13, 30),
        )
        resp = bearer_client(user).post(f"/api/v1/bookings/{rr.reservation.pk}/cancel/")
        assert resp.status_code == 409
        assert resp.json()["code"] == "ALREADY_STARTED"

    def test_cancel_non_owner_returns_404(self, user):
        """Non-owner cannot confirm or cancel another user's reservation (404)."""
        other = UserFactory()
        rr = RestaurantReservationFactory(
            reservation__user=other,
            date=future_date(2),
        )
        resp = bearer_client(user).post(f"/api/v1/bookings/{rr.reservation.pk}/cancel/")
        assert resp.status_code == 404


class TestMyBookingsAndIdempotency:
    def test_my_bookings_only_own_rows_newest_first(self, user):
        """GET /bookings/my/ returns only the request user's reservations, ordered -created_at."""
        other = UserFactory()
        r1 = RestaurantReservationFactory(reservation__user=user).reservation
        r2 = HotelReservationFactory(reservation__user=user).reservation
        RestaurantReservationFactory(reservation__user=other)

        resp = bearer_client(user).get(MY_BOOKINGS_URL)
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 2
        ids = [item["id"] for item in body["results"]]
        assert ids == [str(r2.pk), str(r1.pk)]

    def test_idempotent_create_replay(self, user):
        """Same Idempotency-Key on POST /bookings/restaurant/ replays 201 and creates 1 row."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        day = future_date(6)
        client = bearer_client(user)
        payload = {
            "place_id": str(restaurant.place_id),
            "table_id": str(table.pk),
            "party_size": 2,
            "date": day.isoformat(),
            "time": "19:00",
        }

        first = client.post(
            RESTAURANT_BOOK_URL,
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY="book-idem-1",
        )
        second = client.post(
            RESTAURANT_BOOK_URL,
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY="book-idem-1",
        )

        assert first.status_code == 201
        assert second.status_code == 201
        assert second.json() == first.json()
        assert second["Idempotency-Replayed"] == "true"
        assert Reservation.objects.filter(user=user).count() == 1
