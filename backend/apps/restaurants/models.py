"""
Restaurant venue models (P5-F2).

``Restaurant`` specializes a canonical ``Place`` 1:1 with reservation
parameters; ``Table`` is the bookable seat group (P5-D3: exactly one table
per v1 reservation, combinability stored but unused).
"""

from django.contrib.postgres.fields import ArrayField
from django.db import models

from apps.common.models import AuditModel
from apps.places.models import Place


class Restaurant(AuditModel):
    """
    Restaurant specialization of a Place (data-model §2.3).

    ``place`` is OneToOne: a place is either a bookable restaurant or it is
    not. ``accepts_reservations`` allows disabling booking for a venue that
    keeps the specialization row (walk-ins only).
    """

    place = models.OneToOneField(
        Place,
        on_delete=models.CASCADE,
        related_name="restaurant",
        help_text="Canonical place this restaurant belongs to",
    )
    cuisine_types = ArrayField(
        models.CharField(max_length=50),
        default=list,
        blank=True,
        help_text="e.g. ['italian', 'pizza']",
    )
    accepts_reservations = models.BooleanField(
        default=True,
        help_text="Whether the venue takes table reservations",
    )
    average_meal_duration_min = models.PositiveIntegerField(
        default=90,
        help_text="Occupied slot length in minutes (P5-D3)",
    )
    max_party_size = models.PositiveIntegerField(
        default=12,
        help_text="Largest party the venue can seat (usually via combination)",
    )
    reservation_lead_time_min = models.PositiveIntegerField(
        default=0,
        help_text="Minimum minutes before the slot a reservation may be made",
    )
    cancellation_policy_hours = models.PositiveIntegerField(
        default=24,
        help_text="Free-cancellation window before the slot (stored; P5-D8: not enforced in v1)",
    )
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Extra restaurant-specific data",
    )

    class Meta:
        db_table = "restaurants_restaurant"
        verbose_name = "Restaurant"
        verbose_name_plural = "Restaurants"

    def __str__(self):
        return f"Restaurant({self.place.name})"


class Table(AuditModel):
    """
    A bookable table at a restaurant (data-model §2.3).

    ``is_combinable``/``combine_group`` are schema for a future multi-table
    combined booking (P5-D3); the v1 API books exactly one table.
    """

    TYPE_INDOOR = "indoor"
    TYPE_OUTDOOR = "outdoor"
    TYPE_BAR = "bar"
    TYPE_PRIVATE = "private"
    TABLE_TYPES = (
        (TYPE_INDOOR, "Indoor"),
        (TYPE_OUTDOOR, "Outdoor"),
        (TYPE_BAR, "Bar"),
        (TYPE_PRIVATE, "Private"),
    )

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name="tables",
        help_text="Owning restaurant",
    )
    table_number = models.CharField(
        max_length=10,
        help_text="Display identifier, e.g. 'T7' or '12'",
    )
    capacity = models.PositiveIntegerField(
        help_text="Seats at this table",
    )
    table_type = models.CharField(
        max_length=20,
        choices=TABLE_TYPES,
        default=TYPE_INDOOR,
    )
    is_combinable = models.BooleanField(
        default=False,
        help_text="Can combine with adjacent tables (stored; unused in v1)",
    )
    combine_group = models.CharField(
        max_length=20,
        blank=True,
        help_text="Group ID for combinable tables (stored; unused in v1)",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Available for booking",
    )

    class Meta:
        db_table = "restaurants_table"
        verbose_name = "Table"
        verbose_name_plural = "Tables"
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "table_number"],
                name="uniq_resttable_restaurant_number",
            ),
        ]

    def __str__(self):
        return f"Table({self.table_number}) at {self.restaurant.place.name}"
