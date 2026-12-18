"""
OSM provider: tag mapping, fixture upsert, and live Overpass behaviour
(rate limit, server errors, timeouts, partial responses) over real HTTP.
"""

import pytest

from apps.common.testing import Reply
from apps.ingestion.providers import osm
from apps.ingestion.providers.base import Region, ingest_slug
from apps.ingestion.providers.osm import OSMProvider, build_query, map_category
from apps.places.models import Place, PlaceSource

FIXTURE_PATH = "apps/ingestion/fixtures/osm_sample_response.json"
TILE_BBOX = (72.80, 18.90, 72.90, 19.00)  # exactly one 0.1-degree tile


def node(node_id: int, name: str, lat: float = 18.93, lon: float = 72.83, **tags) -> dict:
    return {"type": "node", "id": node_id, "lat": lat, "lon": lon, "tags": {"name": name, **tags}}


class TestOSMMapping:
    @pytest.mark.parametrize(
        "tags, expected",
        [
            ({"amenity": "restaurant", "cuisine": "indian;chinese"}, ("restaurant", "indian")),
            ({"amenity": "fast_food"}, ("restaurant", "fast_food")),
            ({"amenity": "cafe"}, ("cafe", "cafe")),
            ({"amenity": "pub"}, ("bar", "pub")),
            ({"tourism": "guest_house"}, ("hotel", "guest_house")),
            ({"tourism": "museum", "historic": "building"}, ("attraction", "museum")),
            ({"leisure": "park"}, ("attraction", "park")),
            ({"shop": "clothes"}, ("shopping", "clothes")),
            ({"amenity": "atm"}, ("services", "atm")),
            ({"office": "company"}, ("services", "company")),
            ({"amenity": "bench"}, ("other", "bench")),
        ],
    )
    def test_category_mapping(self, tags, expected):
        assert map_category(tags) == expected

    def test_values_are_trimmed_to_column_sizes(self):
        place = Place()
        OSMProvider().apply(
            place,
            node(1, "N" * 400, phone="+91 22 2202 6526;+91 98200 00000", website="https://x.example/" + "a" * 600),
            "Mumbai",
        )
        assert len(place.name) == 255
        assert place.phone == "+91 22 2202 6526"  # first of the ';' list, fits 20 chars
        assert place.website == ""               # longer than the 500-char column: dropped
        assert place.city == "Mumbai"            # fallback when addr:city is missing

    def test_way_uses_overpass_center(self):
        place = Place()
        OSMProvider().apply(
            place, {"type": "way", "id": 9, "center": {"lat": 18.92, "lon": 72.83}, "tags": {"name": "W", "shop": "mall"}}, ""
        )
        assert (place.location.x, place.location.y) == (72.83, 18.92)

    def test_query_covers_every_poi_key_in_overpass_bbox_order(self):
        query = build_query((72.8, 18.9, 72.9, 19.0))
        assert "(18.9,72.8,19.0,72.9)" in query  # south,west,north,east
        for key in osm.POI_KEYS:
            assert f'nwr["name"]["{key}"]' in query
        assert query.endswith("out center tags;")

    def test_ingest_slug_is_deterministic_and_fits_the_column(self):
        long_slug = ingest_slug("Chhatrapati Shivaji Maharaj Vastu Sangrahalaya " * 5, "OSM", "relation/3001")
        assert len(long_slug) <= 50
        assert long_slug == ingest_slug("Chhatrapati Shivaji Maharaj Vastu Sangrahalaya " * 5, "OSM", "relation/3001")
        assert ingest_slug("Cafe", "OSM", "node/1") != ingest_slug("Cafe", "OSM", "node/2")
        # Non-Latin names keep a (slugified) prefix; Django's slugify drops combining marks.
        assert not ingest_slug("मरीन ड्राइव", "OSM", "node/3").startswith("place-")
        assert ingest_slug("!!!", "OSM", "node/4").startswith("place-")


@pytest.mark.django_db
class TestOSMFixtureUpsert:
    def test_fixture_creates_valid_places_and_skips_the_rest(self):
        provider = OSMProvider()
        region = Region(fixture_path=FIXTURE_PATH, city="Mumbai")
        features, errors = provider.fetch(region)
        assert errors == 0
        assert len(features) == 7  # 8 elements, one repeated id

        result = provider.upsert(region, features, log=lambda *a: None)
        assert (result.created, result.updated, result.unchanged, result.skipped) == (5, 0, 0, 2)
        assert PlaceSource.objects.filter(provider=PlaceSource.OSM).count() == 5

        cafe = PlaceSource.objects.get(provider="OSM", provider_id="node/1001").place
        assert cafe.name == "Cafe Mondegar"  # first element with the id wins
        assert cafe.category == "cafe" and cafe.subcategory == "coffee_shop"
        assert cafe.address == "5 Colaba Causeway"
        assert cafe.opening_hours == {"osm": "Mo-Su 08:00-23:30"}
        assert cafe.h3_index_res8 and cafe.h3_index_res9
        hotel = PlaceSource.objects.get(provider_id="way/2001").place
        assert hotel.website == ""  # no http(s) scheme
        assert all(len(p.slug) <= 50 for p in Place.objects.all())

    def test_identical_rerun_writes_nothing(self):
        provider = OSMProvider()
        region = Region(fixture_path=FIXTURE_PATH, city="Mumbai")
        features, _ = provider.fetch(region)
        provider.upsert(region, features, log=lambda *a: None)
        before = {p.pk: (p.updated_at, p.slug) for p in Place.objects.all()}

        result = provider.upsert(region, features, log=lambda *a: None)
        assert (result.created, result.updated, result.unchanged) == (0, 0, 5)
        assert {p.pk: (p.updated_at, p.slug) for p in Place.objects.all()} == before


class TestOverpassLive:
    """Live mode against a scripted local server standing in for Overpass."""

    @pytest.fixture(autouse=True)
    def fast(self, monkeypatch, scripted_server):
        monkeypatch.setattr(osm, "OVERPASS_URL", scripted_server.url)
        monkeypatch.setattr(osm, "RETRY_BACKOFFS_S", (0.0, 0.0))
        monkeypatch.setattr(osm, "HTTP_TIMEOUT_S", 0.5)
        self.server = scripted_server

    def fetch(self):
        errors = []
        features, fetch_errors = OSMProvider().fetch(Region(bbox=TILE_BBOX), log=lambda *a: None, on_error=errors.append)
        return features, fetch_errors, errors

    def test_rate_limited_then_ok(self):
        self.server.script(
            Reply(429, "rate limited", {"Retry-After": "1"}),
            Reply(200, {"elements": [node(1, "A")]}),
        )
        features, fetch_errors, _ = self.fetch()
        assert fetch_errors == 0
        assert list(features) == ["node/1"]
        assert len(self.server.requests) == 2
        assert self.server.requests[0]["method"] == "POST"

    def test_server_busy_on_every_attempt_records_the_tile(self):
        self.server.script(Reply(504, "<html>Gateway Timeout</html>"))
        features, fetch_errors, errors = self.fetch()
        assert features == {}
        assert fetch_errors == 1
        assert len(self.server.requests) == 3
        assert errors[0]["where"] == "tile 72.8,18.9,72.9,19.0"
        assert "HTTP 504" in errors[0]["error"]

    def test_partial_response_with_error_remark_is_not_used(self):
        """Overpass answers 200 with partial elements and a remark when its query times out."""
        partial = {"elements": [node(1, "Only half")], "remark": "runtime error: Query timed out in \"query\""}
        self.server.script(Reply(200, partial), Reply(200, {"elements": [node(1, "A"), node(2, "B")]}))
        features, fetch_errors, _ = self.fetch()
        assert fetch_errors == 0
        assert sorted(features) == ["node/1", "node/2"]
        assert features["node/1"]["tags"]["name"] == "A"  # the partial attempt was discarded

    def test_error_page_with_status_200_is_a_failure(self):
        self.server.script(Reply(200, "<html><p>Error: runtime error: open64: No such file</p></html>"))
        features, fetch_errors, errors = self.fetch()
        assert features == {} and fetch_errors == 1
        assert "not JSON" in errors[0]["error"]

    def test_timeout_is_retried(self):
        self.server.script(
            Reply(200, {"elements": []}, delay_s=1.5),  # longer than the 0.5 s client timeout
            Reply(200, {"elements": [node(7, "After timeout")]}),
        )
        features, fetch_errors, _ = self.fetch()
        assert fetch_errors == 0
        assert list(features) == ["node/7"]
