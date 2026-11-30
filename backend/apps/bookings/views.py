"""
Booking write & my-bookings API views (P5-F5).

Concurrency protocol (P5-D4 / P5-D5):
    Inside ``transaction.atomic()``, acquire ``select_for_update()`` on the
    target ``Table`` or ``Room`` row, re-run the overlap check against
    ``BLOCKING_STATUSES``, and create the ``Reservation`` + submodel.
    Conflicts raise ``BookingConflictError`` (409) via the standard envelope.
"""

import uuid as uuid_lib
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.models import OutboxEvent
from apps.hotels.models import Hotel, Room
from apps.restaurants.models import Restaurant, Table

from . import services
from .exceptions import BookingConflictError
from .models import (
    BLOCKING_STATUSES,
    MAX_STAY_NIGHTS,
    HotelReservation,
    Payment,
    Reservation,
    RestaurantReservation,
)
from .serializers import (
    CancelBookingSerializer,
    HotelBookingCreateSerializer,
    ReservationSerializer,
    RestaurantBookingCreateSerializer,
)


def _get_user_reservation_for_update(reservation_id: str, user) -> Reservation:
    """
    Lock and return the user's reservation, or raise 404 (no existence oracle).
    """
    try:
        pk = uuid_lib.UUID(str(reservation_id))
    except (ValueError, AttributeError, TypeError):
        raise NotFound("Reservation not found.")

    reservation = (
        Reservation.objects.select_for_update()
        .filter(pk=pk, user=user)
        .first()
    )
    if reservation is None:
        raise NotFound("Reservation not found.")
    return reservation


class RestaurantBookingCreateView(APIView):
    """POST /api/v1/bookings/restaurant/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=RestaurantBookingCreateSerializer,
        responses={201: ReservationSerializer},
        summary="Create a restaurant table reservation (PENDING hold)",
        description=(
            "Locks the target table row, verifies slot availability on 30-min "
            "boundaries, and creates a PENDING reservation hold."
        ),
    )
    def post(self, request):
        serializer = RestaurantBookingCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        restaurant = (
            Restaurant.objects.select_related("place")
            .filter(place_id=data["place_id"], place__is_active=True)
            .first()
        )
        if restaurant is None:
            raise NotFound("Restaurant not found.")

        now = timezone.now()
        today = timezone.localdate(now)
        booking_date = data["date"]
        slot_start = data["time"]
        party_size = data["party_size"]

        with transaction.atomic():
            table = (
                Table.objects.select_for_update()
                .filter(pk=data["table_id"], restaurant=restaurant, is_active=True)
                .first()
            )
            if table is None:
                raise NotFound("Table not found.")

            if not restaurant.accepts_reservations:
                raise ValidationError({"place_id": "This restaurant is not accepting reservations."})
            if party_size > restaurant.max_party_size:
                raise ValidationError(
                    {"party_size": f"Party size cannot exceed {restaurant.max_party_size}."}
                )
            if party_size > table.capacity:
                raise ValidationError(
                    {"party_size": f"Party size cannot exceed table capacity ({table.capacity})."}
                )
            if booking_date < today:
                raise ValidationError({"date": "Reservation date cannot be in the past."})
            if slot_start.minute not in (0, 30) or slot_start.second != 0 or slot_start.microsecond != 0:
                raise ValidationError(
                    {"time": "Reservation time must be on a 30-minute boundary."}
                )
            try:
                end = services.slot_end(slot_start, restaurant.average_meal_duration_min)
            except ValueError as exc:
                raise ValidationError({"time": str(exc)})

            has_conflict = RestaurantReservation.objects.filter(
                restaurant=restaurant,
                date=booking_date,
                tables=table,
                reservation__status__in=BLOCKING_STATUSES,
                time_slot_start__lt=end,
                time_slot_end__gt=slot_start,
            ).exists()
            if has_conflict:
                raise BookingConflictError(
                    detail="Table is not available for the requested slot.",
                    code="SLOT_CONFLICT",
                )

            expires_at = now + timedelta(minutes=settings.VIAGGIO_HOLD_MINUTES)
            reservation = Reservation.objects.create(
                user=request.user,
                reservation_type=Reservation.TYPE_RESTAURANT,
                status=Reservation.STATUS_PENDING,
                held_at=now,
                expires_at=expires_at,
                total_amount=Decimal("0.00"),
            )
            rr = RestaurantReservation.objects.create(
                reservation=reservation,
                restaurant=restaurant,
                party_size=party_size,
                date=booking_date,
                time_slot_start=slot_start,
                time_slot_end=end,
                special_requests=data["special_requests"],
            )
            rr.tables.add(table)

        reservation = (
            Reservation.objects.select_related("restaurant_reservation__restaurant__place")
            .prefetch_related("restaurant_reservation__tables")
            .get(pk=reservation.pk)
        )
        return Response(ReservationSerializer(reservation).data, status=status.HTTP_201_CREATED)


class HotelBookingCreateView(APIView):
    """POST /api/v1/bookings/hotel/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=HotelBookingCreateSerializer,
        responses={201: ReservationSerializer},
        summary="Create a hotel room reservation (PENDING hold)",
        description=(
            "Locks the target room row, verifies stay availability [check_in, check_out), "
            "and creates a PENDING reservation hold."
        ),
    )
    def post(self, request):
        serializer = HotelBookingCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        hotel = (
            Hotel.objects.select_related("place")
            .filter(place_id=data["place_id"], place__is_active=True)
            .first()
        )
        if hotel is None:
            raise NotFound("Hotel not found.")

        now = timezone.now()
        today = timezone.localdate(now)
        check_in_date = data["check_in_date"]
        check_out_date = data["check_out_date"]
        guests = data["guests"]

        with transaction.atomic():
            room = (
                Room.objects.select_for_update()
                .select_related("room_type")
                .filter(pk=data["room_id"], room_type__hotel=hotel, is_active=True)
                .first()
            )
            if room is None:
                raise NotFound("Room not found.")

            if check_in_date < today:
                raise ValidationError({"check_in_date": "Check-in date cannot be in the past."})
            if check_out_date <= check_in_date:
                raise ValidationError(
                    {"check_out_date": "check_out_date must be after check_in_date."}
                )
            nights = (check_out_date - check_in_date).days
            if nights > MAX_STAY_NIGHTS:
                raise ValidationError(
                    {"check_out_date": f"Stays longer than {MAX_STAY_NIGHTS} nights are not supported."}
                )
            if guests > room.room_type.capacity:
                raise ValidationError(
                    {"guests": f"guests cannot exceed room type capacity ({room.room_type.capacity})."}
                )

            has_conflict = HotelReservation.objects.filter(
                hotel=hotel,
                room=room,
                reservation__status__in=BLOCKING_STATUSES,
                check_in_date__lt=check_out_date,
                check_out_date__gt=check_in_date,
            ).exists()
            if has_conflict:
                raise BookingConflictError(
                    detail="Room is not available for the requested dates.",
                    code="STAY_CONFLICT",
                )

            expires_at = now + timedelta(minutes=settings.VIAGGIO_HOLD_MINUTES)
            total_amount = room.room_type.base_price_per_night * nights
            reservation = Reservation.objects.create(
                user=request.user,
                reservation_type=Reservation.TYPE_HOTEL,
                status=Reservation.STATUS_PENDING,
                held_at=now,
                expires_at=expires_at,
                total_amount=total_amount,
            )
            HotelReservation.objects.create(
                reservation=reservation,
                hotel=hotel,
                room=room,
                room_type=room.room_type,
                check_in_date=check_in_date,
                check_out_date=check_out_date,
                guests=guests,
                special_requests=data["special_requests"],
            )

        reservation = Reservation.objects.select_related(
            "hotel_reservation__hotel__place",
            "hotel_reservation__room",
            "hotel_reservation__room_type",
        ).get(pk=reservation.pk)
        return Response(ReservationSerializer(reservation).data, status=status.HTTP_201_CREATED)


class MyBookingsListView(generics.ListAPIView):
    """GET /api/v1/bookings/my/"""

    permission_classes = [IsAuthenticated]
    serializer_class = ReservationSerializer

    def get_queryset(self):
        return (
            Reservation.objects.filter(user=self.request.user)
            .select_related(
                "restaurant_reservation__restaurant__place",
                "hotel_reservation__hotel__place",
                "hotel_reservation__room",
                "hotel_reservation__room_type",
            )
            .prefetch_related("restaurant_reservation__tables")
            .order_by("-created_at")
        )

    @extend_schema(
        responses={200: ReservationSerializer(many=True)},
        summary="List my reservations",
        description="Returns the authenticated user's reservations, newest first.",
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class BookingConfirmView(APIView):
    """POST /api/v1/bookings/{id}/confirm/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        responses={200: ReservationSerializer},
        summary="Confirm a pending reservation",
        description=(
            "Transitions PENDING -> CONFIRMED, writes a simulated Payment stub, "
            "and emits a reservation.confirmed OutboxEvent in the same transaction."
        ),
    )
    def post(self, request, reservation_id):
        now = timezone.now()
        with transaction.atomic():
            reservation = _get_user_reservation_for_update(reservation_id, request.user)
            if reservation.status != Reservation.STATUS_PENDING:
                raise BookingConflictError(
                    detail="Only pending reservations can be confirmed.",
                    code="RESERVATION_NOT_PENDING",
                )
            if now >= reservation.expires_at:
                raise BookingConflictError(
                    detail="Reservation hold has expired.",
                    code="RESERVATION_EXPIRED",
                )

            reservation.confirm(now=now)
            Payment.objects.create(
                reservation=reservation,
                amount=reservation.total_amount,
                currency=reservation.currency,
                payment_method=Payment.METHOD_SIMULATED,
                status=Payment.STATUS_SUCCESS,
                provider_transaction_id=f"sim-{uuid_lib.uuid4().hex[:12]}",
                attempted_at=now,
                completed_at=now,
            )
            OutboxEvent.objects.create(
                event_type="reservation.confirmed",
                aggregate_type="reservation",
                aggregate_id=reservation.id,
                payload={
                    "reservation_id": str(reservation.id),
                    "user_id": str(reservation.user_id),
                    "reservation_type": reservation.reservation_type,
                    "confirmed_at": now.isoformat(),
                },
            )

        return Response(ReservationSerializer(reservation).data, status=status.HTTP_200_OK)


class BookingCancelView(APIView):
    """POST /api/v1/bookings/{id}/cancel/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=CancelBookingSerializer,
        responses={200: ReservationSerializer},
        summary="Cancel a reservation",
        description=(
            "Cancels a PENDING or CONFIRMED reservation before its slot start / check-in date "
            "and emits a reservation.cancelled OutboxEvent in the same transaction."
        ),
    )
    def post(self, request, reservation_id):
        serializer = CancelBookingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reason = serializer.validated_data.get("reason")
        now = timezone.now()

        with transaction.atomic():
            reservation = _get_user_reservation_for_update(reservation_id, request.user)
            if reservation.status not in (
                Reservation.STATUS_PENDING,
                Reservation.STATUS_CONFIRMED,
            ):
                raise BookingConflictError(
                    detail="Reservation cannot be cancelled in its current state.",
                    code="RESERVATION_NOT_CANCELLABLE",
                )

            if reservation.reservation_type == Reservation.TYPE_RESTAURANT:
                rr = reservation.restaurant_reservation
                slot_start_dt = timezone.make_aware(
                    datetime.combine(rr.date, rr.time_slot_start),
                    timezone.get_current_timezone(),
                )
                if now >= slot_start_dt:
                    raise BookingConflictError(
                        detail="Cannot cancel a reservation after its slot has started.",
                        code="ALREADY_STARTED",
                    )
            else:
                hr = reservation.hotel_reservation
                if timezone.localdate(now) >= hr.check_in_date:
                    raise BookingConflictError(
                        detail="Cannot cancel a reservation on or after its check-in date.",
                        code="ALREADY_STARTED",
                    )

            reservation.cancel(reason=reason, now=now)
            OutboxEvent.objects.create(
                event_type="reservation.cancelled",
                aggregate_type="reservation",
                aggregate_id=reservation.id,
                payload={
                    "reservation_id": str(reservation.id),
                    "user_id": str(reservation.user_id),
                    "reservation_type": reservation.reservation_type,
                    "reason": reason or "",
                    "cancelled_at": now.isoformat(),
                },
            )

        return Response(ReservationSerializer(reservation).data, status=status.HTTP_200_OK)
