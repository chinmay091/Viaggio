"""
Rule-based scorer tests (P4-F2).

Each P4-D2 factor is tested in isolation (all other factors zeroed), then a
composite hand-computed run, new-user account defaults, empty input, reason
content, determinism/tie-breaks, and the bounded spatial fetch.
Same Mumbai anchor (P4-D7); no network; absolute imports only.
"""

from datetime import timedelta
from decimal import Decimal

import h3
import pytest
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.geos import Point
from django.utils import timezone

from apps.activity.factories import ActivityAggregateFactory, HistoricalBaselineFactory
from apps.activity.services import _get_ist_timezone
from apps.accounts.factories import UserFactory
from apps.accounts.models import UserPreference
from apps.places.factories import ANCHOR_LAT, ANCHOR_LNG, PlaceFactory, TagFactory
from apps.places.models import Place
from apps.recommendations.scoring import (
    MAX_REASONS,
    fetch_candidates,
    pulse_busy_cells,
    pulse_cells,
    score_candidates,
    score_place,
)

ANCHOR = Point(ANCHOR_LNG, ANCHOR_LAT, srid=4326)


def make_prefs(categories=(), cuisines=(), price=2, dietary=(), max_walk=2000):
    return {
        "categories": sorted(categories),
        "cuisines": sorted(cuisines),
        "price_preference": price,
        "dietary": sorted(dietary),
        "max_walking_distance_m": max_walk,
    }


def neutral_prefs():
    """Prefs that hit nothing (all empty lists)."""
    return make_prefs()


def zeroed_busy(place):
    """Busy set that zeroes the pulse factor for this place."""
    return {place.h3_index_res8} if place.h3_index_res8 else set()


FAR_M = 10000.0  # beyond 2x the default 2000 m walk band -> proximity 0


def neutral_score(place, prefs=neutral_prefs(), busy=None, distance=FAR_M):
    busy = zeroed_busy(place) if busy is None else busy
    return score_place(place, distance, prefs, busy)


def _neutral_place(**overrides):
    """A place that scores 0 under neutral prefs (no tags/price/rating)."""
    fields = dict(category="shopping", subcategory="", price_level=None, rating=None)
    fields.update(overrides)
    return PlaceFactory(**fields)


def _current_bucket(now=None):
    """The current 5-minute IST bucket (same convention as the pulse service)."""
    now = now or timezone.now()
    ist = _get_ist_timezone()
    now_ist = now.astimezone(ist)
    return now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)


# --- factor isolation (P4-D2) ----------------------------------------------


@pytest.mark.django_db
def test_category_factor_hit_and_miss():
    prefs = make_prefs(categories=["cafe"])
    hit = _neutral_place(category="cafe")
    miss = _neutral_place(category="restaurant")
    assert neutral_score(hit, prefs) == (Decimal("20.00"), ["matches preferred category 'cafe'"])
    assert neutral_score(miss, prefs) == (Decimal("0.00"), [])


@pytest.mark.django_db
def test_cuisine_factor_via_tag():
    tag = TagFactory(name="italian")
    prefs = make_prefs(cuisines=["italian"])
    place = _neutral_place(tags=[tag])
    score, reasons = neutral_score(place, prefs)
    assert score == Decimal("15.00")
    assert reasons == ["matches preferred cuisine 'italian'"]


@pytest.mark.django_db
def test_cuisine_factor_via_subcategory():
    prefs = make_prefs(cuisines=["north_indian"])
    place = _neutral_place(subcategory="North Indian")  # case-insensitive match
    score, reasons = neutral_score(place, prefs)
    assert score == Decimal("15.00")
    # Normalized: "North Indian" (subcategory) matches "north_indian" (preference).
    assert reasons == ["matches preferred cuisine 'north indian'"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("price_level", "preference", "expected"),
    [
        (2, 2, Decimal("15.00")),  # distance 0
        (3, 2, Decimal("10.00")),  # distance 1
        (1, 2, Decimal("10.00")),  # distance 1 (other side)
        (4, 2, Decimal("5.00")),   # distance 2
        (4, 1, Decimal("0.00")),   # distance 3 -> 0
    ],
)
def test_price_factor_distance(price_level, preference, expected):
    prefs = make_prefs(price=preference)
    place = _neutral_place(price_level=price_level)
    score, reasons = neutral_score(place, prefs)
    assert score == expected
    assert ("within preferred price range" in reasons) == (expected > 0)


@pytest.mark.django_db
def test_dietary_factor_tag_hit():
    tag = TagFactory(name="vegetarian")
    prefs = make_prefs(dietary=["vegetarian"])
    place = _neutral_place(tags=[tag])
    score, reasons = neutral_score(place, prefs)
    assert score == Decimal("5.00")
    assert reasons == ["matches dietary restriction 'vegetarian'"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("distance_m", "max_walk", "expected"),
    [
        (1000.0, 2000, Decimal("20.00")),  # 0.5x max -> full 20
        (2000.0, 2000, Decimal("20.00")),  # 1.0x max -> full 20 (boundary inclusive)
        (3000.0, 2000, Decimal("10.00")),  # 1.5x max -> linear 10
        (5000.0, 2000, Decimal("0.00")),   # 2.5x max -> 0 (boundary inclusive)
    ],
)
def test_proximity_factor_fraction_of_max(distance_m, max_walk, expected):
    prefs = make_prefs(max_walk=max_walk)
    place = _neutral_place()
    score, reasons = score_place(place, distance_m, prefs, zeroed_busy(place))
    assert score == expected
    assert (f"{int(round(distance_m))} m away" in reasons) == (expected > 0)


@pytest.mark.django_db
def test_pulse_factor_busy_and_free():
    place = _neutral_place()
    busy_score, busy_reasons = score_place(place, FAR_M, neutral_prefs(), {place.h3_index_res8})
    assert busy_score == Decimal("0.00")
    assert "less busy than usual" not in busy_reasons
    free_score, free_reasons = score_place(place, FAR_M, neutral_prefs(), set())
    assert free_score == Decimal("10.00")
    assert free_reasons == []  # no baseline says it is less busy than usual
    quiet_score, quiet_reasons = score_place(place, FAR_M, neutral_prefs(), set(), {place.h3_index_res8})
    assert quiet_score == Decimal("10.00")
    assert quiet_reasons == ["less busy than usual"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("rating", "expected"),
    [
        (None, Decimal("0.00")),               # null rating -> 0
        (Decimal("1.00"), Decimal("3.00")),    # 1/5 * 15
        (Decimal("2.50"), Decimal("7.50")),    # 2.5/5 * 15
        (Decimal("5.00"), Decimal("15.00")),   # 5/5 * 15
    ],
)
def test_rating_scale_including_null(rating, expected):
    place = _neutral_place(rating=rating)
    score, reasons = score_place(place, FAR_M, neutral_prefs(), zeroed_busy(place))
    assert score == expected
    assert (f"rating {rating}/5" in reasons) == (expected > 0)


@pytest.mark.django_db
def test_pulse_busy_cells_single_lookup():
    """One grid_disk + two queries per job: only z >= 2.0 in the current bucket."""
    cell_busy = h3.latlng_to_cell(ANCHOR_LAT, ANCHOR_LNG, 8)
    ring = h3.grid_ring(cell_busy, 1)
    cell_free, cell_no_baseline = ring[0], ring[1]
    bucket = _current_bucket()

    place_busy = _neutral_place(location=ANCHOR)
    place_free = _neutral_place(location=Point(*reversed(h3.cell_to_latlng(cell_free)), srid=4326))
    place_nb = _neutral_place(location=Point(*reversed(h3.cell_to_latlng(cell_no_baseline)), srid=4326))
    assert (place_busy.h3_index_res8, place_free.h3_index_res8, place_nb.h3_index_res8) == (
        cell_busy,
        cell_free,
        cell_no_baseline,
    )

    # Defaults avg=10 / stddev=2: active 14 -> z=2.0 (busy), active 12 -> z=1.0 (free).
    ActivityAggregateFactory(h3_index=cell_busy, time_bucket=bucket, active_count=14, event_count=14)
    ActivityAggregateFactory(h3_index=cell_free, time_bucket=bucket, active_count=12, event_count=12)
    ActivityAggregateFactory(
        h3_index=cell_no_baseline, time_bucket=bucket, active_count=14, event_count=14
    )  # high but no baseline -> not busy
    slot = bucket.hour * 60 + bucket.minute
    HistoricalBaselineFactory(h3_index=cell_busy, day_of_week=bucket.weekday(), time_bucket_minutes=slot)
    HistoricalBaselineFactory(h3_index=cell_free, day_of_week=bucket.weekday(), time_bucket_minutes=slot)
    # Stale bucket (z=2.0, but the previous 5-minute slot) must be ignored.
    stale_bucket = bucket - timedelta(minutes=5)
    ActivityAggregateFactory(h3_index=cell_free, time_bucket=stale_bucket, active_count=14, event_count=14)
    HistoricalBaselineFactory(
        h3_index=cell_free,
        day_of_week=stale_bucket.weekday(),
        time_bucket_minutes=stale_bucket.hour * 60 + stale_bucket.minute,
    )

    assert pulse_busy_cells(ANCHOR, 10000.0, now=bucket) == {cell_busy}


@pytest.mark.django_db
def test_composite_hand_computed_full_score_place_wins():
    """All seven P4-D2 factors at max = exactly 100.00, ranked first."""
    user = UserFactory()
    UserPreference.objects.create(
        user=user,
        preferred_categories=["cafe"],
        preferred_cuisines=["thai"],
        price_preference=2,
        dietary_restrictions=["vegan"],
        max_walking_distance_m=2000,
    )
    tag_cuisine = TagFactory(name="thai")
    tag_dietary = TagFactory(name="vegan")
    full = _neutral_place(
        category="cafe",
        tags=[tag_cuisine, tag_dietary],
        price_level=2,
        rating=Decimal("5.00"),
        location=ANCHOR,  # distance 0 -> full proximity, deterministic
    )
    partial = _neutral_place(category="cafe")

    candidates = (
        Place.objects.filter(pk__in=[full.pk, partial.pk])
        .annotate(distance_m=Distance("location", ANCHOR))
        .prefetch_related("tags")
    )
    scored = score_candidates(user, candidates, set())
    assert [sp.place.pk for sp in scored] == [full.pk, partial.pk]
    assert scored[0].score == Decimal("100.00")  # 20 + 15 + 15 + 5 + 20 + 10 + 15
    assert len(scored[0].reasons) == MAX_REASONS  # cap exercised (7 positive factors)
    assert scored[0].reasons == [
        "matches preferred category 'cafe'",
        "matches preferred cuisine 'thai'",
        "within preferred price range",
        "matches dietary restriction 'vegan'",
        "0 m away",
    ]


@pytest.mark.django_db
def test_new_user_scores_with_account_defaults():
    """No UserPreference row -> account defaults (price 2, 2000 m walk), no special path."""
    user = UserFactory()
    place = _neutral_place(category="cafe", price_level=2, location=ANCHOR)
    candidates = (
        Place.objects.filter(pk=place.pk)
        .annotate(distance_m=Distance("location", ANCHOR))
        .prefetch_related("tags")
    )
    first = score_candidates(user, candidates, set())
    second = score_candidates(user, candidates, set())
    # category "cafe" is NOT preferred by default -> no category factor;
    # 15 (price 2) + 20 (at anchor) + 10 (pulse) + 0 (no rating) = 45.00
    assert first[0].score == Decimal("45.00")
    assert first[0].reasons == ["within preferred price range", "0 m away"]  # no crowd data: no pulse reason
    assert [sp.score for sp in first] == [sp.score for sp in second]
    assert [sp.reasons for sp in first] == [sp.reasons for sp in second]


def test_empty_candidate_list_returns_empty():
    assert score_candidates(None, [], set()) == []


@pytest.mark.django_db
def test_reasons_content_verbatim_spot_checks():
    tag = TagFactory(name="north_indian")
    place = _neutral_place(category="cafe", subcategory="North Indian", tags=[tag], price_level=2)
    prefs = make_prefs(categories=["cafe"], cuisines=["north_indian"], price=2)
    score, reasons = score_place(place, 120.0, prefs, set(), {place.h3_index_res8})
    assert score == Decimal("80.00")  # 20 + 15 + 15 + 20 + 10
    # Risk #4: the most common reason strings are locked verbatim.
    assert "matches preferred category 'cafe'" in reasons
    assert "120 m away" in reasons
    assert "less busy than usual" in reasons


@pytest.mark.django_db
def test_determinism_ties_broken_by_distance_then_pk():
    step = 0.0010  # ~105 m east of the anchor at this latitude
    a1 = _neutral_place(rating=Decimal("4.00"), location=Point(ANCHOR_LNG + step, ANCHOR_LAT, srid=4326))
    a2 = _neutral_place(rating=Decimal("4.00"), location=Point(ANCHOR_LNG + step, ANCHOR_LAT, srid=4326))
    c = _neutral_place(rating=Decimal("4.00"), location=Point(ANCHOR_LNG + 2 * step, ANCHOR_LAT, srid=4326))
    b = _neutral_place(rating=Decimal("4.00"), location=Point(ANCHOR_LNG + 3 * step, ANCHOR_LAT, srid=4326))
    candidates = (
        Place.objects.filter(pk__in=[a1.pk, a2.pk, c.pk, b.pk])
        .annotate(distance_m=Distance("location", ANCHOR))
        .prefetch_related("tags")
    )
    first = score_candidates(None, list(candidates), set())
    second = score_candidates(None, list(candidates), set())
    # a1/a2 are tied on score AND distance -> pk (UUID) is the final break.
    pair = [a1, a2] if a1.pk < a2.pk else [a2, a1]
    assert [sp.place.pk for sp in first] == [pair[0].pk, pair[1].pk, c.pk, b.pk]
    assert [(sp.score, sp.distance_m, sp.reasons) for sp in first] == [
        (sp.score, sp.distance_m, sp.reasons) for sp in second
    ]


@pytest.mark.django_db
def test_fetch_candidates_radius_distance_order_and_limit():
    near = _neutral_place(location=Point(ANCHOR_LNG + 0.001, ANCHOR_LAT, srid=4326))   # ~105 m
    far = _neutral_place(location=Point(ANCHOR_LNG + 0.05, ANCHOR_LAT, srid=4326))    # ~5.3 km
    outside = _neutral_place(location=Point(ANCHOR_LNG + 0.2, ANCHOR_LAT, srid=4326))  # ~21 km
    inactive = _neutral_place(
        location=Point(ANCHOR_LNG + 0.002, ANCHOR_LAT, srid=4326), is_active=False
    )

    results = list(fetch_candidates(ANCHOR, 6000.0, limit=10))
    pks = [p.pk for p in results]
    assert pks == [near.pk, far.pk]  # inside radius only, nearest first
    assert outside.pk not in pks and inactive.pk not in pks
    assert all(p.distance_m.m > 0 for p in results)
    assert fetch_candidates(ANCHOR, 6000.0, limit=1)[0].pk == near.pk


@pytest.mark.django_db
def test_no_crowd_data_gives_the_points_but_not_the_less_busy_reason():
    """Without a baseline nothing says the place is less busy than usual; the score is unchanged."""
    place = _neutral_place()
    score, reasons = score_place(place, FAR_M, neutral_prefs(), set())
    assert score == Decimal("10.00")
    assert reasons == []


@pytest.mark.django_db
def test_pulse_cells_quiet_only_below_a_usable_baseline():
    """quiet = z < 0 against a baseline with stddev > 0 and sample_count >= 3."""
    bucket = _current_bucket()
    slot = dict(day_of_week=bucket.weekday(), time_bucket_minutes=bucket.hour * 60 + bucket.minute)
    origin = h3.latlng_to_cell(ANCHOR_LAT, ANCHOR_LNG, 8)
    below, empty, above, thin, flat, none, busy = [origin, *h3.grid_ring(origin, 1)]

    # Baseline defaults: avg 10, stddev 2, sample_count 10.
    ActivityAggregateFactory(h3_index=below, time_bucket=bucket, active_count=7, event_count=7)  # z = -1.5
    HistoricalBaselineFactory(h3_index=below, **slot)
    HistoricalBaselineFactory(h3_index=empty, **slot)  # no aggregate: 0 active, z = -5
    ActivityAggregateFactory(h3_index=above, time_bucket=bucket, active_count=12, event_count=12)  # z = 1
    HistoricalBaselineFactory(h3_index=above, **slot)
    HistoricalBaselineFactory(h3_index=thin, sample_count=2, **slot)  # too few weeks
    HistoricalBaselineFactory(h3_index=flat, stddev_active_count=Decimal("0.00"), **slot)  # no spread
    ActivityAggregateFactory(h3_index=busy, time_bucket=bucket, active_count=14, event_count=14)  # z = 2
    HistoricalBaselineFactory(h3_index=busy, **slot)

    cells = pulse_cells(ANCHOR, 10000.0, now=bucket)
    assert cells.quiet == {below, empty}
    assert cells.busy == {busy}
    assert none not in cells.quiet | cells.busy
