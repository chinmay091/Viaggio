"""
Factory-boy factories for the restaurants app (P5-F2).
"""

import factory
from django.contrib.gis.geos import Point

from apps.places.factories import PlaceFactory

from .models import Restaurant, Table

# Mumbai anchor (P1-D4 / P5-D11).
ANCHOR_LAT = 18.9400
ANCHOR_LNG = 72.8350


class RestaurantFactory(factory.django.DjangoModelFactory):
    """Restaurant specialization on a dedicated demo place."""

    class Meta:
        model = Restaurant

    place = factory.SubFactory(
        PlaceFactory,
        category="restaurant",
        is_active=True,
        location=factory.Sequence(lambda n: Point(ANCHOR_LNG + n * 0.001, ANCHOR_LAT, srid=4326)),
    )
    cuisine_types = ["indian"]
    accepts_reservations = True
    average_meal_duration_min = 90
    max_party_size = 12
    reservation_lead_time_min = 0
    cancellation_policy_hours = 24


class TableFactory(factory.django.DjangoModelFactory):
    """Table at a restaurant; ``table_number`` is unique per restaurant."""

    class Meta:
        model = Table

    restaurant = factory.SubFactory(RestaurantFactory)
    table_number = factory.Sequence(lambda n: f"T{n + 1}")
    capacity = 4
    table_type = Table.TYPE_INDOOR
    is_combinable = False
    combine_group = ""
    is_active = True
