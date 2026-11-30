"""
Admin registrations for the notifications app (P5-F7).
"""

from django.contrib import admin

from .models import Notification


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "event_type", "channel", "title", "read_at", "created_at")
    list_filter = ("event_type", "channel")
    search_fields = ("user__email", "title")
    readonly_fields = ("created_at", "updated_at")
