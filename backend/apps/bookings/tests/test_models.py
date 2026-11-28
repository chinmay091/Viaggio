"""
Tests for bookings models + state machine (P5-F1).

Covers Reservation (UUID, five-state machine per P5-D1, conditional
idempotency-key unique, cascades), Payment (simulated stub, P5-D7), and
IdempotencyKey (BigAutoField, (user, key) unique with NULL-user repeat).
"""

import uuid
from decimal import Decimal

import pytest
from django.contrib.admin import site
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.bookings.admin import IdempotencyKeyAdmin, PaymentAdmin, ReservationAdmin
from apps.bookings.exceptions import ReservationStateError
from apps.bookings.factories import IdempotencyKeyFactory, PaymentFactory, ReservationFactory
from apps.bookings.models import IdempotencyKey, Payment, Reservation

pytestmark = pytest.mark.django_db


class TestReservationModel:
    def test_creation_and_defaults(self):
        """UUID PK, audit stamps, PENDING default, version 0, 15-min hold."""
        res = ReservationFactory()

        assert isinstance(res.id, uuid.UUID)
        assert res.reservation_type == Reservation.TYPE_RESTAURANT
        assert res.status == Reservation.STATUS_PENDING
        assert res.version == 0
        assert res.total_amount == 0
        assert res.currency == "INR"
        assert res.held_at is not None
        assert res.expires_at is not None
        assert res.confirmed_at is None
        assert res.cancelled_at is None
        assert res.cancellation_reason is None
        delta = (res.expires_at - res.held_at).total_seconds()
        assert 14 * 60 < delta <= 15 * 60 + 5  # VIAGGIO_HOLD_MINUTES

    def test_status_choices_locked_to_five(self):
        """Exactly the five P5-D1 statuses; an invalid one fails full_clean."""
        statuses = {value for value, _ in Reservation.STATUS_CHOICES}
        assert statuses == {"PENDING", "CONFIRMED", "EXPIRED", "CANCELLED", "NO_SHOW"}

        bad = Reservation(
            user=UserFactory(), reservation_type="restaurant", status="bogus",
            expires_at=timezone.now(),
        )
        with pytest.raises(ValidationError):
            bad.full_clean()

    def test_reservation_type_choices(self):
        """restaurant/hotel are valid; anything else fails full_clean."""
        assert {value for value, _ in Reservation.TYPE_CHOICES} == {"restaurant", "hotel"}

        bad = Reservation(
            user=UserFactory(), reservation_type="spa",
            expires_at=timezone.now(),
        )
        with pytest.raises(ValidationError):
            bad.full_clean()

    def test_idempotency_key_unique_where_not_null(self):
        """A non-null idempotency_key is unique; NULL keys may repeat."""
        ReservationFactory(idempotency_key="key-123")
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                ReservationFactory(idempotency_key="key-123")

        ReservationFactory(idempotency_key=None)
        ReservationFactory(idempotency_key=None)

    def test_cascade_delete_user(self):
        """Deleting the user removes their reservations."""
        res = ReservationFactory()
        User.objects.get(pk=res.user_id).delete()
        assert not Reservation.objects.filter(pk=res.pk).exists()


class TestReservationStateMachine:
    def test_confirm_from_pending(self):
        """PENDING -> CONFIRMED sets confirmed_at and bumps version; persists."""
        now = timezone.now()
        res = ReservationFactory()
        assert res.status == Reservation.STATUS_PENDING

        res.confirm(now=now)

        assert res.status == Reservation.STATUS_CONFIRMED
        assert res.confirmed_at == now
        assert res.version == 1
        assert Reservation.objects.get(pk=res.pk).status == Reservation.STATUS_CONFIRMED

    def test_cancel_from_pending_and_confirmed(self):
        """cancel is legal from both PENDING and CONFIRMED; stores reason."""
        now = timezone.now()
        res = ReservationFactory()
        res.cancel(reason="plans changed", now=now)
        assert res.status == Reservation.STATUS_CANCELLED
        assert res.cancelled_at == now
        assert res.cancellation_reason == "plans changed"

        res2 = ReservationFactory()
        res2.confirm()
        res2.cancel(reason="x", now=now)
        assert res2.status == Reservation.STATUS_CANCELLED
        assert res2.cancellation_reason == "x"

    def test_expire_from_pending(self):
        """PENDING -> EXPIRED (lapsed hold)."""
        res = ReservationFactory()
        res.expire()
        assert res.status == Reservation.STATUS_EXPIRED
        assert res.version == 1

    def test_mark_no_show_from_confirmed(self):
        """CONFIRMED -> NO_SHOW; version reflects two transitions."""
        res = ReservationFactory()
        res.confirm()
        res.mark_no_show()
        assert res.status == Reservation.STATUS_NO_SHOW
        assert res.version == 2

    def test_illegal_transitions_raise(self):
        """Every edge outside the P5-D1 machine raises ReservationStateError."""
        illegal = {
            Reservation.STATUS_PENDING: ["mark_no_show"],
            Reservation.STATUS_CONFIRMED: ["confirm", "expire"],
            Reservation.STATUS_EXPIRED: ["confirm", "cancel", "expire", "mark_no_show"],
            Reservation.STATUS_CANCELLED: ["confirm", "cancel", "expire", "mark_no_show"],
            Reservation.STATUS_NO_SHOW: ["confirm", "cancel", "expire", "mark_no_show"],
        }
        for status, names in illegal.items():
            for name in names:
                res = ReservationFactory(status=status)
                with pytest.raises(ReservationStateError):
                    getattr(res, name)()

    def test_version_bumps_on_each_transition(self):
        """Each legal transition increments the optimistic-concurrency counter."""
        res = ReservationFactory()
        assert res.version == 0
        res.confirm()
        assert res.version == 1
        res.cancel()
        assert res.version == 2


class TestPaymentModel:
    def test_creation_and_defaults(self):
        """Simulated SUCCESS stub with a synthetic provider id (P5-D7)."""
        payment = PaymentFactory()

        assert isinstance(payment.id, uuid.UUID)
        assert payment.reservation is not None
        assert payment.payment_method == Payment.METHOD_SIMULATED
        assert payment.status == Payment.STATUS_SUCCESS
        assert payment.currency == "INR"
        assert payment.amount == Decimal("0.00")
        assert payment.metadata == {}
        assert payment.provider_transaction_id.startswith("sim-")
        assert payment.completed_at is not None
        assert payment.failure_reason is None


class TestIdempotencyKeyModel:
    def test_creation_and_defaults(self):
        """BigAutoField PK; stores endpoint/method/status/body; 24h TTL."""
        ik = IdempotencyKeyFactory()

        assert isinstance(ik.id, int)
        assert ik.key
        assert ik.user is not None
        assert ik.endpoint
        assert ik.method == "POST"
        assert ik.status_code == 201
        assert isinstance(ik.response_body, dict)
        assert ik.expires_at > ik.created_at

    def test_same_user_same_key_conflicts(self):
        """(user, key) is unique for a given (non-null) user."""
        user = UserFactory()
        IdempotencyKeyFactory(user=user, key="dup-key")
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                IdempotencyKeyFactory(user=user, key="dup-key")

    def test_null_user_can_repeat_key(self):
        """NULL user rows are distinct in the unique constraint (documented v1 edge)."""
        IdempotencyKeyFactory(user=None, key="anon-key")
        IdempotencyKeyFactory(user=None, key="anon-key")
        assert IdempotencyKey.objects.filter(user__isnull=True, key="anon-key").count() == 2


class TestAdminRegistration:
    def test_all_models_registered(self):
        """All three models are registered on the admin site (P5-F1 smoke)."""
        assert isinstance(site._registry[Reservation], ReservationAdmin)
        assert isinstance(site._registry[Payment], PaymentAdmin)
        assert isinstance(site._registry[IdempotencyKey], IdempotencyKeyAdmin)
