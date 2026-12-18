"""
Deterministic rule-based recommendation scorer (Phase 4, P4-D2).

Pure scoring — no DB writes in this module; persistence is F4's job.

Score (0-100), one factor per term:

- ``category``    0/20 — ``place.category`` in ``preferred_categories``
- ``cuisine``     0/15 — ``preferred_cuisines`` intersect (tags + subcategory)
- ``price``       max(0, 15 - 5*|price_level - price_preference|); unknown price = 0
- ``dietary``     0/5  — ``dietary_restrictions`` intersect tags (advisory)
- ``proximity``   20 within ``max_walking_distance_m``, linear 20 -> 0 up to 2x that
- ``pulse``       10 if the place's res8 cell is NOT ``unusually_busy`` in the
                  current 5-min bucket, else 0. The reason "less busy than usual"
                  is given only when the cell's baseline for this slot shows it
                  below its usual level now; with no baseline the points stay
                  (the ranking is unchanged) but nothing is claimed
- ``quality``     rating/5 * 15 (null rating = 0)

Places have no cuisine/dietary columns, so tags + subcategory are the only
signal (documented limitation, P4-D2). New users (no ``UserPreference`` row)
score with the account defaults — the same values the preference model
defaults to, no special path.
"""

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Optional, Set

import h3

from django.contrib.gis.db.models.functions import Distance
from django.db.models import QuerySet
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone as django_timezone

from apps.activity.models import ActivityAggregate, HistoricalBaseline
from apps.activity.services import _get_ist_timezone
from apps.places.models import Place

# --- P4-D2 weights (total = 100) -------------------------------------------
CATEGORY_WEIGHT = Decimal("20")
CUISINE_WEIGHT = Decimal("15")
PRICE_WEIGHT = 15
PRICE_STEP = 5
DIETARY_WEIGHT = Decimal("5")
PROXIMITY_WEIGHT = 20.0
PULSE_WEIGHT = Decimal("10")
QUALITY_WEIGHT = Decimal("15")

# Risk #2: fetch_candidates is always bounded (the async threshold is measured
# after the limit).
DEFAULT_CANDIDATE_LIMIT = 300
MAX_REASONS = 5

# Account defaults — identical to the UserPreference field defaults (P4-D2:
# new users score with account defaults, no special path).
DEFAULT_PRICE_PREFERENCE = 2
DEFAULT_MAX_WALKING_DISTANCE_M = 2000


def _norm(value: Any) -> str:
    """Case/separator-insensitive comparison key (``North Indian`` == ``north_indian``)."""
    return re.sub(r"[\s_]+", " ", str(value).lower()).strip()


def _distance_meters(value: Any) -> float:
    """Meters from a ``Distance`` geography annotation (measure object: ``.m``)."""
    meters = getattr(value, "m", None)
    if meters is not None:
        return float(meters)
    return float(value)


@dataclass
class ScoredPlace:
    """A candidate with its deterministic score and human reasons."""

    place: Place
    distance_m: float
    score: Decimal
    reasons: list[str] = field(default_factory=list)


def fetch_candidates(center: Any, radius_m: float, limit: Optional[int] = None) -> QuerySet:
    """
    Active places within ``radius_m`` of ``center`` (GiST ``dwithin``).

    No category/q filter — the scorer, not the query, differentiates
    (P4-F2). Tags are prefetched and ``distance_m`` annotated (same pattern
    as ``places.views._spatial_queryset``), always bounded by ``limit``
    (default 300, risk #2).
    """
    qs = (
        Place.objects.filter(is_active=True)
        .filter(location__dwithin=(center, radius_m))
        .annotate(distance_m=Distance("location", center))
        .order_by("distance_m", "pk")
        .prefetch_related("tags")
    )
    if limit is None:
        limit = DEFAULT_CANDIDATE_LIMIT
    return qs[: max(0, int(limit))]


@dataclass(frozen=True)
class PulseCells:
    """res8 cells judged against their baseline for the current 5-minute slot."""

    busy: frozenset  # z >= 2.0: unusually busy
    quiet: frozenset  # z < 0: fewer active users than usual right now


def pulse_cells(center: Any, radius_m: float, now: Optional[datetime] = None) -> PulseCells:
    """
    res8 cells within ``radius_m``, judged by the P3-D6 z rule
    (z = (active - avg) / stddev, only with stddev > 0 and sample_count >= 3):
    ``busy`` when z >= 2.0, ``quiet`` when z < 0. A cell with a usable baseline
    and no aggregate in the current bucket has 0 active users. A cell without a
    usable baseline is in neither set: there is nothing to compare it with.

    Runs **once per job** (risk #1): one ``grid_disk`` + one aggregate query
    + one baseline query; scoring then checks set membership in memory.
    """
    if hasattr(center, "y") and hasattr(center, "x"):
        center_lat, center_lng = float(center.y), float(center.x)
    elif isinstance(center, (tuple, list)):
        center_lat, center_lng = float(center[0]), float(center[1])
    else:
        raise ValueError(f"Invalid center coordinates: {center}")

    if now is None:
        now = django_timezone.now()
    elif django_timezone.is_naive(now):
        now = django_timezone.make_aware(now, django_timezone.get_current_timezone())

    ist = _get_ist_timezone()
    now_ist = now.astimezone(ist)

    # Floor to the current 5-minute bucket (same convention as pulse_hotspots)
    bucket_min = (now_ist.minute // 5) * 5
    bucket_time = now_ist.replace(minute=bucket_min, second=0, microsecond=0)

    origin_cell = h3.latlng_to_cell(center_lat, center_lng, 8)
    k = int(math.ceil(radius_m / 500.0)) + 2
    ring_cells = h3.grid_disk(origin_cell, k)
    anchor_latlng = (center_lat, center_lng)
    candidate_cells = [
        cell
        for cell in ring_cells
        if h3.great_circle_distance(anchor_latlng, h3.cell_to_latlng(cell), unit="m") <= radius_m
    ]

    active = dict(
        ActivityAggregate.objects.filter(
            resolution=8,
            time_bucket=bucket_time,
            h3_index__in=candidate_cells,
            active_count__gt=0,
        ).values_list("h3_index", "active_count")
    )
    baselines = HistoricalBaseline.objects.filter(
        resolution=8,
        h3_index__in=candidate_cells,
        day_of_week=bucket_time.weekday(),
        time_bucket_minutes=bucket_time.hour * 60 + bucket_time.minute,
        sample_count__gte=3,
        stddev_active_count__gt=0,
    )

    busy, quiet = set(), set()
    for baseline in baselines:
        stddev = float(baseline.stddev_active_count)
        z = round((active.get(baseline.h3_index, 0) - float(baseline.avg_active_count)) / stddev, 2)
        if z >= 2.0:
            busy.add(baseline.h3_index)
        elif z < 0:
            quiet.add(baseline.h3_index)
    return PulseCells(busy=frozenset(busy), quiet=frozenset(quiet))


def pulse_busy_cells(center: Any, radius_m: float, now: Optional[datetime] = None) -> Set[str]:
    """The ``unusually_busy`` cells of :func:`pulse_cells`."""
    return set(pulse_cells(center, radius_m, now=now).busy)


def _preferences_for(user: Any) -> dict:
    """
    Normalized preference view. A missing ``UserPreference`` row (new user)
    resolves to the account defaults — the same values the model defaults to.
    """
    prefs = None
    if user is not None:
        try:
            prefs = user.preferences
        except ObjectDoesNotExist:
            prefs = None
    if prefs is None:
        return {
            "categories": [],
            "cuisines": [],
            "price_preference": DEFAULT_PRICE_PREFERENCE,
            "dietary": [],
            "max_walking_distance_m": DEFAULT_MAX_WALKING_DISTANCE_M,
        }
    return {
        "categories": sorted({_norm(c) for c in (prefs.preferred_categories or [])}),
        "cuisines": sorted({_norm(c) for c in (prefs.preferred_cuisines or [])}),
        "price_preference": int(prefs.price_preference),
        "dietary": sorted({_norm(d) for d in (prefs.dietary_restrictions or [])}),
        "max_walking_distance_m": int(prefs.max_walking_distance_m),
    }


def _match_reason(singular: str, plural: str, names: list[str]) -> str:
    if len(names) == 1:
        return f"{singular} '{names[0]}'"
    return f"{plural} '{', '.join(names)}'"


def score_place(
    place: Place,
    distance_m: float,
    prefs: dict,
    busy_cells: Set[str],
    quiet_cells: Set[str] = frozenset(),
) -> tuple[Decimal, list[str]]:
    """
    Apply the P4-D2 formula to one place. ``busy_cells`` and ``quiet_cells``
    are the precomputed sets from :func:`pulse_cells` (never recomputed per
    place, risk #1).

    Returns ``(score, reasons)`` — one human string per positive component,
    capped at ``MAX_REASONS``.
    """
    score = Decimal("0")
    reasons: list[str] = []

    # Comparison keys are normalized on both sides (``North Indian`` ==
    # ``north_indian``), so hand-built prefs dicts work identically to the
    # user-preference path.
    pref_categories = {_norm(c) for c in prefs["categories"]}
    pref_cuisines = {_norm(c) for c in prefs["cuisines"]}
    pref_dietary = {_norm(d) for d in prefs["dietary"]}

    # category 0/20
    category = _norm(place.category)
    if category and category in pref_categories:
        score += CATEGORY_WEIGHT
        reasons.append(f"matches preferred category '{category}'")

    tag_names = {_norm(t.name) for t in place.tags.all()}
    subcategory = _norm(place.subcategory)

    # cuisine 0/15 — tags + subcategory are the only cuisine signal
    cuisine_pool = tag_names | ({subcategory} if subcategory else set())
    matched_cuisines = sorted(pref_cuisines & cuisine_pool)
    if matched_cuisines:
        score += CUISINE_WEIGHT
        reasons.append(_match_reason("matches preferred cuisine", "matches preferred cuisines", matched_cuisines))

    # price max(0, 15 - 5*|delta|); unknown price_level = 0
    if place.price_level is not None:
        price_score = max(0, PRICE_WEIGHT - PRICE_STEP * abs(int(place.price_level) - prefs["price_preference"]))
        if price_score > 0:
            score += Decimal(price_score)
            reasons.append("within preferred price range")

    # dietary 0/5 (advisory — unknown = 0, no penalty)
    matched_dietary = sorted(pref_dietary & tag_names)
    if matched_dietary:
        score += DIETARY_WEIGHT
        reasons.append(_match_reason("matches dietary restriction", "matches dietary restrictions", matched_dietary))

    # proximity 20 -> linear 0 at 2x max walking distance
    max_walk = prefs["max_walking_distance_m"]
    if max_walk > 0:
        d = float(distance_m)
        if d <= max_walk:
            proximity = PROXIMITY_WEIGHT
        elif d >= 2 * max_walk:
            proximity = 0.0
        else:
            proximity = PROXIMITY_WEIGHT * (2 * max_walk - d) / max_walk
        proximity_dec = Decimal(str(round(proximity, 2)))
        if proximity_dec > 0:
            score += proximity_dec
            reasons.append(f"{int(round(d))} m away")

    # pulse 10/0 — set membership, precomputed per job. The reason needs evidence.
    if place.h3_index_res8 not in busy_cells:
        score += PULSE_WEIGHT
        if place.h3_index_res8 in quiet_cells:
            reasons.append("less busy than usual")

    # quality rating/5 * 15 (null rating = 0)
    if place.rating is not None:
        quality = (place.rating / Decimal(5)) * QUALITY_WEIGHT
        if quality > 0:
            score += quality
            reasons.append(f"rating {place.rating}/5")

    return score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), reasons[:MAX_REASONS]


def score_candidates(
    user: Any,
    candidates: Iterable[Place],
    busy_cells: Optional[Set[str]] = None,
    now: Optional[datetime] = None,
    quiet_cells: Optional[Set[str]] = None,
) -> list[ScoredPlace]:
    """
    Score every candidate (each must carry the ``distance_m`` annotation) and
    return them ordered ``score desc, distance_m asc, pk``.

    ``now`` is accepted for interface stability with the async task (F4);
    the pulse signal is the precomputed ``busy_cells`` set.
    """
    prefs = _preferences_for(user)
    busy = set(busy_cells or ())
    quiet = set(quiet_cells or ())
    scored = []
    for place in candidates:
        distance_m = _distance_meters(place.distance_m)
        score, reasons = score_place(place, distance_m, prefs, busy, quiet)
        scored.append(ScoredPlace(place=place, distance_m=distance_m, score=score, reasons=reasons))
    scored.sort(key=lambda sp: (-sp.score, sp.distance_m, sp.place.pk))
    return scored

