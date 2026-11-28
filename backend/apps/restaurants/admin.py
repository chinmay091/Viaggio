"""
Admin registrations for the restaurants app (P5-F2).
"""

from django.contrib import admin

from .models import Restaurant, Table


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "place",
        "accepts_reservations",
        "average_meal_duration_min",
        "max_party_size",
        "created_at",
    )
    list_filter = ("accepts_reservations",)
    search_fields = ("place__name", "place__slug")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("place",)


@admin.register(Table)
class TableAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "restaurant",
        "table_number",
        "capacity",
        "table_type",
        "is_combinable",
        "is_active",
    )
    list_filter = ("table_type", "is_active", "is_combinable")
    search_fields = ("restaurant__place__name", "table_number")
    raw_id_fields = ("restaurant",)
