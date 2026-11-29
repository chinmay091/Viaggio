"""
Bookings models for Viaggio (Phase 5).

``Reservation`` — the base aggregate + five-state machine (P5-D1, data-model §2.5).
``Payment`` — simulated payment stub row (P5-D7).
``IdempotencyKey`` — client-supplied replay cache (BigAutoField, P5-D6).
``RestaurantReservation`` — restaurant slot fields (data-model §2.3, P5-D3).
``HotelReservation`` — hotel stay fields (data-model §2.4, P5-D5).
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.common.models import AuditModel

from .exceptions import ReservationStateError


class Reservation(AuditModel):
    """
    A booking reservation (P5-D1, data-model §2.5).

    Five-state machine (P5-D1):

        PENDING -> CONFIRMED -> NO_SHOW
        PENDING -> EXPIRED
        PENDING / CONFIRMED -> CANCELLED

    Transitions are enforced by the model methods ``confirm`` / ``cancel`` /
    ``expire`` / ``mark_no_show``; an illegal transition raises
    ``ReservationStateError``. Every legal transition bumps ``version``.
    """

    TYPE_RESTAURANT = "restaurant"
    TYPE_HOTEL = "hotel"
    TYPE_CHOICES = (
        (TYPE_RESTAURANT, "Restaurant"),
        (TYPE_HOTEL, "Hotel"),
    )

    STATUS_PENDING = "PENDING"
    STATUS_CONFIRMED = "CONFIRMED"
    STATUS_EXPIRED = "EXPIRED"
    STATUS_CANCELLED = "CANCELLED"
    STATUS_NO_SHOW = "NO_SHOW"
    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_CONFIRMED, "Confirmed"),
        (STATUS_EXPIRED, "Expired"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_NO_SHOW, "No Show"),
    )

    # Legal from-statuses per transition (P5-D1). The target status is implicit
    # in the method name (confirm -> CONFIRMED, cancel -> CANCELLED, ...).
    _TRANSITIONS = {
        "confirm": (STATUS_PENDING,),
        "cancel": (STATUS_PENDING, STATUS_CONFIRMED),
        "expire": (STATUS_PENDING,),
        "mark_no_show": (STATUS_CONFIRMED,),
    }

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reservations",
        help_text="User who owns the reservation",
    )
    reservation_type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
        help_text="Kind of reservation: restaurant or hotel",
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        help_text="PENDING -> CONFIRMED -> NO_SHOW | PENDING -> EXPIRED | PENDING/CONFIRMED -> CANCELLED",
    )
    idempotency_key = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Client-supplied idempotency key (unique where present)",
    )
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text="0 for restaurants; display-only room charge for hotels (P5-D7)",
    )
    currency = models.CharField(max_length=3, default="INR")
    held_at = models.DateTimeField(default=timezone.now, help_text="When the hold was created")
    expires_at = models.DateTimeField(
        help_text="When a PENDING reservation expires (held_at + VIAGGIO_HOLD_MINUTES)"
    )
    confirmed_at = models.DateTimeField(null=True, blank=True, help_text="When the reservation was confirmed")
    cancelled_at = models.DateTimeField(null=True, blank=True, help_text="When the reservation was cancelled")
    cancellation_reason = models.TextField(
        null=True, blank=True, help_text="Free-text cancellation reason"
    )
    version = models.IntegerField(
        default=0, help_text="Optimistic-concurrency counter, bumped on every transition"
    )

    class Meta:
        db_table = "bookings_reservation"
        indexes = [
            models.Index(fields=["status", "expires_at"], name="idx_booking_status_expires"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uniq_booking_idem_key",
            ),
        ]

    # --- state machine (P5-D1) --------------------------------------------

    def _validate(self, name):
        """Raise ``ReservationStateError`` unless the current status allows ``name``."""
        if self.status not in self._TRANSITIONS[name]:
            raise ReservationStateError(self.id, self.status, name)

    def confirm(self, now=None):
        """PENDING -> CONFIRMED. Sets ``confirmed_at``, bumps ``version``."""
        now = now or timezone.now()
        self._validate("confirm")
        self.status = self.STATUS_CONFIRMED
        self.confirmed_at = now
        self.version += 1
        self.save()
        return self

    def cancel(self, reason=None, now=None):
        """PENDING|CONFIRMED -> CANCELLED. Sets ``cancelled_at`` + reason, bumps ``version``."""
        now = now or timezone.now()
        self._validate("cancel")
        self.status = self.STATUS_CANCELLED
        self.cancelled_at = now
        self.cancellation_reason = reason
        self.version += 1
        self.save()
        return self

    def expire(self, now=None):
        """PENDING -> EXPIRED (hold lapsed). Bumps ``version``."""
        now = now or timezone.now()
        self._validate("expire")
        self.status = self.STATUS_EXPIRED
        self.version += 1
        self.save()
        return self

    def mark_no_show(self, now=None):
        """CONFIRMED -> NO_SHOW (slot passed without check-in). Bumps ``version``."""
        now = now or timezone.now()
        self._validate("mark_no_show")
        self.status = self.STATUS_NO_SHOW
        self.version += 1
        self.save()
        return self

    def __str__(self):
        return f"Reservation({self.reservation_type}, {self.status}, v{self.version})"


#: Reservation statuses that block a slot or room (P5-D3): a PENDING hold and
#: a CONFIRMED booking both occupy the slot; terminal states never do.
BLOCKING_STATUSES = (Reservation.STATUS_PENDING, Reservation.STATUS_CONFIRMED)

#: Longest hotel stay supported in v1 (P5-D5).
MAX_STAY_NIGHTS = 30


class Payment(AuditModel):
    """
    A (simulated) payment attached to a reservation (P5-D7).

    v1 never charges: on confirm, one row is written with
    ``payment_method='simulated'``, ``status='SUCCESS'`` and a synthetic
    provider transaction id.
    """

    METHOD_CARD = "card"
    METHOD_UPI = "upi"
    METHOD_SIMULATED = "simulated"
    METHOD_CHOICES = (
        (METHOD_CARD, "Card"),
        (METHOD_UPI, "UPI"),
        (METHOD_SIMULATED, "Simulated"),
    )

    STATUS_PENDING = "PENDING"
    STATUS_SUCCESS = "SUCCESS"
    STATUS_FAILED = "FAILED"
    STATUS_REFUNDED = "REFUNDED"
    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_SUCCESS, "Success"),
        (STATUS_FAILED, "Failed"),
        (STATUS_REFUNDED, "Refunded"),
    )

    reservation = models.ForeignKey(
        Reservation,
        on_delete=models.CASCADE,
        related_name="payments",
        help_text="Reservation this payment belongs to",
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default="INR")
    payment_method = models.CharField(max_length=30, choices=METHOD_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    provider_transaction_id = models.CharField(
        max_length=255, blank=True, default="", help_text="e.g. 'sim-<12 hex>' for the stub"
    )
    attempted_at = models.DateTimeField(default=timezone.now, help_text="When the payment was attempted")
    completed_at = models.DateTimeField(null=True, blank=True, help_text="When the payment completed")
    failure_reason = models.TextField(null=True, blank=True, help_text="Reason when status=FAILED")
    metadata = models.JSONField(default=dict, blank=True, help_text="Provider metadata")

    class Meta:
        db_table = "bookings_payment"

    def __str__(self):
        return f"Payment({self.payment_method}, {self.status}, {self.amount})"


class IdempotencyKey(models.Model):
    """
    Client-supplied idempotency replay cache (P5-D6).

    BigAutoField PK — dense, high-churn rows with a 24 h TTL. Key scope is
    ``(user, key)``; a NULL user (anonymous) may repeat — PostgreSQL treats
    NULLs as distinct in a unique constraint, which is the documented v1 edge.
    """

    id = models.BigAutoField(
        primary_key=True, help_text="Dense integer primary key (high churn)"
    )
    key = models.CharField(max_length=128, help_text="Client-supplied idempotency key")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        help_text="User who supplied the key (null for anonymous)",
    )
    endpoint = models.CharField(max_length=200, help_text="Endpoint the key was first used on")
    method = models.CharField(max_length=10, help_text="HTTP method the key was first used with")
    status_code = models.IntegerField(help_text="Status code of the stored (2xx) response")
    response_body = models.JSONField(help_text="Serialized response body for byte-for-byte replay")
    created_at = models.DateTimeField(default=timezone.now, help_text="When the key was first stored")
    expires_at = models.DateTimeField(help_text="When the key expires (created_at + TTL)")

    class Meta:
        db_table = "bookings_idempotencykey"
        constraints = [
            models.UniqueConstraint(fields=["user", "key"], name="uniq_idem_user_key"),
        ]

    def __str__(self):
        return f"IdempotencyKey(user={self.user_id}, {self.key}, {self.endpoint})"


class RestaurantReservation(AuditModel):
    """
    Restaurant-specific fields for a reservation (data-model §2.3, P5-D3).

    v1 books exactly one table — the ``tables`` M2M holds a single row
    (combined multi-table booking is schema-only). The occupied interval is
    ``[time_slot_start, time_slot_end)`` with ``time_slot_end`` =
    start + ``restaurant.average_meal_duration_min``.
    """

    reservation = models.OneToOneField(
        Reservation,
        on_delete=models.CASCADE,
        related_name="restaurant_reservation",
        help_text="Base reservation aggregate (reservation_type='restaurant')",
    )
    restaurant = models.ForeignKey(
        "restaurants.Restaurant",
        on_delete=models.CASCADE,
        related_name="reservations",
        help_text="Restaurant venue",
    )
    tables = models.ManyToManyField(
        "restaurants.Table",
        related_name="reservations",
        help_text="Booked tables (v1: exactly one row, P5-D3)",
    )
    party_size = models.PositiveIntegerField(help_text="Guests at the reservation")
    date = models.DateField(help_text="Reservation date (IST wall clock)")
    time_slot_start = models.TimeField(help_text="Slot start (30-min boundary, P5-D3)")
    time_slot_end = models.TimeField(
        help_text="Slot end = start + average_meal_duration_min (cross-midnight unsupported in v1)"
    )
    special_requests = models.TextField(blank=True, default="")

    class Meta:
        db_table = "bookings_restaurantreservation"
        indexes = [
            models.Index(fields=["restaurant", "date"], name="idx_restrres_restaurant_date"),
        ]

    def __str__(self):
        return (
            f"RestaurantReservation({self.restaurant.place.name}, "
            f"{self.date} {self.time_slot_start:%H:%M})"
        )


class HotelReservation(AuditModel):
    """
    Hotel-specific fields for a reservation (data-model §2.4, P5-D5).

    Stay = nights ``[check_in_date, check_out_date)`` (half-open).
    ``clean()`` enforces ``check_out_date > check_in_date``, the
    ``MAX_STAY_NIGHTS`` cap, and ``guests <= room_type.capacity``.
    """

    reservation = models.OneToOneField(
        Reservation,
        on_delete=models.CASCADE,
        related_name="hotel_reservation",
        help_text="Base reservation aggregate (reservation_type='hotel')",
    )
    hotel = models.ForeignKey(
        "hotels.Hotel",
        on_delete=models.CASCADE,
        related_name="reservations",
        help_text="Hotel venue",
    )
    room = models.ForeignKey(
        "hotels.Room",
        on_delete=models.CASCADE,
        related_name="reservations",
        help_text="Specific room assigned (row-lock choke point, P5-D5)",
    )
    room_type = models.ForeignKey(
        "hotels.RoomType",
        on_delete=models.CASCADE,
        related_name="reservations",
        help_text="Room class the stay was booked under",
    )
    check_in_date = models.DateField(help_text="First night (inclusive)")
    check_out_date = models.DateField(help_text="Departure date (exclusive)")
    guests = models.PositiveIntegerField(help_text="Guests (must fit room_type.capacity)")
    special_requests = models.TextField(blank=True, default="")

    class Meta:
        db_table = "bookings_hotelreservation"
        indexes = [
            models.Index(fields=["hotel", "check_in_date"], name="idx_hotres_hotel_checkin"),
        ]

    def clean(self):
        super().clean()
        if self.check_in_date and self.check_out_date:
            if self.check_out_date <= self.check_in_date:
                raise ValidationError(
                    {"check_out_date": "check_out_date must be after check_in_date."}
                )
            nights = (self.check_out_date - self.check_in_date).days
            if nights > MAX_STAY_NIGHTS:
                raise ValidationError(
                    {
                        "check_out_date": (
                            f"Stays longer than {MAX_STAY_NIGHTS} nights are not supported."
                        )
                    }
                )
        if self.guests and self.room_type_id:
            room_type = self.room_type
            if self.guests > room_type.capacity:
                raise ValidationError(
                    {
                        "guests": (
                            f"guests cannot exceed the room type capacity "
                            f"({room_type.capacity})."
                        )
                    }
                )

    def __str__(self):
        return (
            f"HotelReservation({self.hotel.place.name}, "
            f"{self.check_in_date}..{self.check_out_date})"
        )

