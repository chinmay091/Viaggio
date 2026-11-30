"""
Factory-boy factories for the notifications app (P5-F7).
"""

import factory

from apps.accounts.factories import UserFactory

from .models import Notification


class NotificationFactory(factory.django.DjangoModelFactory):
    """A persisted email notification."""

    class Meta:
        model = Notification

    user = factory.SubFactory(UserFactory)
    event_type = "reservation.confirmed"
    title = "Reservation confirmed"
    body = "Your reservation has been confirmed."
    channel = Notification.CHANNEL_EMAIL
    read_at = None
