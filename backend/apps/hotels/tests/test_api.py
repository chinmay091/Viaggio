"""
Tests for the hotels venue detail & availability read APIs (P5-F6).
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.bookings.factories import HotelReservationFactory
from apps.bookings.models import Reservation
from apps.hotels.factories import HotelFactory, RoomFactory, RoomTypeFactory
from apps.places.factories import PlaceFactory

pytestmark = pytest.mark.django_db


def bearer_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return client


def future_date(days=5):
    return timezone.localdate() + timedelta(days=days)


class TestHotelDetailAPI:
    def test_non_hotel_place_returns_404_envelope(self, user):
        place = PlaceFactory()
        resp = bearer_client(user).get(f"/api/v1/hotels/{place.pk}/")
        assert resp.status_code == 404
        body = resp.json()
        assert body["error"] is True
        assert body["code"] == "NOT_FOUND"

    def test_hotel_detail_fields(self, user):
        hotel = HotelFactory(star_rating=4, amenities=["wifi", "pool"])
        rt = RoomTypeFactory(
            hotel=hotel,
            name="Deluxe",
            capacity=2,
            base_price_per_night=Decimal("4500.00"),
        )

        resp = bearer_client(user).get(f"/api/v1/hotels/{hotel.place_id}/")
        assert resp.status_code == 200
        body = resp.json()
        assert body["place_id"] == str(hotel.place_id)
        assert body["name"] == hotel.place.name
        assert body["slug"] == hotel.place.slug
        assert body["category"] == hotel.place.category
        assert "lat" in body["location"] and "lng" in body["location"]
        assert body["star_rating"] == 4
        assert body["amenities"] == ["wifi", "pool"]
        assert len(body["room_types"]) == 1
        assert body["room_types"][0]["id"] == str(rt.pk)
        assert Decimal(body["room_types"][0]["base_price_per_night"]) == Decimal("4500.00")


class TestHotelAvailabilityAPI:
    def test_availability_excludes_overlapping_stay_allows_checkout_match(self, user):
        hotel = HotelFactory()
        rt = RoomTypeFactory(hotel=hotel, capacity=2, base_price_per_night=Decimal("3000.00"))
        busy = RoomFactory(room_type=rt, room_number="101")
        free = RoomFactory(room_type=rt, room_number="102")
        check_in = future_date(10)
        check_out = check_in + timedelta(days=3)

        HotelReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            hotel=hotel,
            room_type=rt,
            room=busy,
            check_in_date=check_in,
            check_out_date=check_out,
        )

        client = bearer_client(user)
        # Overlapping -> only free room returned
        overlap = client.get(
            f"/api/v1/hotels/{hotel.place_id}/availability/",
            {
                "check_in": (check_in + timedelta(days=1)).isoformat(),
                "check_out": (check_out + timedelta(days=1)).isoformat(),
                "guests": 2,
            },
        )
        assert overlap.status_code == 200
        assert [r["id"] for r in overlap.json()] == [str(free.pk)]

        # Touching checkout == new check_in -> both returned
        touching = client.get(
            f"/api/v1/hotels/{hotel.place_id}/availability/",
            {
                "check_in": check_out.isoformat(),
                "check_out": (check_out + timedelta(days=2)).isoformat(),
                "guests": 2,
            },
        )
        assert touching.status_code == 200
        assert {r["id"] for r in touching.json()} == {str(busy.pk), str(free.pk)}

    def test_guests_exceeding_capacity_excluded(self, user):
        hotel = HotelFactory()
        small_rt = RoomTypeFactory(hotel=hotel, capacity=2)
        large_rt = RoomTypeFactory(hotel=hotel, capacity=4)
        RoomFactory(room_type=small_rt, room_number="101")
        big_room = RoomFactory(room_type=large_rt, room_number="201")

        resp = bearer_client(user).get(
            f"/api/v1/hotels/{hotel.place_id}/availability/",
            {
                "check_in": future_date(5).isoformat(),
                "check_out": future_date(7).isoformat(),
                "guests": 3,
            },
        )
        assert resp.status_code == 200
        assert [r["id"] for r in resp.json()] == [str(big_room.pk)]

    def test_missing_required_params_returns_400_envelope(self, user):
        hotel = HotelFactory()
        resp = bearer_client(user).get(f"/api/v1/hotels/{hotel.place_id}/availability/")
        assert resp.status_code == 400
        assert resp.json()["error"] is True
