from django.urls import path

from .views import RestaurantAvailabilityView, RestaurantDetailView

# `<str:place_id>` so malformed UUIDs reach the view and return the 404 JSON envelope.
urlpatterns = [
    path("<str:place_id>/", RestaurantDetailView.as_view(), name="restaurant-detail"),
    path(
        "<str:place_id>/availability/",
        RestaurantAvailabilityView.as_view(),
        name="restaurant-availability",
    ),
]
