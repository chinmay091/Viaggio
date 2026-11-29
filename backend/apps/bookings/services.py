"""
Booking availability services (P5-F3).

Pure query/predicate functions shared by:

- the F5 write API, which re-runs the overlap check under a
  ``select_for_update`` row lock inside one transaction (P5-D4);
- the F6 read API.

Every function accepts an explicit ``now=`` where time is relevant (the
P2/P3 frozen-time pattern) and never touches the clock itself. The
"free" predicate lives in exactly one place per venue so the writer and
the reader cannot drift.
"""

from datetime import date, datetime, time, timedelta

from apps.hotels.models import Room
from apps.restaurants.models import Table

from .models import BLOCKING_STATUSES, MAX_STAY_NIGHTS, HotelReservation, RestaurantReservation


def overlaps(start, end, other_start, other_end):
    """
    Half-open interval predicate: does ``[start, end)`` overlap
    ``[other_start, other_end)``?

    Touching endpoints are NOT an overlap: ``[12:00, 13:30)`` vs
    ``[13:30, 15:00)`` → False. Works for any ordered instants
    (``datetime.time`` for slots, ``datetime.date`` for stays).
    """
    return start < other_end and other_start < end


def slot_end(slot_start: time, meal_duration_min: int) -> time:
    """
    Slot end = ``slot_start + meal_duration_min`` (P5-D3).

    Raises ``ValueError`` when the interval would cross midnight —
    cross-midnight slots are unsupported in v1 (documented limitation).
    """
    base = datetime.combine(date(2000, 1, 1), slot_start)
    end = base + timedelta(minutes=meal_duration_min)
    if end.date() != base.date():
        raise ValueError(
            "slot crosses midnight; cross-midnight slots are not supported in v1"
        )
    return end.time()


def available_tables(restaurant, day, party_size, slot_start=None, now=None):
    """
    Active ``Table`` rows of ``restaurant`` that seat ``party_size`` and have
    no PENDING/CONFIRMED ``RestaurantReservation`` (P5-D3).

    - ``slot_start=None`` → free **all day** (no blocking reservation on ``day``);
    - ``slot_start`` given → additionally requires no overlap with the
      candidate slot ``[slot_start, slot_start + average_meal_duration_min)``.

    The F5 writer re-runs this check under the table row lock (P5-D4); this
    function is the single definition of "free" for restaurants.
    """
    # UUID PK: order by the display identifier (unique per restaurant).
    tables = Table.objects.filter(
        restaurant=restaurant, is_active=True, capacity__gte=party_size
    ).order_by("table_number")

    if slot_start is None:
        blocking_table_ids = RestaurantReservation.objects.filter(
            restaurant=restaurant,
            date=day,
            reservation__status__in=BLOCKING_STATUSES,
        ).values_list("tables", flat=True)
    else:
        end = slot_end(slot_start, restaurant.average_meal_duration_min)
        blocking_table_ids = RestaurantReservation.objects.filter(
            restaurant=restaurant,
            date=day,
            reservation__status__in=BLOCKING_STATUSES,
            time_slot_start__lt=end,
            time_slot_end__gt=slot_start,
        ).values_list("tables", flat=True)

    return list(tables.exclude(pk__in=blocking_table_ids))


def available_rooms(hotel, check_in_date, check_out_date, guests, now=None):
    """
    Active ``Room`` rows of ``hotel`` with ``room_type.capacity >= guests``
    and no PENDING/CONFIRMED stay overlapping ``[check_in_date, check_out_date)``
    (P5-D5 range overlap: ``check_in < other.check_out AND other.check_in <
    check_out``).

    Validates the stay range itself (``check_out > check_in`` and the
    ``MAX_STAY_NIGHTS`` cap), raising ``ValueError`` on violation — the F5
    view maps that to a 400 envelope.
    """
    if check_out_date <= check_in_date:
        raise ValueError("check_out_date must be after check_in_date")
    if (check_out_date - check_in_date).days > MAX_STAY_NIGHTS:
        raise ValueError(
            f"stays longer than {MAX_STAY_NIGHTS} nights are not supported"
        )

    # UUID PK: order by room_number, tie-breaking on room_type (stable per row).
    rooms = Room.objects.filter(
        room_type__hotel=hotel,
        is_active=True,
        room_type__capacity__gte=guests,
    ).order_by("room_number", "room_type_id")

    blocking_room_ids = HotelReservation.objects.filter(
        hotel=hotel,
        check_in_date__lt=check_out_date,
        check_out_date__gt=check_in_date,
        reservation__status__in=BLOCKING_STATUSES,
    ).values_list("room", flat=True)

    return list(rooms.exclude(pk__in=blocking_room_ids))
