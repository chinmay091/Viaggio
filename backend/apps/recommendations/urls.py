from django.urls import path

from .views import NextStopView, RecommendationCreateView, RecommendationJobView

# Note: `<str:job_id>` (not `<uuid:job_id>`) so that malformed UUIDs reach the
# view and return the standard JSON 404 error envelope.
urlpatterns = [
    path("", RecommendationCreateView.as_view(), name="recommendations-create"),
    path("next/", NextStopView.as_view(), name="recommendations-next"),  # before <job_id>
    path("<str:job_id>/", RecommendationJobView.as_view(), name="recommendations-job"),
]
