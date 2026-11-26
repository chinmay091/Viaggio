"""
Admin registrations for the recommendations app (P4-F1).
"""

from django.contrib import admin

from .models import Recommendation, RecommendationJob, UserInteraction


@admin.register(RecommendationJob)
class RecommendationJobAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "session_id",
        "status",
        "provider",
        "top_n",
        "created_at",
        "completed_at",
    )
    list_filter = ("status", "provider")
    search_fields = ("user__email", "session_id")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Recommendation)
class RecommendationAdmin(admin.ModelAdmin):
    list_display = ("id", "job", "place", "rank", "score")
    list_filter = ("job__status",)
    search_fields = ("job__user__email", "place__name")


@admin.register(UserInteraction)
class UserInteractionAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "place", "interaction_type", "created_at")
    list_filter = ("interaction_type",)
    search_fields = ("user__email", "place__name")
