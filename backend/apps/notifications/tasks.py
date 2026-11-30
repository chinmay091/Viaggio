"""
Celery outbox relay task for the notifications domain (P5-F7, decision P5-D9).

Reads unpublished ``OutboxEvent`` rows oldest-first, fans out email +
``Notification`` rows, and marks each event published. Email failures log and
leave the row unpublished so the next 10-minute run retries (documented v1
at-least-once behavior).
"""

import logging

from celery import shared_task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.utils import timezone

from apps.common.models import OutboxEvent

from .models import Notification

logger = logging.getLogger("viaggio.notifications")

_EVENT_TEMPLATES = {
    "reservation.confirmed": (
        "Reservation confirmed",
        "Your {reservation_type} reservation ({reservation_id}) has been confirmed.",
    ),
    "reservation.cancelled": (
        "Reservation cancelled",
        "Your {reservation_type} reservation ({reservation_id}) has been cancelled.",
    ),
    "reservation.expired": (
        "Reservation hold expired",
        "Your {reservation_type} reservation hold ({reservation_id}) has expired.",
    ),
    "reservation.expiring": (
        "Upcoming reservation reminder",
        "Reminder: your {reservation_type} reservation ({reservation_id}) is starting within 24 hours.",
    ),
}


@shared_task(name="notifications.process_outbox")
def process_outbox(now=None, limit=200):
    """
    Relay unpublished ``OutboxEvent`` rows to ``Notification`` + email.
    """
    now = now or timezone.now()
    User = get_user_model()
    processed = 0

    events = list(
        OutboxEvent.objects.filter(published=False).order_by("created_at")[:limit]
    )
    for event in events:
        template = _EVENT_TEMPLATES.get(event.event_type)
        if template is None:
            continue

        payload = event.payload or {}
        user_id = payload.get("user_id")
        user = User.objects.filter(pk=user_id).first() if user_id else None
        if user is None:
            logger.warning(
                "OutboxEvent %s (%s) has no valid user_id; skipping.",
                event.pk,
                event.event_type,
            )
            continue

        title, body_tpl = template
        body = body_tpl.format(
            reservation_type=payload.get("reservation_type", "venue"),
            reservation_id=payload.get("reservation_id", str(event.aggregate_id)),
        )

        try:
            send_mail(
                subject=title,
                message=body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=False,
            )
        except Exception as exc:
            logger.exception(
                "Failed to send email for OutboxEvent %s: %s", event.pk, exc
            )
            continue

        Notification.objects.create(
            user=user,
            event_type=event.event_type,
            title=title,
            body=body,
            channel=Notification.CHANNEL_EMAIL,
        )
        event.published = True
        event.published_at = now
        event.save(update_fields=["published", "published_at"])
        processed += 1

    return {"processed": processed}
