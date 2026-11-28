"""
Tests for restaurant venue models (P5-F2).

Covers Restaurant (1:1 Place specialization, P5-D3 reservation parameters),
Table ((restaurant, table_number) unique, type choices, cascades), and the
admin registration smoke.
"""

import uuid

import pytest
from django.contrib.admin import site
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.places.models import Place
from apps.restaurants.admin import RestaurantAdmin, TableAdmin
from apps.restaurants.factories import RestaurantFactory, TableFactory
from apps.restaurants.models import Restaurant, Table

pytestmark = pytest.mark.django_db


class TestRestaurantModel:
    def test_creation_and_defaults(self):
        """UUID PK, accepts_reservations on, 90-min meal, party cap 12 (P5-D3)."""
        restaurant = RestaurantFactory()

        assert isinstance(restaurant.id, uuid.UUID)
        assert restaurant.place is not None
        assert restaurant.place.category == "restaurant"
        assert restaurant.cuisine_types == ["indian"]
        assert restaurant.accepts_reservations is True
        assert restaurant.average_meal_duration_min == 90
        assert restaurant.max_party_size == 12
        assert restaurant.reservation_lead_time_min == 0
        assert restaurant.cancellation_policy_hours == 24
        assert restaurant.metadata == {}

    def test_place_one_to_one(self):
        """A place can be specialized as at most one restaurant."""
        place = RestaurantFactory().place
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                Restaurant.objects.create(place=place, cuisine_types=[])

    def test_delete_place_cascades_to_restaurant(self):
        """Deleting the place removes the restaurant and its tables."""
        restaurant = RestaurantFactory()
        TableFactory(restaurant=restaurant)
        Place.objects.get(pk=restaurant.place_id).delete()
        assert not Restaurant.objects.filter(pk=restaurant.pk).exists()
        assert not Table.objects.filter(restaurant=restaurant).exists()


class TestTableModel:
    def test_creation_and_defaults(self):
        """indoor default, active, non-combinable."""
        table = TableFactory(capacity=4)

        assert isinstance(table.id, uuid.UUID)
        assert table.table_type == Table.TYPE_INDOOR
        assert table.is_active is True
        assert table.is_combinable is False
        assert table.combine_group == ""
        assert table.restaurant is not None

    def test_table_type_choices(self):
        assert {value for value, _ in Table.TABLE_TYPES} == {"indoor", "outdoor", "bar", "private"}

        bad = TableFactory.build(restaurant=RestaurantFactory(), table_number="X", capacity=2, table_type="balcony")
        with pytest.raises(ValidationError):
            bad.full_clean()

    def test_unique_restaurant_table_number(self):
        """(restaurant, table_number) is unique; same number at another restaurant is fine."""
        table = TableFactory(table_number="T1")
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                TableFactory(restaurant=table.restaurant, table_number="T1")

        other = RestaurantFactory()
        sibling = TableFactory(restaurant=other, table_number="T1")
        assert sibling.pk != table.pk

    def test_delete_restaurant_cascades_tables(self):
        """Deleting the restaurant removes its tables."""
        table = TableFactory()
        Restaurant.objects.get(pk=table.restaurant_id).delete()
        assert not Table.objects.filter(pk=table.pk).exists()


class TestAdminRegistration:
    def test_models_registered(self):
        """Both models are registered on the admin site (P5-F2 smoke)."""
        assert isinstance(site._registry[Restaurant], RestaurantAdmin)
        assert isinstance(site._registry[Table], TableAdmin)
