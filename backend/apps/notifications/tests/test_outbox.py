"""
Tests for Notification model + notifications.process_outbox relay task (P5-F7, P5-D9).
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.factories import UserFactory
from apps.bookings.factories import RestaurantReservationFactory
from apps.common.models import OutboxEvent
from apps.notifications.factories import NotificationFactory
from apps.notifications.models import Notification
from apps.notifications.tasks import process_outbox

pytestmark = pytest.mark.django_db


def bearer_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return client


class TestNotificationModel:
    def test_factory_creates_notification(self):
        n = NotificationFactory()
        assert n.channel == Notification.CHANNEL_EMAIL
        assert n.read_at is None


class TestProcessOutboxRelay:
    def test_relay_publishes_creates_notification_and_calls_send_mail(self):
        user = UserFactory(email="guest@example.com")
        rr = RestaurantReservationFactory(reservation__user=user)
        event = OutboxEvent.objects.create(
            event_type="reservation.expired",
            aggregate_type="reservation",
            aggregate_id=rr.reservation.pk,
            payload={
                "reservation_id": str(rr.reservation.pk),
                "user_id": str(user.pk),
                "reservation_type": "restaurant",
            },
        )

        with patch("apps.notifications.tasks.send_mail") as mock_send:
            res = process_outbox(now=timezone.now())

        assert res["processed"] == 1
        mock_send.assert_called_once()
        assert mock_send.call_args.kwargs["recipient_list"] == ["guest@example.com"]

        event.refresh_from_db()
        assert event.published is True
        assert event.published_at is not None

        notif = Notification.objects.get(user=user, event_type="reservation.expired")
        assert notif.channel == Notification.CHANNEL_EMAIL

    def test_relay_skips_already_published_rows(self):
        user = UserFactory()
        rr = RestaurantReservationFactory(reservation__user=user)
        OutboxEvent.objects.create(
            event_type="reservation.confirmed",
            aggregate_type="reservation",
            aggregate_id=rr.reservation.pk,
            payload={"reservation_id": str(rr.reservation.pk), "user_id": str(user.pk)},
            published=True,
            published_at=timezone.now(),
        )

        with patch("apps.notifications.tasks.send_mail") as mock_send:
            res = process_outbox()

        assert res["processed"] == 0
        mock_send.assert_not_called()
        assert Notification.objects.count() == 0

    def test_relay_respects_limit(self):
        user = UserFactory()
        for _ in range(3):
            rr = RestaurantReservationFactory(reservation__user=user)
            OutboxEvent.objects.create(
                event_type="reservation.confirmed",
                aggregate_type="reservation",
                aggregate_id=rr.reservation.pk,
                payload={"reservation_id": str(rr.reservation.pk), "user_id": str(user.pk)},
            )

        with patch("apps.notifications.tasks.send_mail"):
            res = process_outbox(limit=2)

        assert res["processed"] == 2
        assert OutboxEvent.objects.filter(published=False).count() == 1

    def test_email_failure_leaves_outbox_unpublished_for_retry(self):
        user = UserFactory()
        rr = RestaurantReservationFactory(reservation__user=user)
        event = OutboxEvent.objects.create(
            event_type="reservation.cancelled",
            aggregate_type="reservation",
            aggregate_id=rr.reservation.pk,
            payload={"reservation_id": str(rr.reservation.pk), "user_id": str(user.pk)},
        )

        with patch("apps.notifications.tasks.send_mail", side_effect=RuntimeError("SMTP down")):
            res = process_outbox()

        assert res["processed"] == 0
        event.refresh_from_db()
        assert event.published is False
        assert event.published_at is None
        assert Notification.objects.count() == 0

    def test_confirm_and_cancel_outbox_relayed_end_to_end(self, user):
        """Outbox events written by F5 confirm/cancel endpoints are relayed end-to-end."""
        future_day = timezone.localdate() + timedelta(days=2)
        rr1 = RestaurantReservationFactory(reservation__user=user, date=future_day)
        rr2 = RestaurantReservationFactory(reservation__user=user, date=future_day)
        client = bearer_client(user)

        assert client.post(f"/api/v1/bookings/{rr1.reservation.pk}/confirm/").status_code == 200
        assert client.post(f"/api/v1/bookings/{rr2.reservation.pk}/cancel/").status_code == 200

        with patch("apps.notifications.tasks.send_mail") as mock_send:
            res = process_outbox()

        assert res["processed"] == 2
        assert mock_send.call_count == 2
        assert set(
            Notification.objects.filter(user=user).values_list("event_type", flat=True)
        ) == {"reservation.confirmed", "reservation.cancelled"}
