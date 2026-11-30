"""
Tests for the restaurants venue detail & availability read APIs (P5-F6).
"""

from datetime import time, timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.bookings.factories import RestaurantReservationFactory
from apps.bookings.models import Reservation
from apps.places.factories import PlaceFactory
from apps.restaurants.factories import RestaurantFactory, TableFactory

pytestmark = pytest.mark.django_db


def bearer_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return client


def future_date(days=5):
    return timezone.localdate() + timedelta(days=days)


class TestRestaurantDetailAPI:
    def test_non_restaurant_place_returns_404_envelope(self, user):
        place = PlaceFactory()
        resp = bearer_client(user).get(f"/api/v1/restaurants/{place.pk}/")
        assert resp.status_code == 404
        body = resp.json()
        assert body["error"] is True
        assert body["code"] == "NOT_FOUND"

    def test_restaurant_detail_fields(self, user):
        restaurant = RestaurantFactory(
            cuisine_types=["indian", "mughlai"],
            average_meal_duration_min=90,
            max_party_size=10,
        )
        t1 = TableFactory(restaurant=restaurant, table_number="T1", capacity=4)
        TableFactory(restaurant=restaurant, table_number="T2", capacity=2, is_active=False)

        resp = bearer_client(user).get(f"/api/v1/restaurants/{restaurant.place_id}/")
        assert resp.status_code == 200
        body = resp.json()
        assert body["place_id"] == str(restaurant.place_id)
        assert body["name"] == restaurant.place.name
        assert body["slug"] == restaurant.place.slug
        assert body["category"] == restaurant.place.category
        assert "lat" in body["location"] and "lng" in body["location"]
        assert body["cuisine_types"] == ["indian", "mughlai"]
        assert body["average_meal_duration_min"] == 90
        assert body["max_party_size"] == 10
        assert body["accepts_reservations"] is True
        assert [t["id"] for t in body["tables"]] == [str(t1.pk)]


class TestRestaurantAvailabilityAPI:
    def test_availability_excludes_overlapping_pending_booking(self, user):
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        busy = TableFactory(restaurant=restaurant, table_number="T1", capacity=4)
        free = TableFactory(restaurant=restaurant, table_number="T2", capacity=4)
        day = future_date(3)

        RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_PENDING,
            restaurant=restaurant,
            tables=[busy],
            date=day,
            time_slot_start=time(12, 0),
            time_slot_end=time(13, 30),
        )

        client = bearer_client(user)
        # Overlapping slot 13:00 -> busy excluded
        resp = client.get(
            f"/api/v1/restaurants/{restaurant.place_id}/availability/",
            {"date": day.isoformat(), "party_size": 2, "time": "13:00"},
        )
        assert resp.status_code == 200
        assert [t["id"] for t in resp.json()] == [str(free.pk)]

        # Touching slot 13:30 -> both free
        resp_after = client.get(
            f"/api/v1/restaurants/{restaurant.place_id}/availability/",
            {"date": day.isoformat(), "party_size": 2, "time": "13:30"},
        )
        assert resp_after.status_code == 200
        assert {t["id"] for t in resp_after.json()} == {str(busy.pk), str(free.pk)}

    def test_capacity_filter_hides_small_tables(self, user):
        restaurant = RestaurantFactory()
        TableFactory(restaurant=restaurant, table_number="T1", capacity=2)
        big = TableFactory(restaurant=restaurant, table_number="T2", capacity=6)

        resp = bearer_client(user).get(
            f"/api/v1/restaurants/{restaurant.place_id}/availability/",
            {"date": future_date(2).isoformat(), "party_size": 5},
        )
        assert resp.status_code == 200
        assert [t["id"] for t in resp.json()] == [str(big.pk)]

    def test_past_date_returns_empty_and_missing_params_400(self, user):
        restaurant = RestaurantFactory()
        TableFactory(restaurant=restaurant, capacity=4)
        client = bearer_client(user)

        past = client.get(
            f"/api/v1/restaurants/{restaurant.place_id}/availability/",
            {"date": (timezone.localdate() - timedelta(days=1)).isoformat(), "party_size": 2},
        )
        assert past.status_code == 200
        assert past.json() == []

        missing = client.get(f"/api/v1/restaurants/{restaurant.place_id}/availability/")
        assert missing.status_code == 400
        assert missing.json()["error"] is True
