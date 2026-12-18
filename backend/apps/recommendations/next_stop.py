"""
Next stop: where to go next, near you, right now.

One synchronous query, built only from data that exists without our own users: places,
their listed opening hours, the current weather and air quality, distance, and the user's
preferences.

Candidates are active places of a kind worth visiting (``KINDS``) within ``radius_m``, the
``NEAREST_CANDIDATES`` nearest. A place is left out when its hours say it is closed when
you arrive or within ``STAY_MINUTES`` after that. Arrival is now plus the walk at
``WALK_M_PER_MIN``. Hours are the place's own OSM ``opening_hours`` when the parser
understands them ("listed"); otherwise the kind's assumed hours ("assumed"), which are a
stated assumption, not data.

Score, 0 to 100:

- ``distance``  35 x (1 - distance / radius)
- ``open``      15 when listed hours confirm the place is open on arrival; 0 for assumed hours
- ``weather``   20 when the place suits current conditions. Indoor places always do; outdoor
                places only when rain is unlikely, it is below 40 °C and the US AQI is 150 or
                less; mixed places get 10 when conditions are poor. 0 for every place when
                conditions are unknown, so unknown weather never changes the order.
- ``category``  15 for a preferred category, matched on category or subcategory, plurals too
- ``cuisine``   10 for a preferred cuisine in the subcategory or tags
- ``dietary``    5 for a dietary restriction in the tags

Ordered by score, then distance, then id. There is no crowd term: no source of crowd data
exists yet. There is no price or rating term: no place in the OpenStreetMap data has either.
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional
from uuid import UUID

import h3
from django.contrib.gis.db.models.functions import Distance
from django.db.models import Q, prefetch_related_objects
from django.utils import timezone

from apps.geo.models import AirQualityData, WeatherData
from apps.geo.views import WEATHER_RESOLUTION
from apps.places.models import Place
from apps.places.opening_hours import open_until, parse

from .scoring import _match_reason, _norm, _preferences_for

DISTANCE_WEIGHT = 35.0
OPEN_WEIGHT = Decimal("15")
WEATHER_WEIGHT = Decimal("20")
CATEGORY_WEIGHT = Decimal("15")
CUISINE_WEIGHT = Decimal("10")
DIETARY_WEIGHT = Decimal("5")

#: Straight-line meters walked per minute: about 4.2 km/h, which leaves room for detours.
WALK_M_PER_MIN = 70
#: A suggestion must stay open at least this long after you arrive.
STAY_MINUTES = 30
#: Bound on the places scored per request, nearest first.
NEAREST_CANDIDATES = 500

#: WMO weather codes for drizzle, rain, snow, showers and thunderstorms.
RAIN_CODES = frozenset([*range(51, 68), *range(71, 78), *range(80, 87), *range(95, 100)])
RAIN_PROBABILITY_PCT = 50
RAIN_MM = Decimal("0.5")
#: The India Meteorological Department's heat-wave floor for the plains.
HEAT_C = 40
#: US AQI above this is "Unhealthy" for everyone (US EPA categories).
UNHEALTHY_AQI = 150

INDOOR, OUTDOOR, MIXED = "indoor", "outdoor", "mixed"


@dataclass(frozen=True)
class Kind:
    setting: str
    #: An OSM opening_hours string, used only when the place lists no hours we can read.
    assumed_hours: str


_ANY = "*"
KINDS: dict[tuple[str, str], Optional[Kind]] = {
    ("restaurant", _ANY): Kind(INDOOR, "08:00-23:00"),
    # Fast food is as often a street stall as a room with seats.
    ("restaurant", "fast_food"): Kind(MIXED, "08:00-23:00"),
    ("cafe", _ANY): Kind(INDOOR, "08:00-22:00"),
    ("bar", _ANY): Kind(INDOOR, "12:00-23:30"),
    ("bar", "nightclub"): Kind(INDOOR, "20:00-01:00"),
    ("attraction", _ANY): Kind(OUTDOOR, "06:00-19:00"),
    **{("attraction", s): Kind(INDOOR, "10:00-17:00") for s in ("museum", "gallery")},
    **{("attraction", s): Kind(MIXED, "09:00-18:00") for s in ("attraction", "yes", "building", "manor")},
    # Roadside markers, not places to go to.
    **{("attraction", s): None for s in ("wayside_shrine", "wayside_cross")},
    **{
        ("shopping", s): Kind(INDOOR, "10:00-21:00")
        for s in ("mall", "department_store", "books", "gift", "art", "craft", "antiques", "handicraft")
    },
    ("shopping", "marketplace"): Kind(OUTDOOR, "09:00-21:00"),
    **{("other", s): Kind(INDOOR, "10:00-23:00") for s in ("cinema", "theatre", "arts_centre")},
    **{("other", s): Kind(INDOOR, "10:00-18:00") for s in ("aquarium", "planetarium")},
    **{("other", s): Kind(INDOOR, "11:00-22:00") for s in ("amusement_arcade", "bowling_alley", "escape_game")},
    **{("other", s): Kind(OUTDOOR, "09:00-18:00") for s in ("water_park", "beach_resort", "picnic_site")},
}


def kind_for(category: str, subcategory: str) -> Optional[Kind]:
    if (category, subcategory) in KINDS:
        return KINDS[(category, subcategory)]
    return KINDS.get((category, _ANY))


def _visitable() -> Q:
    """The KINDS table as one WHERE clause, so the database returns only visitable places."""
    query = Q(pk__in=[])
    categories = {category for category, _ in KINDS}
    for category in sorted(categories):
        named = {sub: kind for (cat, sub), kind in KINDS.items() if cat == category and sub != _ANY}
        if (category, _ANY) in KINDS:
            excluded = sorted(sub for sub, kind in named.items() if kind is None)
            query |= Q(category=category) & ~Q(subcategory__in=excluded)
        else:
            query |= Q(category=category, subcategory__in=sorted(s for s, k in named.items() if k))
    return query


VISITABLE = _visitable()


@dataclass
class Conditions:
    """Weather and air quality for the current hour where the user is; either may be missing."""

    weather: Optional[WeatherData]
    air: Optional[AirQualityData]

    @property
    def known(self) -> bool:
        return self.weather is not None or self.air is not None

    @property
    def problems(self) -> list[str]:
        found = []
        weather = self.weather
        if weather is not None:
            probability, rain_mm = weather.precipitation_probability, weather.precipitation_mm
            if (
                (probability is not None and probability >= RAIN_PROBABILITY_PCT)
                or (rain_mm is not None and rain_mm >= RAIN_MM)
                or weather.weather_code in RAIN_CODES
            ):
                found.append("rain likely")
            if weather.temperature_c is not None and weather.temperature_c >= HEAT_C:
                found.append(f"{weather.temperature_c:.0f} °C")
        if self.air is not None and self.air.us_aqi is not None and self.air.us_aqi > UNHEALTHY_AQI:
            found.append(f"air quality unhealthy, AQI {self.air.us_aqi}")
        return found

    @property
    def outdoor_ok(self) -> Optional[bool]:
        return not self.problems if self.known else None

    def summary(self) -> str:
        parts = []
        if self.weather is not None and self.weather.temperature_c is not None:
            parts.append(f"{self.weather.temperature_c:.0f} °C")
        if self.air is not None and self.air.us_aqi is not None:
            parts.append(f"AQI {self.air.us_aqi}")
        return ", ".join(parts)


def current_conditions(anchor: Any, now: datetime) -> Conditions:
    """The rows for the current hour in the user's cell, else in a neighbouring cell."""
    cell = h3.latlng_to_cell(anchor.y, anchor.x, WEATHER_RESOLUTION)
    cells = [cell, *sorted(h3.grid_ring(cell, 1))]
    hour = {"timestamp__gt": now - timedelta(hours=1), "timestamp__lte": now}

    def nearest(model):
        rows = {row.h3_index: row for row in model.objects.filter(h3_index__in=cells, **hour).order_by("timestamp")}
        return next((rows[c] for c in cells if c in rows), None)

    return Conditions(weather=nearest(WeatherData), air=nearest(AirQualityData))


@dataclass
class NextStop:
    place: Place
    distance_m: float
    walk_minutes: int
    hours: str  # "listed" or "assumed"
    open_until: Optional[datetime]  # listed hours only; None when open around the clock
    score: Decimal
    reasons: list[str] = field(default_factory=list)


@dataclass
class NextStops:
    generated_at: datetime
    radius_m: float
    conditions: Conditions
    considered: int
    left_out_closed: int
    results: list[NextStop]


def _singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _weather_points(kind: Kind, conditions: Conditions) -> tuple[Decimal, Optional[str]]:
    if not conditions.known:
        return Decimal("0"), None
    if conditions.outdoor_ok:
        if kind.setting == OUTDOOR:
            return WEATHER_WEIGHT, f"good weather to be outside ({conditions.summary()})"
        return WEATHER_WEIGHT, None
    if kind.setting == INDOOR:
        return WEATHER_WEIGHT, f"usually indoors ({'; '.join(conditions.problems)})"
    if kind.setting == MIXED:
        return WEATHER_WEIGHT / 2, None
    return Decimal("0"), None


def rank_next_stops(
    user: Any,
    anchor: Any,
    radius_m: float,
    top_n: int = 10,
    exclude: Optional[UUID] = None,
    now: Optional[datetime] = None,
) -> NextStops:
    now = now or timezone.now()
    local_now = timezone.localtime(now)
    prefs = _preferences_for(user)
    pref_categories = set(prefs["categories"]) | {_singular(c) for c in prefs["categories"]}
    pref_cuisines = set(prefs["cuisines"])
    pref_dietary = set(prefs["dietary"])
    conditions = current_conditions(anchor, now)

    # Tags matter for scoring only with cuisine or dietary preferences. Otherwise they are
    # loaded for the returned places alone: for ~250 candidates they were a third of the time.
    tags_for_scoring = bool(pref_cuisines or pref_dietary)
    candidates = (
        Place.objects.filter(is_active=True, location__dwithin=(anchor, radius_m))
        .filter(VISITABLE)
        .annotate(distance_m=Distance("location", anchor))
        .order_by("distance_m", "pk")
    )
    if tags_for_scoring:
        candidates = candidates.prefetch_related("tags")
    if exclude is not None:
        candidates = candidates.exclude(pk=exclude)
    candidates = list(candidates[:NEAREST_CANDIDATES])

    ranked: list[NextStop] = []
    left_out_closed = 0
    for place in candidates:
        kind = kind_for(place.category, place.subcategory)
        if kind is None:  # VISITABLE already filtered these out
            continue
        distance_m = float(place.distance_m.m)
        walk_minutes = max(1, math.ceil(distance_m / WALK_M_PER_MIN))
        arrival = local_now + timedelta(minutes=walk_minutes)

        listed = parse(str((place.opening_hours or {}).get("osm", "")))
        timeline = listed or parse(kind.assumed_hours)
        closes_at = open_until(timeline, arrival, STAY_MINUTES)
        if closes_at is None:
            left_out_closed += 1
            continue

        score = Decimal(str(round(DISTANCE_WEIGHT * max(0.0, 1 - distance_m / radius_m), 2)))
        reasons = [f"{walk_minutes} min walk"]
        around_the_clock = closes_at - arrival >= timedelta(days=6)
        if listed:
            score += OPEN_WEIGHT
            reasons.append("open 24 hours" if around_the_clock else f"open until {closes_at:%H:%M}")

        points, reason = _weather_points(kind, conditions)
        score += points
        if reason:
            reasons.append(reason)

        keys = {_norm(place.category), _norm(place.subcategory)} - {""}
        matched_categories = sorted(keys & pref_categories)
        if matched_categories:
            score += CATEGORY_WEIGHT
            reasons.append(f"matches preferred category '{matched_categories[0]}'")
        tag_names = {_norm(tag.name) for tag in place.tags.all()} if tags_for_scoring else set()
        cuisines = sorted(pref_cuisines & (tag_names | ({_norm(place.subcategory)} - {""})))
        if cuisines:
            score += CUISINE_WEIGHT
            reasons.append(_match_reason("matches preferred cuisine", "matches preferred cuisines", cuisines))
        dietary = sorted(pref_dietary & tag_names)
        if dietary:
            score += DIETARY_WEIGHT
            reasons.append(_match_reason("matches dietary restriction", "matches dietary restrictions", dietary))

        ranked.append(
            NextStop(
                place=place,
                distance_m=distance_m,
                walk_minutes=walk_minutes,
                hours="listed" if listed else "assumed",
                open_until=None if (not listed or around_the_clock) else closes_at,
                score=score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                reasons=reasons,
            )
        )

    ranked.sort(key=lambda stop: (-stop.score, stop.distance_m, stop.place.pk))
    ranked = ranked[:top_n]
    if not tags_for_scoring:
        prefetch_related_objects([stop.place for stop in ranked], "tags")  # the response shows them
    return NextStops(
        generated_at=now,
        radius_m=radius_m,
        conditions=conditions,
        considered=len(candidates),
        left_out_closed=left_out_closed,
        results=ranked,
    )
