from django.urls import path

from .views import HotelAvailabilityView, HotelDetailView

# `<str:place_id>` so malformed UUIDs reach the view and return the 404 JSON envelope.
urlpatterns = [
    path("<str:place_id>/", HotelDetailView.as_view(), name="hotel-detail"),
    path(
        "<str:place_id>/availability/",
        HotelAvailabilityView.as_view(),
        name="hotel-availability",
    ),
]
