"""
Serializers for the bookings write & my-bookings APIs (P5-F5).
"""

from rest_framework import serializers

from .models import Reservation


class RestaurantBookingCreateSerializer(serializers.Serializer):
    """Input payload for POST /api/v1/bookings/restaurant/."""

    place_id = serializers.UUIDField()
    table_id = serializers.UUIDField()
    party_size = serializers.IntegerField(min_value=1)
    date = serializers.DateField()
    time = serializers.TimeField()
    special_requests = serializers.CharField(required=False, allow_blank=True, default="")


class HotelBookingCreateSerializer(serializers.Serializer):
    """Input payload for POST /api/v1/bookings/hotel/."""

    place_id = serializers.UUIDField()
    room_id = serializers.UUIDField()
    check_in_date = serializers.DateField()
    check_out_date = serializers.DateField()
    guests = serializers.IntegerField(min_value=1)
    special_requests = serializers.CharField(required=False, allow_blank=True, default="")


class CancelBookingSerializer(serializers.Serializer):
    """Optional input payload for POST /api/v1/bookings/{id}/cancel/."""

    reason = serializers.CharField(required=False, allow_blank=True, allow_null=True, default=None)


class RestaurantReservationDetailSerializer(serializers.Serializer):
    """Nested restaurant details inside a reservation response."""

    restaurant_name = serializers.CharField(source="restaurant.place.name")
    date = serializers.DateField()
    time_slot_start = serializers.TimeField()
    time_slot_end = serializers.TimeField()
    party_size = serializers.IntegerField()
    table_number = serializers.SerializerMethodField()

    def get_table_number(self, obj) -> str | None:
        table = obj.tables.first()
        return table.table_number if table else None


class HotelReservationDetailSerializer(serializers.Serializer):
    """Nested hotel details inside a reservation response."""

    hotel_name = serializers.CharField(source="hotel.place.name")
    check_in_date = serializers.DateField()
    check_out_date = serializers.DateField()
    room_number = serializers.CharField(source="room.room_number")
    room_type_name = serializers.CharField(source="room_type.name")
    guests = serializers.IntegerField()


class ReservationSerializer(serializers.ModelSerializer):
    """Unified reservation representation for create, confirm, cancel, and my/."""

    restaurant = serializers.SerializerMethodField()
    hotel = serializers.SerializerMethodField()

    class Meta:
        model = Reservation
        fields = [
            "id",
            "reservation_type",
            "status",
            "total_amount",
            "currency",
            "created_at",
            "expires_at",
            "confirmed_at",
            "cancelled_at",
            "restaurant",
            "hotel",
        ]
        read_only_fields = fields

    def get_restaurant(self, obj) -> dict | None:
        if obj.reservation_type != Reservation.TYPE_RESTAURANT:
            return None
        rr = getattr(obj, "restaurant_reservation", None)
        if rr is None:
            return None
        return RestaurantReservationDetailSerializer(rr).data

    def get_hotel(self, obj) -> dict | None:
        if obj.reservation_type != Reservation.TYPE_HOTEL:
            return None
        hr = getattr(obj, "hotel_reservation", None)
        if hr is None:
            return None
        return HotelReservationDetailSerializer(hr).data
