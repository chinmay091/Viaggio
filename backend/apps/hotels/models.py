"""
Hotel venue models (P5-F2).

``Hotel`` specializes a canonical ``Place`` 1:1 with stay parameters;
``RoomType`` is the bookable rate/size class; ``Room`` is the individual
room assigned per stay (P5-D5: one row lock on the Room row serializes
concurrent bookings of the same room).
"""

from django.contrib.postgres.fields import ArrayField
from django.db import models

from apps.common.models import AuditModel
from apps.places.models import Place


class Hotel(AuditModel):
    """
    Hotel specialization of a Place (data-model §2.4).

    ``total_rooms`` is kept in sync by the ``seed_demo_venues`` command, not
    auto-maintained on Room save (documented, P5-D11).
    """

    place = models.OneToOneField(
        Place,
        on_delete=models.CASCADE,
        related_name="hotel",
        help_text="Canonical place this hotel belongs to",
    )
    star_rating = models.PositiveSmallIntegerField(
        choices=[(i, str(i)) for i in range(1, 6)],
        default=3,
    )
    total_rooms = models.PositiveIntegerField(
        default=0,
        help_text="Room count (synced by seed_demo_venues, not auto-maintained)",
    )
    check_in_time = models.TimeField(
        default="14:00",
        help_text="Default check-in time",
    )
    check_out_time = models.TimeField(
        default="11:00",
        help_text="Default check-out time",
    )
    amenities = ArrayField(
        models.CharField(max_length=50),
        default=list,
        blank=True,
        help_text="e.g. ['wifi', 'pool', 'gym']",
    )
    cancellation_policy_hours = models.PositiveIntegerField(
        default=24,
        help_text="Free-cancellation window before check-in (stored; P5-D8: not enforced in v1)",
    )
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Extra hotel-specific data",
    )

    class Meta:
        db_table = "hotels_hotel"
        verbose_name = "Hotel"
        verbose_name_plural = "Hotels"

    def __str__(self):
        return f"Hotel({self.place.name})"


class RoomType(AuditModel):
    """A bookable room class at a hotel (data-model §2.4)."""

    hotel = models.ForeignKey(
        Hotel,
        on_delete=models.CASCADE,
        related_name="room_types",
        help_text="Owning hotel",
    )
    name = models.CharField(
        max_length=100,
        help_text="e.g. 'Deluxe Double'",
    )
    description = models.TextField(
        blank=True,
        help_text="Marketing copy shown in the venue detail",
    )
    capacity = models.PositiveIntegerField(
        help_text="Max guests",
    )
    base_price_per_night = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Display-only nightly rate (P5-D7: nothing charges in v1)",
    )
    amenities = ArrayField(
        models.CharField(max_length=50),
        default=list,
        blank=True,
        help_text="Room-specific amenities",
    )

    class Meta:
        db_table = "hotels_roomtype"
        verbose_name = "Room Type"
        verbose_name_plural = "Room Types"

    def __str__(self):
        return f"RoomType({self.name}) at {self.hotel.place.name}"


class Room(AuditModel):
    """
    An individual room of a room type (data-model §2.4).

    The concurrency protocol (P5-D4) takes a ``select_for_update`` row lock
    here, so ``Room`` is the booking choke point for hotels.
    """

    room_type = models.ForeignKey(
        RoomType,
        on_delete=models.CASCADE,
        related_name="rooms",
        help_text="Room class this room belongs to",
    )
    room_number = models.CharField(
        max_length=10,
        help_text="Display identifier, e.g. '101'",
    )
    floor = models.PositiveIntegerField(
        default=1,
        help_text="Floor number",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Available for booking",
    )

    class Meta:
        db_table = "hotels_room"
        verbose_name = "Room"
        verbose_name_plural = "Rooms"
        constraints = [
            models.UniqueConstraint(
                fields=["room_type", "room_number"],
                name="uniq_hotelroom_type_number",
            ),
        ]

    def __str__(self):
        return f"Room({self.room_number}) {self.room_type.name} @ {self.room_type.hotel.place.name}"
