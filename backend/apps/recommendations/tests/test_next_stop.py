"""
GET /api/v1/recommendations/next/ and rank_next_stops: where to go next, near you, right now.

Ranking tests pass a fixed ``now`` (Wednesday 16 Dec 2026, IST). Places are placed due north
of the Mumbai anchor at known distances, so distance order is controlled.
"""

import math
import re
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import h3
import pytest
from django.contrib.gis.geos import Point

from apps.accounts.models import UserPreference
from apps.geo.factories import WeatherDataFactory
from apps.geo.models import AirQualityData
from apps.places.factories import ANCHOR_LAT, ANCHOR_LNG, PlaceFactory
from apps.recommendations.next_stop import rank_next_stops

pytestmark = pytest.mark.django_db

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 16, 13, 0, tzinfo=IST)
ANCHOR = Point(ANCHOR_LNG, ANCHOR_LAT, srid=4326)
CELL = h3.latlng_to_cell(ANCHOR_LAT, ANCHOR_LNG, 7)
URL = "/api/v1/recommendations/next/"


def place(category, subcategory="", north_m=100, hours=None, **kwargs):
    location = Point(ANCHOR_LNG, ANCHOR_LAT + north_m / 111_320, srid=4326)
    return PlaceFactory(
        category=category,
        subcategory=subcategory,
        location=location,
        opening_hours={"osm": hours} if hours else {},
        **kwargs,
    )


def weather(cell=CELL, at=NOW - timedelta(minutes=10), **values):
    return WeatherDataFactory(h3_index=cell, timestamp=at, **values)


def air(us_aqi, cell=CELL, at=NOW - timedelta(minutes=10)):
    return AirQualityData.objects.create(h3_index=cell, timestamp=at, us_aqi=us_aqi, source="open_meteo")


def rank(user=None, now=NOW, radius_m=2000, **kwargs):
    return rank_next_stops(user, ANCHOR, radius_m, now=now, **kwargs)


def names(result):
    return [stop.place.name for stop in result.results]


class TestWhatIsSuggested:
    def test_only_places_worth_visiting(self):
        place("services", "hospital", name="Hospital")
        place("other", "school", name="School")
        place("attraction", "wayside_shrine", name="Shrine")
        place("restaurant", "indian", name="Restaurant")
        place("attraction", "museum", name="Museum")
        place("shopping", "clothes", name="Clothes shop")
        place("shopping", "mall", name="Mall")
        place("other", "cinema", name="Cinema")
        assert sorted(names(rank())) == ["Cinema", "Mall", "Museum", "Restaurant"]

    def test_outside_radius_and_excluded_place_are_left_out(self):
        here = place("cafe", north_m=10, name="Where I am")
        place("cafe", north_m=500, name="Near")
        place("cafe", north_m=2500, name="Too far")
        assert names(rank(exclude=here.pk)) == ["Near"]

    def test_inactive_places_are_left_out(self):
        place("cafe", name="Closed for good", is_active=False)
        assert names(rank()) == []


class TestOpeningHours:
    def test_closed_on_arrival_is_left_out_and_counted(self):
        place("restaurant", hours="Mo-Su 18:00-23:00", name="Dinner only")
        place("restaurant", hours="Mo-Su 11:00-23:00", name="Open")
        result = rank()
        assert names(result) == ["Open"]
        assert (result.considered, result.left_out_closed) == (2, 1)

    def test_must_stay_open_thirty_minutes_after_arrival(self):
        # 100 m is a 2-minute walk: arrival 13:02, so it must be open until 13:32.
        place("restaurant", hours="Mo-Su 09:00-13:30", name="Closing")
        place("restaurant", hours="Mo-Su 09:00-13:45", north_m=110, name="Open long enough")
        result = rank()
        assert names(result) == ["Open long enough"]
        stop = result.results[0]
        assert stop.hours == "listed"
        assert stop.open_until == datetime(2026, 12, 16, 13, 45, tzinfo=IST)
        assert "open until 13:45" in stop.reasons

    def test_far_places_are_checked_at_arrival_time(self):
        # 1,900 m is a 28-minute walk: arrival 13:28, so it must be open until 13:58.
        place("cafe", hours="Mo-Su 08:00-13:50", north_m=1900, name="Closes before you have time")
        assert names(rank()) == []

    def test_unknown_hours_fall_back_to_the_kinds_assumed_hours(self):
        place("bar", "nightclub", name="Club")
        assert names(rank()) == []
        late = rank(now=NOW.replace(hour=22))
        assert names(late) == ["Club"]
        assert late.results[0].hours == "assumed"
        assert late.results[0].open_until is None
        assert not any(r.startswith("open") for r in late.results[0].reasons)

    def test_unparseable_hours_count_as_unknown(self):
        place("cafe", hours="sunrise-sunset", name="Cafe")
        assert rank().results[0].hours == "assumed"

    def test_listed_hours_earn_points_over_assumed(self):
        place("cafe", hours="24/7", name="Listed")
        place("cafe", north_m=100, name="Assumed")
        result = rank()
        assert names(result) == ["Listed", "Assumed"]
        listed, assumed = result.results
        assert listed.score - assumed.score == Decimal("15.00")
        assert "open 24 hours" in listed.reasons and listed.open_until is None


class TestConditions:
    def test_rain_puts_indoor_places_first(self):
        place("attraction", "park", north_m=100, name="Park")
        place("attraction", "museum", north_m=300, name="Museum")
        weather(precipitation_probability=Decimal("80"))
        result = rank()
        assert names(result) == ["Museum", "Park"]
        assert result.conditions.outdoor_ok is False
        assert result.conditions.problems == ["rain likely"]
        assert "usually indoors (rain likely)" in result.results[0].reasons

    def test_rain_code_alone_counts(self):
        weather(precipitation_probability=Decimal("10"), weather_code=63)
        assert rank().conditions.problems == ["rain likely"]

    def test_heat_counts(self):
        weather(temperature_c=Decimal("41.00"))
        assert rank().conditions.problems == ["41 °C"]

    def test_unhealthy_air_puts_indoor_places_first(self):
        place("attraction", "park", north_m=100, name="Park")
        place("attraction", "museum", north_m=300, name="Museum")
        air(180)
        result = rank()
        assert names(result) == ["Museum", "Park"]
        assert result.conditions.problems == ["air quality unhealthy, AQI 180"]

    def test_mixed_places_get_half_the_weather_points_when_conditions_are_poor(self):
        place("attraction", "attraction", north_m=100, name="Mixed")
        place("attraction", "park", north_m=100, name="Outdoor")
        air(180)
        mixed, outdoor = rank().results
        assert (mixed.place.name, outdoor.place.name) == ("Mixed", "Outdoor")
        assert mixed.score - outdoor.score == Decimal("10.00")

    def test_good_conditions_say_so_for_outdoor_places(self):
        place("attraction", "park", name="Park")
        weather(temperature_c=Decimal("29.00"), precipitation_probability=Decimal("5"), weather_code=1)
        air(60)
        result = rank()
        assert result.conditions.outdoor_ok is True
        assert "good weather to be outside (29 °C, AQI 60)" in result.results[0].reasons

    def test_unknown_conditions_leave_the_order_to_distance(self):
        place("attraction", "park", north_m=100, name="Park")
        place("attraction", "museum", north_m=300, name="Museum")
        result = rank()
        assert names(result) == ["Park", "Museum"]
        assert (result.conditions.weather, result.conditions.air, result.conditions.outdoor_ok) == (None, None, None)

    def test_rows_older_than_an_hour_are_ignored(self):
        weather(at=NOW - timedelta(hours=3), precipitation_probability=Decimal("90"))
        assert rank().conditions.weather is None

    def test_a_neighbouring_cell_is_used_when_the_users_cell_has_none(self):
        neighbour = sorted(h3.grid_ring(CELL, 1))[0]
        row = weather(cell=neighbour)
        assert rank().conditions.weather == row

    def test_the_users_own_cell_wins_over_a_neighbour(self):
        weather(cell=sorted(h3.grid_ring(CELL, 1))[0], precipitation_probability=Decimal("90"))
        own = weather(precipitation_probability=Decimal("0"))
        assert rank().conditions.weather == own


class TestPreferencesAndOrder:
    def test_preferred_category_in_plural_form_matches(self, user):
        UserPreference.objects.create(user=user, preferred_categories=["museums"])
        place("restaurant", north_m=100, name="Restaurant")
        place("attraction", "museum", north_m=600, name="Museum")
        result = rank(user=user)
        assert names(result) == ["Museum", "Restaurant"]
        assert "matches preferred category 'museum'" in result.results[0].reasons

    def test_preferred_cuisine_matches_subcategory(self, user):
        UserPreference.objects.create(user=user, preferred_cuisines=["South Indian"])
        place("restaurant", "pizza", north_m=100, name="Pizza")
        place("restaurant", "south_indian", north_m=400, name="Dosa")
        assert names(rank(user=user)) == ["Dosa", "Pizza"]

    def test_distance_points_fall_linearly_to_zero_at_the_radius(self):
        place("cafe", north_m=0, name="Here")
        place("cafe", north_m=1000, name="About halfway")
        here, halfway = rank().results
        assert here.score == Decimal("35.00")
        assert halfway.score == Decimal(str(round(35 * (1 - halfway.distance_m / 2000), 2)))
        assert halfway.walk_minutes == math.ceil(halfway.distance_m / 70)

    def test_top_n_caps_results(self):
        for i in range(5):
            place("cafe", north_m=100 + i * 10)
        assert len(rank(top_n=3).results) == 3


class TestApi:
    def test_requires_authentication(self, api_client):
        assert api_client.get(f"{URL}?lat={ANCHOR_LAT}&lng={ANCHOR_LNG}").status_code == 401

    def test_response_shape(self, api_client, user):
        api_client.force_authenticate(user=user)
        place("cafe", hours="24/7", name="Always open")
        response = api_client.get(f"{URL}?{urlencode({'lat': ANCHOR_LAT, 'lng': ANCHOR_LNG})}")
        assert response.status_code == 200
        data = response.json()
        assert set(data) == {"generated_at", "radius_m", "conditions", "considered", "left_out_closed", "results"}
        assert data["radius_m"] == 2000.0  # a new user's max walking distance
        assert data["conditions"] == {"weather": None, "air_quality": None, "outdoor_ok": None, "problems": []}
        item = data["results"][0]
        assert set(item) == {"place", "walk_minutes", "hours", "open_until", "score", "reasons"}
        assert item["place"]["name"] == "Always open"
        assert item["place"]["distance_m"] == pytest.approx(100, abs=1)
        assert item["hours"] == "listed" and item["open_until"] is None

    def test_conditions_are_serialized(self, api_client, user):
        api_client.force_authenticate(user=user)
        from django.utils import timezone

        weather(at=timezone.now() - timedelta(minutes=5), precipitation_probability=Decimal("70"))
        air(80, at=timezone.now() - timedelta(minutes=5))
        data = api_client.get(f"{URL}?lat={ANCHOR_LAT}&lng={ANCHOR_LNG}").json()
        assert data["conditions"]["weather"]["precipitation_probability"] == "70.00"
        assert data["conditions"]["air_quality"]["us_aqi"] == 80
        assert data["conditions"]["outdoor_ok"] is False

    def test_radius_defaults_to_the_users_walking_distance_and_is_clamped(self, api_client, user):
        api_client.force_authenticate(user=user)
        UserPreference.objects.create(user=user, max_walking_distance_m=800)
        base = f"{URL}?lat={ANCHOR_LAT}&lng={ANCHOR_LNG}"
        assert api_client.get(base).json()["radius_m"] == 800.0
        assert api_client.get(f"{base}&radius_m=99999").json()["radius_m"] == 5000.0
        assert api_client.get(f"{base}&radius_m=1").json()["radius_m"] == 100.0

    @pytest.mark.parametrize(
        "query",
        ["lng=72.8", "lat=18.9&lng=72.8&radius_m=far", "lat=18.9&lng=72.8&exclude=not-a-uuid", "lat=18.9&lng=72.8&top_n=x"],
    )
    def test_bad_parameters_are_400(self, api_client, user, query):
        api_client.force_authenticate(user=user)
        response = api_client.get(f"{URL}?{query}")
        assert response.status_code == 400
        assert response.json()["error"] is True

    def test_does_not_shadow_the_job_endpoint(self, api_client, user):
        api_client.force_authenticate(user=user)
        assert api_client.get("/api/v1/recommendations/00000000-0000-0000-0000-000000000000/").status_code == 404


class TestQueries:
    @pytest.fixture(autouse=True)
    def srid_cached(self):
        rank()  # GeoDjango looks up spatial_ref_sys once per process on the first distance query
    def test_query_count_does_not_grow_with_candidates(self, django_assert_num_queries):
        from apps.places.factories import TagFactory

        tag = TagFactory(name="south_indian")
        for i in range(30):
            place("restaurant", north_m=100 + i * 10, tags=[tag])
        # weather, air quality, candidates, and tags for the 10 returned places only
        with django_assert_num_queries(4) as queries:
            result = rank()
            assert all(list(stop.place.tags.all()) == [tag] for stop in result.results)
        tags_sql = queries.captured_queries[-1]["sql"]
        returned = {stop.place.pk.hex for stop in result.results}
        assert set(re.findall(r"'([0-9a-f]{32})'::uuid", tags_sql)) == returned

    def test_cuisine_preferences_load_tags_for_every_candidate_once(self, user, django_assert_num_queries):
        from apps.places.factories import TagFactory

        UserPreference.objects.create(user=user, preferred_cuisines=["South Indian"])
        user = type(user).objects.get(pk=user.pk)
        tagged = TagFactory(name="south_indian")
        place("restaurant", "pizza", north_m=100, name="Pizza")
        place("restaurant", "pizza", north_m=400, name="Tagged", tags=[tagged])
        # preferences, weather, air quality, candidates, tags
        with django_assert_num_queries(5):
            assert names(rank(user=user)) == ["Tagged", "Pizza"]
