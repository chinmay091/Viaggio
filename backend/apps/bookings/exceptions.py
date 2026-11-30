"""
Custom exceptions for the bookings app (Phase 5).

``ReservationStateError`` guards the five-state machine (P5-D1): every
transition method on ``Reservation`` validates the from-status and raises
this if the edge is not legal.
"""


from rest_framework import status
from rest_framework.exceptions import APIException


class ReservationStateError(Exception):
    """Raised when a reservation status transition is not legal (P5-D1)."""

    def __init__(self, reservation_id, from_status, transition):
        self.reservation_id = reservation_id
        self.from_status = from_status
        self.transition = transition
        super().__init__(
            f"Cannot {transition} a reservation in status {from_status!r} "
            f"(id={reservation_id})"
        )


class BookingConflictError(APIException):
    """409 Conflict raised via the standard Viaggio error envelope."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "The requested booking action conflicts with current state."
    default_code = "CONFLICT"

    def __init__(self, detail=None, code=None):
        if code is not None:
            self.default_code = code
        super().__init__(detail=detail, code=code)
