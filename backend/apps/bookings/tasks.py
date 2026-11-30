"""
Celery tasks for the bookings domain (P5-F7, decision P5-D10).

One hourly sweep task (``bookings.sweep_reservations``) with three passes:
1. Expire stale PENDING holds (``expires_at <= now``) + ``reservation.expired`` outbox.
2. Mark past CONFIRMED reservations as ``NO_SHOW``.
3. Emit ``reservation.expiring`` outbox once for CONFIRMED reservations starting within 24 h.

All transitions use conditional ``update(status=<expected>)`` so a concurrent
user cancel/confirm vs sweep race resolves deterministically (P5 risk #4).
"""

from datetime import datetime, time, timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.common.models import OutboxEvent

from .models import Reservation


def _reservation_window(reservation: Reservation, ist) -> tuple[datetime, datetime] | None:
    """Return IST-aware ``(start_dt, end_dt)`` for a reservation, or None if incomplete."""
    if reservation.reservation_type == Reservation.TYPE_RESTAURANT:
        rr = getattr(reservation, "restaurant_reservation", None)
        if rr is None:
            return None
        start_dt = timezone.make_aware(datetime.combine(rr.date, rr.time_slot_start), ist)
        end_dt = timezone.make_aware(datetime.combine(rr.date, rr.time_slot_end), ist)
        return start_dt, end_dt

    hr = getattr(reservation, "hotel_reservation", None)
    if hr is None:
        return None
    check_in_time = hr.hotel.check_in_time or time(14, 0)
    start_dt = timezone.make_aware(datetime.combine(hr.check_in_date, check_in_time), ist)
    # Hotel no-show boundary (P5-D10): check_in_date + 1d (00:00 IST).
    end_dt = timezone.make_aware(
        datetime.combine(hr.check_in_date + timedelta(days=1), time(0, 0)), ist
    )
    return start_dt, end_dt


@shared_task(name="bookings.sweep_reservations")
def sweep_reservations(now=None):
    """
    Hourly reservation sweep (P5-D10). Accepts explicit ``now=`` for frozen-time tests.
    """
    now = now or timezone.now()
    ist = timezone.get_current_timezone()

    expired_count = 0
    no_show_count = 0
    reminded_count = 0

    # Pass 1: Expire stale PENDING holds
    stale_pending = list(
        Reservation.objects.filter(
            status=Reservation.STATUS_PENDING,
            expires_at__lte=now,
        ).values_list("id", "user_id", "reservation_type")
    )
    for res_id, user_id, res_type in stale_pending:
        with transaction.atomic():
            updated = Reservation.objects.filter(
                pk=res_id, status=Reservation.STATUS_PENDING
            ).update(
                status=Reservation.STATUS_EXPIRED,
                version=F("version") + 1,
                updated_at=now,
            )
            if updated:
                OutboxEvent.objects.create(
                    event_type="reservation.expired",
                    aggregate_type="reservation",
                    aggregate_id=res_id,
                    payload={
                        "reservation_id": str(res_id),
                        "user_id": str(user_id),
                        "reservation_type": res_type,
                        "expired_at": now.isoformat(),
                    },
                )
                expired_count += 1

    # Pass 2 & 3: CONFIRMED reservations -> no-show or 24h expiring reminder
    confirmed_qs = Reservation.objects.filter(
        status=Reservation.STATUS_CONFIRMED
    ).select_related("restaurant_reservation", "hotel_reservation__hotel")

    reminder_cutoff = now + timedelta(hours=24)
    for res in confirmed_qs:
        window = _reservation_window(res, ist)
        if window is None:
            continue
        start_dt, end_dt = window

        if end_dt <= now:
            with transaction.atomic():
                updated = Reservation.objects.filter(
                    pk=res.pk, status=Reservation.STATUS_CONFIRMED
                ).update(
                    status=Reservation.STATUS_NO_SHOW,
                    version=F("version") + 1,
                    updated_at=now,
                )
                if updated:
                    no_show_count += 1
        elif now < start_dt <= reminder_cutoff:
            already_reminded = OutboxEvent.objects.filter(
                event_type="reservation.expiring",
                aggregate_id=res.pk,
            ).exists()
            if not already_reminded:
                OutboxEvent.objects.create(
                    event_type="reservation.expiring",
                    aggregate_type="reservation",
                    aggregate_id=res.pk,
                    payload={
                        "reservation_id": str(res.pk),
                        "user_id": str(res.user_id),
                        "reservation_type": res.reservation_type,
                        "starts_at": start_dt.isoformat(),
                    },
                )
                reminded_count += 1

    return {
        "expired": expired_count,
        "no_show": no_show_count,
        "expiring_reminded": reminded_count,
    }
