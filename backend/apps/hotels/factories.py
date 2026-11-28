"""
Factory-boy factories for the hotels app (P5-F2).
"""

import datetime

import factory
from django.contrib.gis.geos import Point

from apps.places.factories import PlaceFactory

from .models import Hotel, Room, RoomType

# Mumbai anchor (P1-D4 / P5-D11).
ANCHOR_LAT = 18.9400
ANCHOR_LNG = 72.8350


class HotelFactory(factory.django.DjangoModelFactory):
    """Hotel specialization on a dedicated demo place."""

    class Meta:
        model = Hotel

    place = factory.SubFactory(
        PlaceFactory,
        category="hotel",
        is_active=True,
        location=factory.Sequence(lambda n: Point(ANCHOR_LNG + 0.01 + n * 0.001, ANCHOR_LAT, srid=4326)),
    )
    star_rating = 3
    total_rooms = 0
    check_in_time = datetime.time(14, 0)
    check_out_time = datetime.time(11, 0)
    cancellation_policy_hours = 24


class RoomTypeFactory(factory.django.DjangoModelFactory):
    """Room class at a hotel."""

    class Meta:
        model = RoomType

    hotel = factory.SubFactory(HotelFactory)
    name = factory.Sequence(lambda n: f"Room Type {n + 1}")
    description = ""
    capacity = 2
    base_price_per_night = 4500
    amenities = ["wifi"]


class RoomFactory(factory.django.DjangoModelFactory):
    """Room of a room type; ``room_number`` is unique per room type."""

    class Meta:
        model = Room

    room_type = factory.SubFactory(RoomTypeFactory)
    room_number = factory.Sequence(lambda n: f"{100 + n}")
    floor = 1
    is_active = True
