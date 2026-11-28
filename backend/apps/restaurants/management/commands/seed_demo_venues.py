"""
Seed deterministic demo venues for the live E2E battery (P5-D11) and the
later P7 frontend preview.

Creates (Mumbai-anchored, idempotent via place slug):
  * 2 restaurants -- slugs ``demo-indian-bistro`` (3 tables) and
    ``demo-cafe-lotus`` (4 tables), mixed capacities 2-8
  * 1 hotel -- slug ``demo-mumbai-inn`` with 2 room types
    (Deluxe Rs.4500 / Standard Rs.2800) and 4 rooms

Run twice to verify idempotency (same counts). ``--flush`` removes all demo
rows (cascades to restaurants/hotels/tables/room types/rooms).

Overture places have no specialization rows (the ~100k live seed is still
deferred, docs/OVERTURE_EGRESS_RUNBOOK.md), so these are the real-data
endpoints the P5 F9 battery and P7 preview exercise.
"""

from django.contrib.gis.geos import Point
from django.core.management.base import BaseCommand

from apps.hotels.models import Hotel, Room, RoomType
from apps.places.models import Place
from apps.restaurants.models import Restaurant, Table

# (place slug, place name, lng, lat, category) -- names slugify to the slugs.
DEMO_PLACES = {
    "demo-indian-bistro": ("Demo Indian Bistro", 72.8330, 18.9412, "restaurant"),
    "demo-cafe-lotus": ("Demo Cafe Lotus", 72.8368, 18.9389, "restaurant"),
    "demo-mumbai-inn": ("Demo Mumbai Inn", 72.8341, 18.9425, "hotel"),
}

DEMO_RESTAURANTS = {
    "demo-indian-bistro": {
        "cuisine_types": ["indian", "paneer"],
        "average_meal_duration_min": 90,
        "max_party_size": 12,
        "tables": [
            ("T1", 2, "indoor"),
            ("T2", 4, "indoor"),
            ("T3", 6, "private"),
        ],
    },
    "demo-cafe-lotus": {
        "cuisine_types": ["cafe", "continental"],
        "average_meal_duration_min": 60,
        "max_party_size": 8,
        "tables": [
            ("T1", 2, "indoor"),
            ("T2", 2, "outdoor"),
            ("T3", 4, "indoor"),
            ("T4", 8, "outdoor"),
        ],
    },
}

DEMO_HOTEL = {
    "demo-mumbai-inn": {
        "star_rating": 3,
        "amenities": ["wifi", "breakfast"],
        # (name, capacity, price, amenities, room numbers)
        "room_types": [
            ("Deluxe Double", 2, 4500.00, ["wifi", "ac"], ["101", "102"]),
            ("Standard Single", 1, 2800.00, ["wifi"], ["201", "202"]),
        ],
    },
}


def _upsert_place(slug):
    """Idempotently create/refresh the demo Place behind ``slug``."""
    name, lng, lat, category = DEMO_PLACES[slug]
    place, _created = Place.objects.update_or_create(
        slug=slug,
        defaults=dict(
            name=name,
            category=category,
            location=Point(lng, lat, srid=4326),
            address="Demo venue (seed_demo_venues)",
            city="Mumbai",
            region="Maharashtra",
            country="India",
            is_active=True,
        ),
    )
    return place


class Command(BaseCommand):
    help = "Seed (or --flush) the deterministic demo restaurants/hotel for the E2E battery."

    def add_arguments(self, parser):
        parser.add_argument(
            "--flush",
            action="store_true",
            help="Delete the demo venues and everything cascaded from them.",
        )

    def handle(self, *args, **options):
        if options["flush"]:
            self._flush()
        else:
            self._seed()

    # ------------------------------------------------------------------ #
    def _seed(self):
        restaurants = 0
        tables = 0
        for slug in ("demo-indian-bistro", "demo-cafe-lotus"):
            spec = DEMO_RESTAURANTS[slug]
            place = _upsert_place(slug)
            restaurant, _ = Restaurant.objects.update_or_create(
                place=place,
                defaults={
                    "cuisine_types": spec["cuisine_types"],
                    "accepts_reservations": True,
                    "average_meal_duration_min": spec["average_meal_duration_min"],
                    "max_party_size": spec["max_party_size"],
                },
            )
            restaurants += 1
            for table_number, capacity, table_type in spec["tables"]:
                Table.objects.update_or_create(
                    restaurant=restaurant,
                    table_number=table_number,
                    defaults={"capacity": capacity, "table_type": table_type, "is_active": True},
                )
                tables += 1

        hotels = 0
        room_types = 0
        rooms = 0
        for slug, spec in DEMO_HOTEL.items():
            place = _upsert_place(slug)
            hotel, _ = Hotel.objects.update_or_create(
                place=place,
                defaults={"star_rating": spec["star_rating"], "amenities": spec["amenities"]},
            )
            hotels += 1
            for name, capacity, price, amenities, room_numbers in spec["room_types"]:
                room_type, _ = RoomType.objects.update_or_create(
                    hotel=hotel,
                    name=name,
                    defaults={
                        "capacity": capacity,
                        "base_price_per_night": price,
                        "amenities": amenities,
                    },
                )
                room_types += 1
                for room_number in room_numbers:
                    floor = int(room_number[0]) or 1
                    Room.objects.update_or_create(
                        room_type=room_type,
                        room_number=room_number,
                        defaults={"floor": floor, "is_active": True},
                    )
                    rooms += 1
            hotel.total_rooms = rooms
            hotel.save(update_fields=["total_rooms", "updated_at"])

        self.stdout.write(
            self.style.SUCCESS(
                f"demo venues ready: places={len(DEMO_PLACES)} restaurants={restaurants} "
                f"tables={tables} hotels={hotels} room_types={room_types} rooms={rooms}"
            )
        )

    def _flush(self):
        removed = Place.objects.filter(slug__in=DEMO_PLACES).delete()
        self.stdout.write(self.style.SUCCESS(f"flushed demo venues: {dict(removed)}"))

