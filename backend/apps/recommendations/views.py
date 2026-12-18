"""
Recommendations API (P4-F4, P4-D4).

``POST /api/v1/recommendations/?lat=&lng=&radius_m=&top_n=`` — a
user-scoped recommendation run. Jobs with at most ``SYNC_CANDIDATE_THRESHOLD``
candidates execute synchronously (200, ranked items inline); heavier jobs are
handed to the Celery task ``recommendations.run_job`` (202 + ``job_id``).

``GET /api/v1/recommendations/{job_id}/`` — poll a job. Strictly
user-scoped: another user's job, an unknown UUID, and a malformed UUID all
return the standard 404 envelope. ``completed`` jobs return their ranked
items; ``failed`` jobs carry the truncated ``error`` on the job object.
"""

import uuid as uuid_lib

from django.db import transaction
from django.http import Http404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.places.views import (
    DEFAULT_RADIUS_M,
    MAX_RADIUS_M,
    MIN_RADIUS_M,
    _center_from_params,
    _radius_from_params,
)

from .llm.base import get_llm_provider
from .models import Recommendation, RecommendationJob
from .next_stop import STAY_MINUTES, rank_next_stops
from .scoring import _preferences_for, fetch_candidates
from .serializers import (
    NextStopsSerializer,
    RecommendationItemSerializer,
    RecommendationJobSerializer,
    RecommendationResponseSerializer,
)
from .tasks import score_and_persist, run_job

#: P4-D4 sync/async threshold: <= this many candidates the job runs inline.
SYNC_CANDIDATE_THRESHOLD = 150
#: P4-D4 top_n bounds (default 10, clamped 1-25).
DEFAULT_TOP_N = 10
MAX_TOP_N = 25

LAT_PARAM = OpenApiParameter(
    "lat", OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY,
    required=True, description="Anchor latitude (WGS84, -90..90)",
)
LNG_PARAM = OpenApiParameter(
    "lng", OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY,
    required=True, description="Anchor longitude (WGS84, -180..180)",
)
RADIUS_PARAM = OpenApiParameter(
    "radius_m", OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY,
    description=f"Search radius in meters (default {DEFAULT_RADIUS_M}, clamped {MIN_RADIUS_M}-{MAX_RADIUS_M})",
)
TOP_N_PARAM = OpenApiParameter(
    "top_n", OpenApiTypes.INT, location=OpenApiParameter.QUERY,
    description=f"Maximum number of recommendations (default {DEFAULT_TOP_N}, clamped 1-{MAX_TOP_N})",
)
#: next/ is on foot: the radius defaults to the user's max walking distance.
MIN_WALK_RADIUS_M = 100
MAX_WALK_RADIUS_M = 5000

WALK_RADIUS_PARAM = OpenApiParameter(
    "radius_m", OpenApiTypes.FLOAT, location=OpenApiParameter.QUERY,
    description=(
        "Walking radius in meters (default: the user's max walking distance, 2000 for new users; "
        f"clamped {MIN_WALK_RADIUS_M}-{MAX_WALK_RADIUS_M})"
    ),
)
EXCLUDE_PARAM = OpenApiParameter(
    "exclude", OpenApiTypes.UUID, location=OpenApiParameter.QUERY,
    description="A place to leave out, usually the one the user is at",
)

ASYNC_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "job_id": {"type": "string", "format": "uuid", "description": "Poll this job at GET /recommendations/{job_id}/"},
        "status": {"type": "string", "enum": [RecommendationJob.STATUS_PENDING]},
    },
}


def _top_n_from_params(params) -> int:
    """top_n: default 10, clamped 1-25 (P4-D4); malformed values -> 400 envelope."""
    raw = params.get("top_n", "")
    if raw is None or not str(raw).strip():
        return DEFAULT_TOP_N
    try:
        top_n = int(str(raw))
    except (TypeError, ValueError):
        raise ValidationError({"top_n": "A valid integer is required."})
    return max(1, min(MAX_TOP_N, top_n))


def _walk_radius_from_params(params, default: float) -> float:
    raw = params.get("radius_m", "")
    if raw is None or not str(raw).strip():
        value = float(default)
    else:
        try:
            value = float(str(raw))
        except (TypeError, ValueError):
            raise ValidationError({"radius_m": "A valid number is required."})
        if value != value:  # NaN
            raise ValidationError({"radius_m": "A valid number is required."})
    return max(MIN_WALK_RADIUS_M, min(MAX_WALK_RADIUS_M, value))


def _exclude_from_params(params):
    raw = params.get("exclude", "")
    if raw is None or not str(raw).strip():
        return None
    try:
        return uuid_lib.UUID(str(raw))
    except ValueError:
        raise ValidationError({"exclude": "A valid place id (UUID) is required."})


def _job_for_user(request, job_id) -> RecommendationJob:
    """Resolve the request user's job by UUID; 404 envelope otherwise."""
    try:
        pk = uuid_lib.UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        raise Http404
    job = RecommendationJob.objects.filter(pk=pk, user=request.user).first()
    if job is None:
        raise Http404
    return job


def _job_payload(job: RecommendationJob) -> dict:
    """The shared response envelope: job object + ranked items (empty until completed)."""
    items = (
        Recommendation.objects.filter(job=job)
        .select_related("place")
        .prefetch_related("place__tags")
        .order_by("rank")
    )
    return {
        "job": RecommendationJobSerializer(job).data,
        "recommendations": RecommendationItemSerializer(items, many=True).data,
    }


class RecommendationCreateView(APIView):
    """POST /api/v1/recommendations/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,  # query-string only: no request body (P4-F5 schema fix)
        parameters=[LAT_PARAM, LNG_PARAM, RADIUS_PARAM, TOP_N_PARAM],
        responses={200: RecommendationResponseSerializer, 202: ASYNC_RESPONSE_SCHEMA},
        summary="Create a recommendation job",
        description=(
            "Runs the deterministic rule-based scorer (P4-D2) over active places "
            f"within `radius_m` of (lat, lng). With at most {SYNC_CANDIDATE_THRESHOLD} "
            "candidates the job completes synchronously (200, ranked items inline); "
            "heavier jobs return 202 with a `job_id` to poll at "
            "GET /recommendations/{job_id}/."
        ),
    )
    def post(self, request):
        anchor = _center_from_params(request.query_params)
        radius_m = _radius_from_params(request.query_params)
        top_n = _top_n_from_params(request.query_params)

        job = RecommendationJob.objects.create(
            user=request.user,
            lat=anchor.y,
            lng=anchor.x,
            radius_m=radius_m,
            top_n=top_n,
            provider=get_llm_provider().name,
            status=RecommendationJob.STATUS_PENDING,
        )

        if fetch_candidates(anchor, radius_m).count() <= SYNC_CANDIDATE_THRESHOLD:
            now = timezone.now()
            with transaction.atomic():
                RecommendationJob.objects.filter(
                    pk=job.pk, status=RecommendationJob.STATUS_PENDING
                ).update(status=RecommendationJob.STATUS_PROCESSING, started_at=now)
                score_and_persist(job)
            job.refresh_from_db()
            return Response(_job_payload(job), status=status.HTTP_200_OK)

        run_job.delay(str(job.pk))
        return Response(
            {"job_id": str(job.pk), "status": job.status},
            status=status.HTTP_202_ACCEPTED,
        )


class RecommendationJobView(APIView):
    """GET /api/v1/recommendations/{job_id}/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses=RecommendationResponseSerializer,
        summary="Get a recommendation job",
        description=(
            "Polls the request user's recommendation job. Completed jobs include "
            "their ranked items (place card, score, reasons); failed jobs carry "
            "the truncated `error` on the job object. Other users' jobs, unknown "
            "and malformed UUIDs all return the standard 404 envelope."
        ),
    )
    def get(self, request, job_id):
        job = _job_for_user(request, job_id)
        return Response(_job_payload(job))



class NextStopView(APIView):
    """GET /api/v1/recommendations/next/"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[LAT_PARAM, LNG_PARAM, WALK_RADIUS_PARAM, TOP_N_PARAM, EXCLUDE_PARAM],
        responses=NextStopsSerializer,
        summary="Where to go next, near you, right now",
        description=(
            "Places worth visiting within walking distance that will be open when you get there "
            f"and for at least {STAY_MINUTES} minutes after, ranked by distance, listed opening "
            "hours, the current weather and air quality, and your preferences. Synchronous; "
            "nothing is stored. `conditions` is null-filled when no weather or air quality is "
            "stored for the area, and then it does not affect the order."
        ),
    )
    def get(self, request):
        anchor = _center_from_params(request.query_params)
        default_radius = _preferences_for(request.user)["max_walking_distance_m"]
        result = rank_next_stops(
            request.user,
            anchor,
            radius_m=_walk_radius_from_params(request.query_params, default_radius),
            top_n=_top_n_from_params(request.query_params),
            exclude=_exclude_from_params(request.query_params),
        )
        return Response(NextStopsSerializer(result).data)
