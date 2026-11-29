import time
import uuid
import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.utils import timezone
from django.utils.deprecation import MiddlewareMixin
from rest_framework.renderers import JSONRenderer
from rest_framework_simplejwt.tokens import AccessToken

from apps.bookings.models import IdempotencyKey

logger = logging.getLogger("viaggio.request")


class CorrelationIdMiddleware(MiddlewareMixin):
    """
    Attaches a unique correlation ID to every incoming request and echoes it in
    the response headers (X-Correlation-ID). This enables end-to-end tracing across
    logs, async tasks, and external services.
    """
    HEADER_NAME = "HTTP_X_CORRELATION_ID"
    RESPONSE_HEADER = "X-Correlation-ID"

    def process_request(self, request):
        correlation_id = request.META.get(self.HEADER_NAME)
        if not correlation_id:
            correlation_id = str(uuid.uuid4())
        request.correlation_id = correlation_id

    def process_response(self, request, response):
        correlation_id = getattr(request, "correlation_id", None)
        if correlation_id:
            response[self.RESPONSE_HEADER] = correlation_id
        return response


class RequestLoggingMiddleware(MiddlewareMixin):
    """
    Logs structured metrics for each HTTP request: method, path, status code,
    latency in milliseconds, and the request's correlation ID.
    """
    def process_request(self, request):
        request._start_time = time.monotonic()

    def process_response(self, request, response):
        if hasattr(request, "_start_time"):
            duration_ms = round((time.monotonic() - request._start_time) * 1000, 2)
        else:
            duration_ms = 0.0

        correlation_id = getattr(request, "correlation_id", "-")
        user_id = getattr(getattr(request, "user", None), "id", "anonymous")

        # Skip logging healthcheck requests excessively in debug mode
        if not (request.path.startswith("/api/v1/health") and response.status_code == 200):
            logger.info(
                f"{request.method} {request.path} {response.status_code} "
                f"({duration_ms}ms) user={user_id} correlation_id={correlation_id}"
            )

        return response


class IdempotencyKeyMiddleware:
    """
    Optional idempotency-key replay protection for mutating API calls
    (P5-D6, architecture §6.2).

    Active only for ``POST/PUT/PATCH/DELETE`` under ``/api/v1/`` **and** only
    when the client sends an ``Idempotency-Key`` header — the header is
    optional in v1, and absent means full pass-through (zero added queries,
    P5 risk #3).

    - Key scope is ``(user, key)``: the Django session user when present, else
      the JWT bearer user, else anonymous (``user=None``). User-scoped keys
      prevent cross-user reuse (P5-D6).
    - A non-expired hit on the same user + key + endpoint + method replays the
      stored 2xx body byte-for-byte with ``Idempotency-Replayed: true`` and
      never re-runs the view (the retry-on-network-error contract).
    - A non-expired hit whose endpoint or method differs → 422 (key-collision
      guard); a key over 128 characters → 422 (both via the standard error
      envelope).
    - Only 2xx responses are stored (a failed create must be retryable);
      ``expires_at = now + VIAGGIO_IDEMPOTENCY_TTL_HOURS``.
    """

    HEADER = "Idempotency-Key"
    REPLAYED_HEADER = "Idempotency-Replayed"
    MAX_KEY_LEN = 128
    MUTATING_METHODS = ("POST", "PUT", "PATCH", "DELETE")
    API_PREFIX = "/api/v1/"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method not in self.MUTATING_METHODS:
            return self.get_response(request)
        if not request.path.startswith(self.API_PREFIX):
            return self.get_response(request)
        key = (request.headers.get(self.HEADER) or "").strip()
        if not key:
            return self.get_response(request)
        if len(key) > self.MAX_KEY_LEN:
            return self._error(
                request,
                422,
                "IDEMPOTENCY_KEY_TOO_LONG",
                f"The Idempotency-Key header exceeds {self.MAX_KEY_LEN} characters.",
            )

        user = self._resolve_user(request)
        record = IdempotencyKey.objects.filter(
            user=user, key=key, expires_at__gt=timezone.now()
        ).first()
        if record is not None:
            if (record.endpoint, record.method) != (request.path, request.method):
                return self._error(
                    request,
                    422,
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "The Idempotency-Key was already used for a different endpoint or method.",
                )
            response = self._json_response(record.response_body, record.status_code)
            response[self.REPLAYED_HEADER] = "true"
            return response

        response = self.get_response(request)
        if 200 <= response.status_code < 300:
            self._store(request, user, key, response)
        return response

    @staticmethod
    def _resolve_user(request):
        """
        Session user (Django level) → JWT bearer user → None (anonymous).

        The JWT fallback is what makes user-scoped keys work for the primary
        Bearer auth flow, where Django's ``request.user`` is still anonymous at
        the middleware level (DRF authenticates per view). Any token failure
        degrades to anonymous — the view's own authentication then returns the
        401 and nothing is cached (2xx only).
        """
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            return user
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth_header.startswith("Bearer "):
            return None
        try:
            token = AccessToken(auth_header.split(" ", 1)[1])
            return get_user_model().objects.filter(pk=token["user_id"]).first()
        except Exception:
            return None

    @staticmethod
    def _store(request, user, key, response):
        """
        Cache the 2xx response for replay. Only JSON-safe bodies (dict/list)
        are cacheable; anything else is left uncached. ``update_or_create``
        overwrites a still-present TTL-expired row for the same (user, key) —
        the (user, key) unique constraint forbids a second row.
        """
        data = getattr(response, "data", None)
        if not isinstance(data, (dict, list)):
            return
        now = timezone.now()
        ttl_hours = getattr(settings, "VIAGGIO_IDEMPOTENCY_TTL_HOURS", 24)
        IdempotencyKey.objects.update_or_create(
            user=user,
            key=key,
            defaults={
                "endpoint": request.path,
                "method": request.method,
                "status_code": response.status_code,
                "response_body": data,
                "created_at": now,
                "expires_at": now + timedelta(hours=ttl_hours),
            },
        )

    @staticmethod
    def _error(request, status_code, code, message):
        """
        Standard error envelope (custom_exception_handler shape). Middleware
        short-circuits bypass DRF's exception handler, so it is built here.
        """
        return IdempotencyKeyMiddleware._json_response(
            {
                "error": True,
                "message": message,
                "code": code,
                "details": {},
                "correlation_id": getattr(request, "correlation_id", None),
            },
            status_code,
        )

    @staticmethod
    def _json_response(data, status_code):
        """
        A fully-rendered JSON ``HttpResponse``.

        A raw ``rest_framework.response.Response`` is a ``TemplateResponse``
        that stays unrendered until DRF's own rendering step runs. When the
        middleware short-circuits (replay or 422) it returns *before* that
        step, so a bare ``Response`` would reach ``CommonMiddleware`` still
        unrendered and crash on ``response.content``. Rendering to bytes here
        (via DRF's ``JSONRenderer``) yields a plain ``HttpResponse`` the rest
        of the chain can safely read.
        """
        rendered = JSONRenderer().render(data)
        return HttpResponse(
            rendered, status=status_code, content_type="application/json"
        )
