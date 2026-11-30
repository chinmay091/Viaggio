"""
Restaurants venue detail & availability read API views (P5-F6).
"""

import uuid as uuid_lib

from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.bookings import services

from .models import Restaurant
from .serializers import (
    AvailableTableSerializer,
    RestaurantAvailabilityQuerySerializer,
    RestaurantDetailSerializer,
)


def _get_active_restaurant(place_id: str) -> Restaurant:
    """Resolve active Restaurant by place UUID, or raise 404."""
    try:
        pk = uuid_lib.UUID(str(place_id))
    except (ValueError, AttributeError, TypeError):
        raise NotFound("Restaurant not found.")

    restaurant = (
        Restaurant.objects.select_related("place")
        .prefetch_related("tables")
        .filter(place_id=pk, place__is_active=True)
        .first()
    )
    if restaurant is None:
        raise NotFound("Restaurant not found.")
    return restaurant


class RestaurantDetailView(APIView):
    """GET /api/v1/restaurants/{place_id}/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: RestaurantDetailSerializer},
        summary="Get restaurant venue detail",
        description="Returns place identity, reservation settings, and active tables.",
    )
    def get(self, request, place_id):
        restaurant = _get_active_restaurant(place_id)
        return Response(RestaurantDetailSerializer(restaurant).data)


class RestaurantAvailabilityView(APIView):
    """GET /api/v1/restaurants/{place_id}/availability/?date=&party_size=&time="""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(name="date", type=str, required=True, description="YYYY-MM-DD"),
            OpenApiParameter(name="party_size", type=int, required=True, description="Party size (>= 1)"),
            OpenApiParameter(name="time", type=str, required=False, description="Optional HH:MM on 30-min boundary"),
        ],
        responses={200: AvailableTableSerializer(many=True)},
        summary="Check restaurant table availability",
        description=(
            "Returns active tables seating party_size with no blocking reservation. "
            "Without time, returns tables free all day; past dates return []."
        ),
    )
    def get(self, request, place_id):
        restaurant = _get_active_restaurant(place_id)

        query_serializer = RestaurantAvailabilityQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        params = query_serializer.validated_data

        booking_date = params["date"]
        party_size = params["party_size"]
        slot_start = params.get("time")

        if slot_start is not None:
            if slot_start.minute not in (0, 30) or slot_start.second != 0 or slot_start.microsecond != 0:
                raise ValidationError({"time": "time must be on a 30-minute boundary."})
            try:
                services.slot_end(slot_start, restaurant.average_meal_duration_min)
            except ValueError as exc:
                raise ValidationError({"time": str(exc)})

        today = timezone.localdate()
        if booking_date < today or not restaurant.accepts_reservations:
            return Response([])

        tables = services.available_tables(
            restaurant,
            booking_date,
            party_size,
            slot_start=slot_start,
        )
        return Response(AvailableTableSerializer(tables, many=True).data)
