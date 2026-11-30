"""
Serializers for the hotels read & availability APIs (P5-F6).
"""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.places.serializers import LOCATION_SCHEMA

from .models import Hotel, Room, RoomType


class RoomTypeSummarySerializer(serializers.ModelSerializer):
    """Compact room-type representation inside hotel detail."""

    class Meta:
        model = RoomType
        fields = ["id", "name", "capacity", "base_price_per_night"]
        read_only_fields = fields


class AvailableRoomTypeSerializer(serializers.ModelSerializer):
    """Nested room-type info inside an available room item."""

    class Meta:
        model = RoomType
        fields = ["id", "name", "base_price_per_night"]
        read_only_fields = fields


class AvailableRoomSerializer(serializers.ModelSerializer):
    """Available room representation for hotel availability queries."""

    room_type = AvailableRoomTypeSerializer(read_only=True)

    class Meta:
        model = Room
        fields = ["id", "room_number", "floor", "room_type"]
        read_only_fields = fields


class HotelDetailSerializer(serializers.ModelSerializer):
    """Venue detail for GET /api/v1/hotels/{place_id}/."""

    place_id = serializers.UUIDField(source="place.id")
    name = serializers.CharField(source="place.name")
    slug = serializers.CharField(source="place.slug")
    category = serializers.CharField(source="place.category")
    location = serializers.SerializerMethodField()
    price_level = serializers.IntegerField(source="place.price_level", allow_null=True)
    rating = serializers.FloatField(source="place.rating", allow_null=True)
    room_types = serializers.SerializerMethodField()

    class Meta:
        model = Hotel
        fields = [
            "place_id",
            "name",
            "slug",
            "category",
            "location",
            "price_level",
            "rating",
            "star_rating",
            "check_in_time",
            "check_out_time",
            "amenities",
            "room_types",
        ]
        read_only_fields = fields

    @extend_schema_field(LOCATION_SCHEMA)
    def get_location(self, obj):
        loc = obj.place.location
        if loc is None:
            return None
        return {"lat": round(loc.y, 6), "lng": round(loc.x, 6)}

    @extend_schema_field(RoomTypeSummarySerializer(many=True))
    def get_room_types(self, obj):
        return RoomTypeSummarySerializer(
            obj.room_types.all().order_by("base_price_per_night", "name"),
            many=True,
        ).data


class HotelAvailabilityQuerySerializer(serializers.Serializer):
    """Query parameters for GET /api/v1/hotels/{place_id}/availability/."""

    check_in = serializers.DateField(required=True)
    check_out = serializers.DateField(required=True)
    guests = serializers.IntegerField(required=True, min_value=1)
