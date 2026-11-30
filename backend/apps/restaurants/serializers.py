"""
Serializers for the restaurants read & availability APIs (P5-F6).
"""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.places.serializers import LOCATION_SCHEMA

from .models import Restaurant, Table


class TableSummarySerializer(serializers.ModelSerializer):
    """Compact table representation inside restaurant detail."""

    class Meta:
        model = Table
        fields = ["id", "table_number", "capacity", "table_type"]
        read_only_fields = fields


class AvailableTableSerializer(serializers.ModelSerializer):
    """Available table representation for availability queries."""

    class Meta:
        model = Table
        fields = ["id", "table_number", "capacity", "table_type", "is_combinable"]
        read_only_fields = fields


class RestaurantDetailSerializer(serializers.ModelSerializer):
    """Venue detail for GET /api/v1/restaurants/{place_id}/."""

    place_id = serializers.UUIDField(source="place.id")
    name = serializers.CharField(source="place.name")
    slug = serializers.CharField(source="place.slug")
    category = serializers.CharField(source="place.category")
    location = serializers.SerializerMethodField()
    price_level = serializers.IntegerField(source="place.price_level", allow_null=True)
    rating = serializers.FloatField(source="place.rating", allow_null=True)
    tables = serializers.SerializerMethodField()

    class Meta:
        model = Restaurant
        fields = [
            "place_id",
            "name",
            "slug",
            "category",
            "location",
            "price_level",
            "rating",
            "cuisine_types",
            "average_meal_duration_min",
            "max_party_size",
            "accepts_reservations",
            "tables",
        ]
        read_only_fields = fields

    @extend_schema_field(LOCATION_SCHEMA)
    def get_location(self, obj):
        loc = obj.place.location
        if loc is None:
            return None
        return {"lat": round(loc.y, 6), "lng": round(loc.x, 6)}

    @extend_schema_field(TableSummarySerializer(many=True))
    def get_tables(self, obj):
        active_tables = obj.tables.filter(is_active=True).order_by("table_number")
        return TableSummarySerializer(active_tables, many=True).data


class RestaurantAvailabilityQuerySerializer(serializers.Serializer):
    """Query parameters for GET /api/v1/restaurants/{place_id}/availability/."""

    date = serializers.DateField(required=True)
    party_size = serializers.IntegerField(required=True, min_value=1)
    time = serializers.TimeField(required=False, allow_null=True)
