"""
Tests for the bookings availability services (P5-F3).

Covers the half-open interval matrix, slot-end arithmetic (incl. the
cross-midnight ValueError), the table "free" predicate (blocking statuses,
capacity, is_active, slot overlap) and the hotel range-overlap predicate
(incl. the 30-night cap).
"""

import datetime
import pytest

from apps.bookings.models import Reservation
from apps.bookings.services import (
    available_rooms,
    available_tables,
    overlaps,
    slot_end,
)
from apps.bookings.factories import HotelReservationFactory, RestaurantReservationFactory
from apps.hotels.factories import HotelFactory, RoomFactory, RoomTypeFactory
from apps.restaurants.factories import RestaurantFactory, TableFactory

pytestmark = pytest.mark.django_db

DATE = datetime.date(2026, 12, 1)
PENDING = Reservation.STATUS_PENDING
CONFIRMED = Reservation.STATUS_CONFIRMED
CANCELLED = Reservation.STATUS_CANCELLED
EXPIRED = Reservation.STATUS_EXPIRED
NO_SHOW = Reservation.STATUS_NO_SHOW


def book_table(table, start, end, status=PENDING, day=DATE):
    """PENDING/… reservation occupying ``table`` for ``[start, end)`` on ``day``."""
    rr = RestaurantReservationFactory(
        reservation__reservation_type=Reservation.TYPE_RESTAURANT,
        reservation__status=status,
        restaurant=table.restaurant,
        tables=[table],
        date=day,
        time_slot_start=start,
        time_slot_end=end,
    )
    return rr


def book_room(room, check_in, check_out, status=PENDING):
    hr = HotelReservationFactory(
        reservation__reservation_type=Reservation.TYPE_HOTEL,
        reservation__status=status,
        hotel=room.room_type.hotel,
        room_type=room.room_type,
        room=room,
        check_in_date=check_in,
        check_out_date=check_out,
        guests=1,
    )
    return hr


class TestOverlapsPredicate:
    def test_touching_endpoints_do_not_overlap(self):
        a = (datetime.time(12, 0), datetime.time(13, 30))
        b = (datetime.time(13, 30), datetime.time(15, 0))
        assert not overlaps(*a, *b)
        assert not overlaps(*b, *a)

    def test_contained_and_identical_intervals_overlap(self):
        assert overlaps(
            datetime.time(12, 0), datetime.time(15, 0),
            datetime.time(13, 0), datetime.time(14, 0),
        )
        assert overlaps(
            datetime.time(13, 0), datetime.time(15, 0),
            datetime.time(13, 0), datetime.time(15, 0),
        )

    def test_straddling_intervals_overlap(self):
        assert overlaps(
            datetime.time(11, 0), datetime.time(12, 30),
            datetime.time(12, 0), datetime.time(15, 0),
        )
        assert overlaps(
            datetime.time(13, 0), datetime.time(16, 0),
            datetime.time(12, 0), datetime.time(13, 30),
        )

    def test_disjoint_intervals_do_not_overlap(self):
        assert not overlaps(
            datetime.time(12, 0), datetime.time(13, 0),
            datetime.time(14, 0), datetime.time(15, 0),
        )


class TestSlotEndArithmetic:
    def test_slot_end_same_day(self):
        assert slot_end(datetime.time(19, 30), 90) == datetime.time(21, 0)
        assert slot_end(datetime.time(12, 0), 90) == datetime.time(13, 30)
        assert slot_end(datetime.time(23, 0), 59) == datetime.time(23, 59)

    def test_cross_midnight_raises(self):
        with pytest.raises(ValueError):
            slot_end(datetime.time(23, 0), 90)
        with pytest.raises(ValueError):
            slot_end(datetime.time(23, 59), 30)


class TestAvailableTables:
    def test_all_day_excludes_tables_with_any_blocking_reservation(self):
        restaurant = RestaurantFactory()
        free = TableFactory(restaurant=restaurant, capacity=4)
        pending = TableFactory(restaurant=restaurant, capacity=4)
        confirmed = TableFactory(restaurant=restaurant, capacity=4)
        book_table(pending, datetime.time(12, 0), datetime.time(13, 30), status=PENDING)
        book_table(confirmed, datetime.time(19, 0), datetime.time(20, 30), status=CONFIRMED)

        assert available_tables(restaurant, DATE, 4) == [free]

    def test_terminal_statuses_do_not_block(self):
        restaurant = RestaurantFactory()
        table = TableFactory(restaurant=restaurant, capacity=4)
        for status in (CANCELLED, EXPIRED, NO_SHOW):
            book_table(table, datetime.time(12, 0), datetime.time(13, 30), status=status)

        assert available_tables(restaurant, DATE, 4) == [table]
        assert available_tables(restaurant, DATE, 4, slot_start=datetime.time(12, 0)) == [table]

    def test_capacity_filter(self):
        restaurant = RestaurantFactory()
        small = TableFactory(restaurant=restaurant, capacity=2)
        big = TableFactory(restaurant=restaurant, capacity=6)

        assert available_tables(restaurant, DATE, 5) == [big]
        assert available_tables(restaurant, DATE, 2) == [small, big]

    def test_inactive_tables_excluded(self):
        restaurant = RestaurantFactory()
        inactive = TableFactory(restaurant=restaurant, capacity=4, is_active=False)
        active = TableFactory(restaurant=restaurant, capacity=4)

        assert available_tables(restaurant, DATE, 4) == [active]

    def test_slot_start_uses_overlap_predicate(self):
        """90-min meal: 12:00 and 13:00 collide with [12:00, 13:30); 13:30 doesn't."""
        restaurant = RestaurantFactory(average_meal_duration_min=90)
        table = TableFactory(restaurant=restaurant, capacity=4)
        book_table(table, datetime.time(12, 0), datetime.time(13, 30))

        assert available_tables(restaurant, DATE, 4, slot_start=datetime.time(12, 0)) == []
        assert available_tables(restaurant, DATE, 4, slot_start=datetime.time(13, 0)) == []
        assert available_tables(restaurant, DATE, 4, slot_start=datetime.time(13, 30)) == [table]


class TestAvailableRooms:
    @pytest.fixture
    def hotel(self):
        return HotelFactory()

    @pytest.fixture
    def room(self, hotel):
        return RoomFactory(room_type=RoomTypeFactory(hotel=hotel, capacity=2))

    def test_range_overlap_matrix(self, hotel, room):
        """Booked [12-10, 12-12): adjacent stays OK, any overlap excluded."""
        book_room(room, datetime.date(2026, 12, 10), datetime.date(2026, 12, 12))

        # checkout == other's check-in → OK (half-open)
        assert available_rooms(hotel, datetime.date(2026, 12, 12), datetime.date(2026, 12, 13), 1) == [room]
        # before, touching
        assert available_rooms(hotel, datetime.date(2026, 12, 8), datetime.date(2026, 12, 10), 1) == [room]
        # straddling / contained / partial
        assert available_rooms(hotel, datetime.date(2026, 12, 9), datetime.date(2026, 12, 11), 1) == []
        assert available_rooms(hotel, datetime.date(2026, 12, 10), datetime.date(2026, 12, 11), 1) == []
        assert available_rooms(hotel, datetime.date(2026, 12, 11), datetime.date(2026, 12, 15), 1) == []

    def test_only_pending_and_confirmed_block(self, hotel, room):
        free = RoomFactory(room_type=RoomTypeFactory(hotel=hotel, capacity=2))
        book_room(room, datetime.date(2026, 12, 10), datetime.date(2026, 12, 12), status=CONFIRMED)
        book_room(free, datetime.date(2026, 12, 10), datetime.date(2026, 12, 12), status=CANCELLED)

        assert available_rooms(hotel, datetime.date(2026, 12, 10), datetime.date(2026, 12, 11), 1) == [free]

    def test_capacity_and_active_filters(self, hotel, room):
        big_type = RoomTypeFactory(hotel=hotel, capacity=4)
        big = RoomFactory(room_type=big_type)
        inactive = RoomFactory(room_type=RoomTypeFactory(hotel=hotel, capacity=4), is_active=False)

        assert set(available_rooms(hotel, datetime.date(2026, 12, 10), datetime.date(2026, 12, 11), 3)) == {big}
        assert set(available_rooms(hotel, datetime.date(2026, 12, 10), datetime.date(2026, 12, 11), 2)) == {room, big}

    def test_invalid_ranges_raise(self, hotel, room):
        """check_out <= check_in and > 30 nights → ValueError (F5 maps to 400)."""
        with pytest.raises(ValueError):
            available_rooms(hotel, datetime.date(2026, 12, 10), datetime.date(2026, 12, 10), 1)
        with pytest.raises(ValueError):
            available_rooms(hotel, datetime.date(2026, 12, 12), datetime.date(2026, 12, 10), 1)
        with pytest.raises(ValueError):
            available_rooms(hotel, datetime.date(2026, 12, 10), datetime.date(2027, 1, 10), 1)

        # exactly the 30-night cap is allowed
        assert available_rooms(hotel, datetime.date(2026, 12, 10), datetime.date(2027, 1, 9), 1) == [room]
