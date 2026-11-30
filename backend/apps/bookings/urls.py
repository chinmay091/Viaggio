from django.urls import path

from .views import (
    BookingCancelView,
    BookingConfirmView,
    HotelBookingCreateView,
    MyBookingsListView,
    RestaurantBookingCreateView,
)

# Note: `<str:reservation_id>` (not `<uuid:...>`) so malformed UUIDs reach the
# view and return the standard JSON 404 error envelope.
urlpatterns = [
    path("restaurant/", RestaurantBookingCreateView.as_view(), name="booking-restaurant-create"),
    path("hotel/", HotelBookingCreateView.as_view(), name="booking-hotel-create"),
    path("my/", MyBookingsListView.as_view(), name="booking-my-list"),
    path("<str:reservation_id>/confirm/", BookingConfirmView.as_view(), name="booking-confirm"),
    path("<str:reservation_id>/cancel/", BookingCancelView.as_view(), name="booking-cancel"),
]
