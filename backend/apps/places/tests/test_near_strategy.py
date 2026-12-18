"""
near/?strategy=h3 must return exactly what the default GiST path returns: the
H3 cover is only a candidate filter, the exact distance check decides.
"""

import random

import h3
import pytest
from django.contrib.gis.geos import Point

from apps.places.models import Place
from apps.places.views import H3_RES9_MAX_RADIUS_M, _spatial_queryset, h3_cover

pytestmark = pytest.mark.django_db

CENTER = (18.94, 72.835)  # lat, lng
NEAR_URL = "/api/v1/places/near/"


@pytest.fixture
def scattered_places():
    """400 places within ~12 km of CENTER, denser near the middle."""
    rng = random.Random(7)
    places = []
    for i in range(400):
        spread = 0.02 if i % 2 else 0.11
        lat = CENTER[0] + rng.uniform(-spread, spread)
        lng = CENTER[1] + rng.uniform(-spread, spread)
        place = Place(name=f"P{i}", slug=f"p-{i}", category="cafe", location=Point(lng, lat, srid=4326))
        place.fill_derived_fields()
        places.append(place)
    Place.objects.bulk_create(places)


@pytest.mark.parametrize("radius_m", [150, 600, 1000, 1001, 2500, 8000])
@pytest.mark.parametrize("center", [CENTER, (18.955, 72.82), (19.0, 72.9)])
def test_h3_returns_the_same_places_in_the_same_order(scattered_places, radius_m, center):
    anchor = Point(center[1], center[0], srid=4326)
    gist = list(_spatial_queryset(anchor, radius_m, {}, strategy="gist").values_list("pk", flat=True))
    via_h3 = list(_spatial_queryset(anchor, radius_m, {}, strategy="h3").values_list("pk", flat=True))
    assert via_h3 == gist


def test_cover_contains_every_place_inside_the_radius(scattered_places):
    anchor = Point(CENTER[1], CENTER[0], srid=4326)
    for radius_m in (H3_RES9_MAX_RADIUS_M, 5000):
        column, cells = h3_cover(anchor, radius_m)
        inside = _spatial_queryset(anchor, radius_m, {}, strategy="gist").values_list(column, flat=True)
        assert set(inside) <= set(cells)
        res = h3.get_resolution(next(iter(cells)))
        assert column == f"h3_index_res{res}"


def test_api_accepts_h3_and_rejects_unknown_strategies(api_client, user, scattered_places):
    api_client.force_authenticate(user=user)
    params = {"lat": CENTER[0], "lng": CENTER[1], "radius_m": 2000, "page_size": 100}
    gist = api_client.get(NEAR_URL, params)
    via_h3 = api_client.get(NEAR_URL, {**params, "strategy": "h3"})
    assert gist.status_code == via_h3.status_code == 200
    assert gist.json()["count"] == via_h3.json()["count"] > 0
    assert [r["id"] for r in gist.json()["results"]] == [r["id"] for r in via_h3.json()["results"]]

    bad = api_client.get(NEAR_URL, {**params, "strategy": "quadtree"})
    assert bad.status_code == 400
