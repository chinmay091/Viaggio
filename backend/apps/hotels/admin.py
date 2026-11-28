"""
Admin registrations for the hotels app (P5-F2).
"""

from django.contrib import admin

from .models import Hotel, Room, RoomType


@admin.register(Hotel)
class HotelAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "place",
        "star_rating",
        "total_rooms",
        "check_in_time",
        "check_out_time",
        "created_at",
    )
    list_filter = ("star_rating",)
    search_fields = ("place__name", "place__slug")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("place",)


@admin.register(RoomType)
class RoomTypeAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "hotel",
        "name",
        "capacity",
        "base_price_per_night",
    )
    list_filter = ("hotel",)
    search_fields = ("hotel__place__name", "name")
    raw_id_fields = ("hotel",)


@admin.register(Room)
class RoomAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "room_type",
        "room_number",
        "floor",
        "is_active",
    )
    list_filter = ("is_active",)
    search_fields = ("room_type__hotel__place__name", "room_number")
    raw_id_fields = ("room_type",)
