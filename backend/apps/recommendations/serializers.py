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


class WeatherNowSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField()
    temperature_c = serializers.DecimalField(max_digits=5, decimal_places=2, allow_null=True)
    precipitation_probability = serializers.DecimalField(max_digits=5, decimal_places=2, allow_null=True)
    precipitation_mm = serializers.DecimalField(max_digits=6, decimal_places=2, allow_null=True)
    weather_code = serializers.IntegerField(allow_null=True)


class AirQualityNowSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField()
    us_aqi = serializers.IntegerField(allow_null=True)


class ConditionsSerializer(serializers.Serializer):
    """The current hour where the user is. Both blocks are null when nothing is stored."""

    weather = WeatherNowSerializer(allow_null=True)
    air_quality = AirQualityNowSerializer(source="air", allow_null=True)
    outdoor_ok = serializers.BooleanField(allow_null=True)
    problems = serializers.ListField(child=serializers.CharField())


class NextStopSerializer(serializers.Serializer):
    place = PlaceListSerializer()
    walk_minutes = serializers.IntegerField()
    hours = serializers.ChoiceField(
        choices=["listed", "assumed"],
        help_text="listed: the place's own OpenStreetMap hours; assumed: typical hours for its kind",
    )
    open_until = serializers.DateTimeField(allow_null=True, help_text="Listed hours only; null when open 24 hours")
    score = serializers.DecimalField(max_digits=5, decimal_places=2)
    reasons = serializers.ListField(child=serializers.CharField())


class NextStopsSerializer(serializers.Serializer):
    """GET /recommendations/next/."""

    generated_at = serializers.DateTimeField()
    radius_m = serializers.FloatField()
    conditions = ConditionsSerializer()
    considered = serializers.IntegerField(help_text="Visitable places within the radius that were scored")
    left_out_closed = serializers.IntegerField(help_text="Of those, closed on arrival or within 30 minutes after")
    results = NextStopSerializer(many=True)
