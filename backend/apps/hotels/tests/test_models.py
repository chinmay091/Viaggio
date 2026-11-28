"""
Tests for hotel venue models (P5-F2).

Covers Hotel (1:1 Place specialization, P5-D5 stay parameters), RoomType
(display-only pricing), Room ((room_type, room_number) unique, cascades),
and the admin registration smoke.
"""

import uuid
from decimal import Decimal

import pytest
from django.contrib.gis.geos import Point
from django.contrib.admin import site
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.places.models import Place
from apps.hotels.admin import HotelAdmin, RoomAdmin, RoomTypeAdmin
from apps.hotels.factories import HotelFactory, RoomFactory, RoomTypeFactory
from apps.hotels.models import Hotel, Room, RoomType

pytestmark = pytest.mark.django_db


class TestHotelModel:
    def test_creation_and_defaults(self):
        """3-star default, 14:00/11:00 times, empty amenities (P5-D5)."""
        hotel = HotelFactory()

        assert isinstance(hotel.id, uuid.UUID)
        assert hotel.place is not None
        assert hotel.place.category == "hotel"
        assert hotel.star_rating == 3
        assert hotel.total_rooms == 0
        assert hotel.check_in_time.isoformat() == "14:00:00"
        assert hotel.check_out_time.isoformat() == "11:00:00"
        assert hotel.cancellation_policy_hours == 24
        assert hotel.metadata == {}

    def test_place_one_to_one(self):
        """A place can be specialized as at most one hotel."""
        place = HotelFactory().place
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                Hotel.objects.create(place=place)

    def test_star_rating_choices(self):
        """star_rating is 1-5; 0 and 6 fail full_clean."""
        for bad in (0, 6):
            place = Place.objects.create(
                name=f"Star {bad}",
                category="hotel",
                slug=f"star-{bad}",
                address="x",
                city="Mumbai",
                location=Point(72.835, 18.94, srid=4326),
            )
            hotel = HotelFactory.build(place=place)
            hotel.star_rating = bad
            with pytest.raises(ValidationError):
                hotel.full_clean()

    def test_delete_place_cascades_to_hotel(self):
        """Deleting the place removes the hotel, room types, and rooms."""
        hotel = HotelFactory()
        room_type = RoomTypeFactory(hotel=hotel)
        RoomFactory(room_type=room_type)
        Place.objects.get(pk=hotel.place_id).delete()
        assert not Hotel.objects.filter(pk=hotel.pk).exists()
        assert not RoomType.objects.filter(hotel=hotel).exists()
        assert not Room.objects.filter(room_type=room_type).exists()


class TestRoomTypeModel:
    def test_creation_and_defaults(self):
        """Display-only nightly rate (P5-D7)."""
        room_type = RoomTypeFactory(base_price_per_night=4500)

        assert isinstance(room_type.id, uuid.UUID)
        assert room_type.hotel is not None
        assert room_type.base_price_per_night == Decimal("4500.00")
        assert room_type.description == ""


class TestRoomModel:
    def test_creation_and_defaults(self):
        """floor 1, active."""
        room = RoomFactory()

        assert isinstance(room.id, uuid.UUID)
        assert room.room_type is not None
        assert room.floor == 1
        assert room.is_active is True

    def test_unique_room_type_room_number(self):
        """(room_type, room_number) is unique; same number in another type is fine."""
        room = RoomFactory(room_number="101")
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                RoomFactory(room_type=room.room_type, room_number="101")

        other_type = RoomTypeFactory(hotel=room.room_type.hotel)
        sibling = RoomFactory(room_type=other_type, room_number="101")
        assert sibling.pk != room.pk

    def test_delete_room_type_cascades_rooms(self):
        """Deleting the room type removes its rooms."""
        room = RoomFactory()
        RoomType.objects.get(pk=room.room_type_id).delete()
        assert not Room.objects.filter(pk=room.pk).exists()


class TestAdminRegistration:
    def test_models_registered(self):
        """All three models are registered on the admin site (P5-F2 smoke)."""
        assert isinstance(site._registry[Hotel], HotelAdmin)
        assert isinstance(site._registry[RoomType], RoomTypeAdmin)
        assert isinstance(site._registry[Room], RoomAdmin)
