"""
Notification models (P5-F7, data-model §2.11).
"""

from django.conf import settings
from django.db import models

from apps.common.models import AuditModel


class Notification(AuditModel):
    """
    User-facing notification record created by the outbox relay (P5-D9).
    """

    CHANNEL_EMAIL = "email"
    CHANNEL_CHOICES = ((CHANNEL_EMAIL, "Email"),)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        help_text="Recipient user",
    )
    event_type = models.CharField(
        max_length=50,
        help_text="Domain event type, e.g. reservation.confirmed",
    )
    title = models.CharField(max_length=200)
    body = models.TextField()
    channel = models.CharField(
        max_length=20,
        choices=CHANNEL_CHOICES,
        default=CHANNEL_EMAIL,
    )
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "notifications_notification"
        indexes = [
            models.Index(fields=["user", "read_at"], name="idx_notif_user_read"),
        ]

    def __str__(self):
        return f"Notification({self.event_type}, user={self.user_id})"
