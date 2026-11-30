"""
Hotels venue detail & availability read API views (P5-F6).
"""

import uuid as uuid_lib

from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.bookings import services

from .models import Hotel
from .serializers import (
    AvailableRoomSerializer,
    HotelAvailabilityQuerySerializer,
    HotelDetailSerializer,
)


def _get_active_hotel(place_id: str) -> Hotel:
    """Resolve active Hotel by place UUID, or raise 404."""
    try:
        pk = uuid_lib.UUID(str(place_id))
    except (ValueError, AttributeError, TypeError):
        raise NotFound("Hotel not found.")

    hotel = (
        Hotel.objects.select_related("place")
        .prefetch_related("room_types")
        .filter(place_id=pk, place__is_active=True)
        .first()
    )
    if hotel is None:
        raise NotFound("Hotel not found.")
    return hotel


class HotelDetailView(APIView):
    """GET /api/v1/hotels/{place_id}/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: HotelDetailSerializer},
        summary="Get hotel venue detail",
        description="Returns place identity, check-in/out times, amenities, and room types.",
    )
    def get(self, request, place_id):
        hotel = _get_active_hotel(place_id)
        return Response(HotelDetailSerializer(hotel).data)


class HotelAvailabilityView(APIView):
    """GET /api/v1/hotels/{place_id}/availability/?check_in=&check_out=&guests="""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(name="check_in", type=str, required=True, description="YYYY-MM-DD"),
            OpenApiParameter(name="check_out", type=str, required=True, description="YYYY-MM-DD"),
            OpenApiParameter(name="guests", type=int, required=True, description="Guest count (>= 1)"),
        ],
        responses={200: AvailableRoomSerializer(many=True)},
        summary="Check hotel room availability",
        description="Returns active rooms fitting guests with no overlapping stay in [check_in, check_out).",
    )
    def get(self, request, place_id):
        hotel = _get_active_hotel(place_id)

        query_serializer = HotelAvailabilityQuerySerializer(data=request.query_params)
        query_serializer.is_valid(raise_exception=True)
        params = query_serializer.validated_data

        check_in = params["check_in"]
        check_out = params["check_out"]
        guests = params["guests"]

        if check_in < timezone.localdate():
            return Response([])

        try:
            rooms = services.available_rooms(hotel, check_in, check_out, guests)
        except ValueError as exc:
            raise ValidationError({"check_out": str(exc)})

        return Response(AvailableRoomSerializer(rooms, many=True).data)
