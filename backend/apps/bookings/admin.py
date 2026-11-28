"""
Admin registrations for the bookings app (P5-F1).
"""

from django.contrib import admin

from .models import IdempotencyKey, Payment, Reservation


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "reservation_type",
        "status",
        "version",
        "held_at",
        "expires_at",
        "created_at",
    )
    list_filter = ("status", "reservation_type")
    search_fields = ("user__email", "idempotency_key")
    readonly_fields = ("created_at", "updated_at", "version")


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "reservation",
        "payment_method",
        "status",
        "amount",
        "currency",
        "attempted_at",
    )
    list_filter = ("payment_method", "status")
    search_fields = ("reservation__user__email", "provider_transaction_id")


@admin.register(IdempotencyKey)
class IdempotencyKeyAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "key", "endpoint", "method", "status_code", "created_at", "expires_at")
    list_filter = ("method",)
    search_fields = ("user__email", "key", "endpoint")
