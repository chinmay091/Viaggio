"""
Tests for the bookings.sweep_reservations periodic task (P5-F7, P5-D10).
"""

from datetime import datetime, time, timedelta

import pytest
from django.utils import timezone

from apps.bookings.factories import HotelReservationFactory, RestaurantReservationFactory
from apps.bookings.models import Reservation
from apps.bookings.tasks import sweep_reservations
from apps.common.models import OutboxEvent

pytestmark = pytest.mark.django_db


def ist_dt(y, m, d, hh, mm, ss=0):
    return timezone.make_aware(datetime(y, m, d, hh, mm, ss), timezone.get_current_timezone())


class TestSweepExpiry:
    def test_expiry_boundary_expires_stale_and_keeps_fresh(self):
        """expires_at = now-1s -> EXPIRED + outbox; expires_at = now+1s -> kept PENDING."""
        now = ist_dt(2026, 12, 10, 12, 0, 0)
        stale = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_PENDING,
            reservation__expires_at=now - timedelta(seconds=1),
            date=now.date() + timedelta(days=3),
        ).reservation
        fresh = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_PENDING,
            reservation__expires_at=now + timedelta(seconds=1),
            date=now.date() + timedelta(days=3),
        ).reservation

        result = sweep_reservations(now=now)
        assert result["expired"] == 1

        stale.refresh_from_db()
        fresh.refresh_from_db()
        assert stale.status == Reservation.STATUS_EXPIRED
        assert stale.version == 1
        assert fresh.status == Reservation.STATUS_PENDING
        assert OutboxEvent.objects.filter(
            event_type="reservation.expired", aggregate_id=stale.pk
        ).exists()
        assert not OutboxEvent.objects.filter(
            event_type="reservation.expired", aggregate_id=fresh.pk
        ).exists()


class TestSweepNoShow:
    def test_no_show_restaurant_past_vs_future(self):
        """Yesterday's CONFIRMED restaurant -> NO_SHOW; future CONFIRMED -> untouched."""
        now = ist_dt(2026, 12, 10, 15, 0, 0)
        past = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            date=now.date() - timedelta(days=1),
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        ).reservation
        future = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            date=now.date() + timedelta(days=3),
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        ).reservation

        result = sweep_reservations(now=now)
        assert result["no_show"] == 1

        past.refresh_from_db()
        future.refresh_from_db()
        assert past.status == Reservation.STATUS_NO_SHOW
        assert future.status == Reservation.STATUS_CONFIRMED

    def test_no_show_hotel_yesterday_vs_today(self):
        """Yesterday's CONFIRMED hotel check-in -> NO_SHOW; today's untouched."""
        now = ist_dt(2026, 12, 10, 12, 0, 0)
        yesterday_hr = HotelReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            check_in_date=now.date() - timedelta(days=1),
            check_out_date=now.date() + timedelta(days=1),
        ).reservation
        today_hr = HotelReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            check_in_date=now.date(),
            check_out_date=now.date() + timedelta(days=2),
        ).reservation

        result = sweep_reservations(now=now)
        assert result["no_show"] == 1

        yesterday_hr.refresh_from_db()
        today_hr.refresh_from_db()
        assert yesterday_hr.status == Reservation.STATUS_NO_SHOW
        assert today_hr.status == Reservation.STATUS_CONFIRMED


class TestSweepExpiringReminder:
    def test_expiring_reminder_emitted_once_within_24h(self):
        """CONFIRMED starting within 24h emits reservation.expiring once (deduped)."""
        now = ist_dt(2026, 12, 10, 12, 0, 0)
        within_24h = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            date=now.date(),
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        ).reservation
        far_future = RestaurantReservationFactory(
            reservation__status=Reservation.STATUS_CONFIRMED,
            date=now.date() + timedelta(days=3),
            time_slot_start=time(19, 0),
            time_slot_end=time(20, 30),
        ).reservation

        first = sweep_reservations(now=now)
        assert first["expiring_reminded"] == 1
        assert OutboxEvent.objects.filter(
            event_type="reservation.expiring", aggregate_id=within_24h.pk
        ).count() == 1
        assert not OutboxEvent.objects.filter(
            event_type="reservation.expiring", aggregate_id=far_future.pk
        ).exists()

        # Second sweep -> deduped, 0 new reminders
        second = sweep_reservations(now=now + timedelta(minutes=30))
        assert second["expiring_reminded"] == 0
        assert OutboxEvent.objects.filter(
            event_type="reservation.expiring", aggregate_id=within_24h.pk
        ).count() == 1
