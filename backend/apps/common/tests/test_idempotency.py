"""
Tests for the IdempotencyKeyMiddleware (P5-F4, decision P5-D6).

Authentication uses real SimpleJWT Bearer tokens (not ``force_authenticate``):
forced auth only sets ``request._force_auth_user`` for the DRF layer, so at the
middleware level ``request.user`` would still be anonymous and user-scoped
keys would all collapse to ``user=None``.
"""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.bookings.factories import IdempotencyKeyFactory
from apps.bookings.models import IdempotencyKey
from apps.discovery.models import SavedPlace
from apps.places.factories import PlaceFactory
from apps.recommendations.models import UserInteraction

SAVED_URL = "/api/v1/discovery/saved/"

pytestmark = pytest.mark.django_db


def bearer_client(api_client, user):
    """Fresh DRF client authenticated with a real JWT (middleware-visible)."""
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return api_client


class TestStoreAndReplay:
    def test_first_post_201_stores_key(self, api_client, user):
        """A 2xx mutating POST under /api/v1/ with a key stores the response."""
        place = PlaceFactory()
        response = bearer_client(api_client, user).post(
            SAVED_URL, {"place_id": str(place.pk)}, HTTP_IDEMPOTENCY_KEY="key-a"
        )

        assert response.status_code == 201
        assert "Idempotency-Replayed" not in response
        record = IdempotencyKey.objects.get(user=user, key="key-a")
        assert record.endpoint == SAVED_URL
        assert record.method == "POST"
        assert record.status_code == 201
        assert record.response_body == response.json()
        assert record.expires_at > timezone.now() + timedelta(hours=23)

    def test_replay_identical_body_view_not_rerun(self, api_client, user):
        """Same user + key replays byte-for-byte and never re-runs the view."""
        place_1 = PlaceFactory()
        place_2 = PlaceFactory()
        client = bearer_client(api_client, user)

        first = client.post(SAVED_URL, {"place_id": str(place_1.pk)}, HTTP_IDEMPOTENCY_KEY="key-b")
        assert first.status_code == 201

        # Retry with a *different* place: if the view ran, place_2 would be saved.
        replayed = client.post(SAVED_URL, {"place_id": str(place_2.pk)}, HTTP_IDEMPOTENCY_KEY="key-b")

        assert replayed.status_code == 201
        assert replayed.json() == first.json()  # byte-for-byte body
        assert replayed["Idempotency-Replayed"] == "true"
        assert SavedPlace.objects.count() == 1
        assert UserInteraction.objects.filter(interaction_type="save").count() == 1
        assert IdempotencyKey.objects.filter(user=user, key="key-b").count() == 1

    def test_byte_identical_with_and_without_header(self, api_client, user, db):
        """The header is optional: the same request behaves identically without it."""
        place_a = PlaceFactory()
        place_b = PlaceFactory()
        client = bearer_client(api_client, user)

        no_key = client.post(SAVED_URL, {"place_id": str(place_a.pk)})
        with_key = client.post(SAVED_URL, {"place_id": str(place_b.pk)}, HTTP_IDEMPOTENCY_KEY="key-c")

        assert no_key.status_code == 201
        assert with_key.status_code == 201
        assert set(no_key.json()) == set(with_key.json())
        assert IdempotencyKey.objects.filter(user=user).count() == 1  # only the keyed one


class TestKeyScope:
    def test_different_users_same_key_independent(self, api_client, user, db):
        """Key scope is (user, key): two users with the same key both execute."""
        from rest_framework.test import APIClient

        from apps.accounts.factories import UserFactory

        other = UserFactory()
        place_a = PlaceFactory()
        place_b = PlaceFactory()

        resp_a = bearer_client(api_client, user).post(
            SAVED_URL, {"place_id": str(place_a.pk)}, HTTP_IDEMPOTENCY_KEY="shared-key"
        )
        assert resp_a.status_code == 201

        # A *new* client for the second user (fresh credentials).
        client_b = bearer_client(APIClient(), other)
        resp_b = client_b.post(
            SAVED_URL, {"place_id": str(place_b.pk)}, HTTP_IDEMPOTENCY_KEY="shared-key"
        )

        assert resp_b.status_code == 201
        assert "Idempotency-Replayed" not in resp_b
        assert SavedPlace.objects.count() == 2
        assert IdempotencyKey.objects.filter(key="shared-key").count() == 2

    def test_key_reused_for_different_endpoint_422(self, api_client, user, db):
        """Same (user, key) on another endpoint/method → 422 collision guard."""
        place = PlaceFactory()
        client = bearer_client(api_client, user)

        created = client.post(SAVED_URL, {"place_id": str(place.pk)}, HTTP_IDEMPOTENCY_KEY="key-d")
        assert created.status_code == 201

        conflict = client.delete(f"{SAVED_URL}{place.pk}/", HTTP_IDEMPOTENCY_KEY="key-d")

        assert conflict.status_code == 422
        assert conflict.json()["code"] == "IDEMPOTENCY_KEY_CONFLICT"
        assert SavedPlace.objects.count() == 1  # view never ran
        assert IdempotencyKey.objects.filter(user=user, key="key-d").count() == 1

    def test_key_over_128_chars_422(self, api_client, user, db):
        """A key over 128 characters is rejected before any lookup."""
        place = PlaceFactory()
        response = bearer_client(api_client, user).post(
            SAVED_URL, {"place_id": str(place.pk)}, HTTP_IDEMPOTENCY_KEY="x" * 129
        )

        assert response.status_code == 422
        assert response.json()["code"] == "IDEMPOTENCY_KEY_TOO_LONG"
        assert IdempotencyKey.objects.count() == 0


class TestNonCaching:
    def test_failed_response_not_cached(self, api_client, user, db):
        """4xx responses are not stored — a retry re-runs the view."""
        place = PlaceFactory()
        client = bearer_client(api_client, user)

        bad = client.post(SAVED_URL, {}, HTTP_IDEMPOTENCY_KEY="key-e")
        assert bad.status_code == 400
        assert IdempotencyKey.objects.count() == 0

        good = client.post(SAVED_URL, {"place_id": str(place.pk)}, HTTP_IDEMPOTENCY_KEY="key-e")
        assert good.status_code == 201
        assert IdempotencyKey.objects.filter(user=user, key="key-e").count() == 1

    def test_expired_key_reexecutes_and_overwrites(self, api_client, user, db):
        """A TTL-expired row is ignored; the new 2xx overwrites it (one row)."""
        place = PlaceFactory()
        stale = IdempotencyKeyFactory(
            user=user,
            key="key-f",
            endpoint=SAVED_URL,
            method="POST",
            status_code=201,
            response_body={"stale": True},
            expires_at=timezone.now() - timedelta(hours=1),
        )

        response = bearer_client(api_client, user).post(
            SAVED_URL, {"place_id": str(place.pk)}, HTTP_IDEMPOTENCY_KEY="key-f"
        )

        assert response.status_code == 201
        assert response.json() != {"stale": True}
        assert "Idempotency-Replayed" not in response
        assert IdempotencyKey.objects.filter(user=user, key="key-f").count() == 1
        fresh = IdempotencyKey.objects.get(user=user, key="key-f")
        assert fresh.id == stale.id  # overwritten in place
        assert fresh.expires_at > timezone.now()


class TestPassThrough:
    def test_get_with_key_passes_through(self, api_client, user, db):
        """GET is never intercepted, even with the header present."""
        response = bearer_client(api_client, user).get(SAVED_URL, HTTP_IDEMPOTENCY_KEY="key-g")

        assert response.status_code == 200
        assert "Idempotency-Replayed" not in response
        assert IdempotencyKey.objects.count() == 0

    def test_non_api_v1_path_passes_through(self, api_client, db):
        """Keys outside /api/v1/ are ignored (no store, no replay)."""
        from django.contrib.auth import get_user_model

        # A real staff user so the admin login succeeds (302) — the point is
        # that the middleware must not intercept the non-/api/v1/ path.
        # Note: the custom User model authenticates by email (USERNAME_FIELD),
        # so the admin login form takes the email in its "username" field.
        get_user_model().objects.create_superuser(
            username="idem-admin",
            email="idem-admin@example.com",
            password="P5-Admin-Passw0rd!",
        )
        response = api_client.post(
            "/admin/login/",
            {
                "username": "idem-admin@example.com",
                "password": "P5-Admin-Passw0rd!",
                "next": "/admin/",
            },
            HTTP_IDEMPOTENCY_KEY="key-h",
        )

        assert response.status_code == 302
        assert IdempotencyKey.objects.count() == 0

    def test_no_header_no_row_stored(self, api_client, user, db):
        """Absent header → full pass-through, zero writes (P5 risk #3)."""
        place = PlaceFactory()
        response = bearer_client(api_client, user).post(SAVED_URL, {"place_id": str(place.pk)})

        assert response.status_code == 201
        assert IdempotencyKey.objects.count() == 0


class TestAnonymous:
    def test_anonymous_key_allowed(self, api_client, db, settings):
        """Unauthenticated requests may use keys too (user=None scope)."""
        # register/ is throttled (3/min per IP, Redis-backed in dev settings);
        # throttling is out of scope here, so lift the rate to keep the test
        # hermetic when suites run back-to-back.
        settings.REST_FRAMEWORK = {
            **settings.REST_FRAMEWORK,
            "DEFAULT_THROTTLE_RATES": {
                **settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
                "register": "1000/min",
            },
        }
        body = {
            "email": "anon-idem@example.com",
            "username": "anonidem",
            "password": "P5-Idem-Passw0rd!",
            "password_confirm": "P5-Idem-Passw0rd!",
            "location_sharing_consent": True,
        }

        first = api_client.post(
            "/api/v1/auth/register/", body, HTTP_IDEMPOTENCY_KEY="anon-key"
        )
        assert first.status_code == 201

        replayed = api_client.post(
            "/api/v1/auth/register/", body, HTTP_IDEMPOTENCY_KEY="anon-key"
        )
        assert replayed.status_code == 201
        assert replayed.json() == first.json()
        assert replayed["Idempotency-Replayed"] == "true"

        record = IdempotencyKey.objects.get(key="anon-key")
        assert record.user is None
        assert record.endpoint == "/api/v1/auth/register/"
        # The view ran exactly once: one user exists.
        from django.contrib.auth import get_user_model

        assert get_user_model().objects.filter(username="anonidem").count() == 1