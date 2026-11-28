"""
Serializers for the recommendations API (P4-F4).

The create (sync) and poll endpoints share one response envelope:
``{"job": <RecommendationJobSerializer>, "recommendations": [<items>]}``.
Each item carries the ``PlaceListSerializer`` place card plus its rank,
score (0-100) and human reasons (P4-D2).
"""

from rest_framework import serializers

from apps.places.serializers import PlaceListSerializer

from .models import Recommendation, RecommendationJob


class RecommendationJobSerializer(serializers.ModelSerializer):
    class Meta:
        model = RecommendationJob
        fields = (
            "id",
            "user",
            "session_id",
            "lat",
            "lng",
            "radius_m",
            "provider",
            "top_n",
            "status",
            "started_at",
            "completed_at",
            "error",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class RecommendationItemSerializer(serializers.ModelSerializer):
    """One ranked item: place card + rank + score + reasons."""

    place = PlaceListSerializer(read_only=True)

    class Meta:
        model = Recommendation
        fields = ("rank", "score", "reasons", "place")
        read_only_fields = fields


class RecommendationResponseSerializer(serializers.Serializer):
    """POST /recommendations/ (sync 200) and GET /recommendations/{job_id}/."""

    job = RecommendationJobSerializer()
    recommendations = RecommendationItemSerializer(many=True)
