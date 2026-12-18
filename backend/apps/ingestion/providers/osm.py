"""
OpenStreetMap places provider.

Live mode: one Overpass API request per 0.1-degree tile for named points of
interest (``nwr`` with ``out center``, so ways and relations come back as a
center point). A tile is tried 3 times; 429/5xx, timeouts, non-JSON bodies and
HTTP 200 bodies whose ``remark`` reports a runtime error (Overpass returns
those when a query times out server-side, with partial data) all count as a
failed attempt. A tile that fails 3 times is recorded and skipped, so one bad
tile does not lose the others; re-running the job fills it in.

Fixture mode (``--fixture``): a JSON file of Overpass-format elements, either
``{"elements": [...]}`` or a list. ``bench/osm_extract.py`` writes this format
from a Geofabrik ``.osm.pbf`` extract, which is how bulk loads should be done:
the public Overpass servers ask automated clients not to bulk-download.

Feature id = ``<type>/<id>``, e.g. ``node/123``: OSM ids are stable, so this is
the idempotency key (with provider ``OSM``) in PlaceSource.
"""

import json
import time
from pathlib import Path
from typing import Callable, Optional

import requests
from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.management.base import CommandError

from apps.common.http import USER_AGENT
from apps.ingestion.providers.base import PlaceProvider, Region, _tile_bbox
from apps.places.models import Place, PlaceSource

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
TILE_DEG = 0.1
QUERY_TIMEOUT_S = 120              # Overpass server-side limit
HTTP_TIMEOUT_S = QUERY_TIMEOUT_S + 30
RETRY_BACKOFFS_S = (5.0, 30.0)     # waits between the 3 attempts per tile
RETRY_STATUSES = {429, 500, 502, 503, 504}

# Tags that make a named OSM object a point of interest, in priority order.
POI_KEYS = ("amenity", "tourism", "shop", "leisure", "historic", "healthcare", "office", "craft")

CATEGORY_BY_TAG = {
    ("amenity", "restaurant"): "restaurant",
    ("amenity", "fast_food"): "restaurant",
    ("amenity", "food_court"): "restaurant",
    ("amenity", "cafe"): "cafe",
    ("amenity", "ice_cream"): "cafe",
    ("amenity", "bar"): "bar",
    ("amenity", "pub"): "bar",
    ("amenity", "biergarten"): "bar",
    ("amenity", "nightclub"): "bar",
    ("tourism", "hotel"): "hotel",
    ("tourism", "motel"): "hotel",
    ("tourism", "guest_house"): "hotel",
    ("tourism", "hostel"): "hotel",
    ("tourism", "apartment"): "hotel",
    ("tourism", "attraction"): "attraction",
    ("tourism", "museum"): "attraction",
    ("tourism", "gallery"): "attraction",
    ("tourism", "viewpoint"): "attraction",
    ("tourism", "zoo"): "attraction",
    ("tourism", "theme_park"): "attraction",
    ("tourism", "artwork"): "attraction",
    ("leisure", "park"): "attraction",
    ("leisure", "garden"): "attraction",
    ("leisure", "nature_reserve"): "attraction",
    ("amenity", "marketplace"): "shopping",
    ("amenity", "bank"): "services",
    ("amenity", "atm"): "services",
    ("amenity", "pharmacy"): "services",
    ("amenity", "clinic"): "services",
    ("amenity", "hospital"): "services",
    ("amenity", "doctors"): "services",
    ("amenity", "dentist"): "services",
    ("amenity", "fuel"): "services",
    ("amenity", "post_office"): "services",
    ("amenity", "police"): "services",
}
CATEGORY_BY_KEY = {"shop": "shopping", "historic": "attraction", "healthcare": "services", "office": "services"}
DEFAULT_CATEGORY = "other"
FOOD_CATEGORIES = {"restaurant", "cafe"}


def _field_max(name: str) -> int:
    return Place._meta.get_field(name).max_length


def _clip(value, field_name: str) -> str:
    """Trim a tag value to its column length (OSM values are unbounded)."""
    return str(value or "").strip()[: _field_max(field_name)]


def _first_value(value: str) -> str:
    """First entry of a ``;``-separated OSM multi-value tag."""
    return str(value or "").split(";")[0].strip()


def element_id(element: dict) -> str:
    return f"{element.get('type')}/{element.get('id')}"


def _primary_tag(tags: dict) -> tuple[str, str]:
    for key in POI_KEYS:
        if tags.get(key):
            return key, str(tags[key]).strip().lower()
    return "", ""


def map_category(tags: dict) -> tuple[str, str]:
    """Canonical category + subcategory (cuisine for food places, else the tag value)."""
    key, value = _primary_tag(tags)
    category = CATEGORY_BY_TAG.get((key, value)) or CATEGORY_BY_KEY.get(key) or DEFAULT_CATEGORY
    cuisine = _first_value(tags.get("cuisine", "")).lower()
    subcategory = cuisine if category in FOOD_CATEGORIES and cuisine else value
    return category, subcategory


def _point(element: dict) -> Optional[Point]:
    """Node coordinates, or the ``center`` Overpass adds to ways/relations."""
    source = element if "lat" in element else element.get("center") or {}
    try:
        lat, lng = float(source["lat"]), float(source["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (-180.0 <= lng <= 180.0 and -90.0 <= lat <= 90.0):
        return None
    return Point(lng, lat, srid=4326)


def build_query(tile: tuple[float, float, float, float]) -> str:
    west, south, east, north = tile
    bbox = f"{south},{west},{north},{east}"  # Overpass order: s,w,n,e
    parts = "".join(f'nwr["name"]["{key}"]({bbox});' for key in POI_KEYS)
    return f"[out:json][timeout:{QUERY_TIMEOUT_S}];({parts});out center tags;"


def _add_elements(out: dict[str, dict], elements) -> None:
    for element in elements or []:
        if isinstance(element, dict) and element.get("type") and element.get("id") is not None:
            out.setdefault(element_id(element), element)


def load_elements(path_str: str) -> dict[str, dict]:
    """Fixture mode: read Overpass-format elements from a JSON file."""
    path = Path(path_str)
    if not path.is_absolute() and not path.exists():
        candidate = settings.BASE_DIR / path_str
        if candidate.exists():
            path = candidate
    if not path.exists():
        raise CommandError(f"fixture not found: {path_str}")
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    elements = data.get("elements") if isinstance(data, dict) else data
    if not isinstance(elements, list):
        raise CommandError("OSM fixture must be {'elements': [...]} or a list of elements")
    out: dict[str, dict] = {}
    _add_elements(out, elements)
    return out


class OverpassError(Exception):
    """A tile attempt that returned no usable data."""

    def __init__(self, message: str, retry_after: Optional[str] = None):
        super().__init__(message)
        self.retry_after = retry_after


class OSMProvider(PlaceProvider):
    PROVIDER = PlaceSource.OSM

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT

    def _fetch_tile(self, tile) -> list:
        resp = self.session.post(OVERPASS_URL, data={"data": build_query(tile)}, timeout=HTTP_TIMEOUT_S)
        if resp.status_code in RETRY_STATUSES:
            raise OverpassError(f"HTTP {resp.status_code}", resp.headers.get("Retry-After"))
        resp.raise_for_status()
        try:
            body = resp.json()
        except ValueError:
            raise OverpassError("response is not JSON (Overpass error page)")
        remark = str(body.get("remark") or "")
        if "error" in remark.lower():
            # Server-side timeout or out-of-memory: the elements are incomplete.
            raise OverpassError(f"partial response: {remark[:200]}")
        return body.get("elements") or []

    def fetch(
        self,
        region: Region,
        log: Callable = print,
        on_error: Optional[Callable[[dict], None]] = None,
    ) -> tuple[dict[str, dict], int]:
        if region.fixture_path:
            return load_elements(region.fixture_path), 0
        if not region.bbox:
            raise CommandError("Region must specify either fixture_path or bbox")

        tiles = _tile_bbox(*region.bbox, tile_deg=TILE_DEG)
        log(f"fetching {len(tiles)} tile(s) from Overpass bbox={region.bbox} ...")
        features: dict[str, dict] = {}
        fetch_errors = 0
        for tile in tiles:
            for attempt in range(len(RETRY_BACKOFFS_S) + 1):
                try:
                    _add_elements(features, self._fetch_tile(tile))
                    break
                except (requests.RequestException, OverpassError) as exc:
                    if attempt < len(RETRY_BACKOFFS_S):
                        wait = RETRY_BACKOFFS_S[attempt]
                        retry_after = getattr(exc, "retry_after", None)
                        if retry_after and str(retry_after).isdigit():
                            wait = max(wait, float(retry_after))
                        time.sleep(wait)
                        continue
                    fetch_errors += 1
                    where = "tile {},{},{},{}".format(*tile)
                    log(f"  ! {where} failed after {attempt + 1} attempts: {exc}")
                    if on_error:
                        on_error({"where": where, "error": str(exc)})
        return features, fetch_errors

    def apply(self, place: Place, feature: dict, city_fallback: str) -> None:
        """Map OSM tags onto a Place, trimming values to the column sizes."""
        tags = feature.get("tags") or {}
        street = " ".join(
            part for part in (str(tags.get("addr:housenumber", "")).strip(), str(tags.get("addr:street", "")).strip())
            if part
        )
        website = _first_value(tags.get("website") or tags.get("contact:website") or "")
        hours = str(tags.get("opening_hours", "")).strip()

        place.name = _clip(tags.get("name"), "name")
        place.category, subcategory = map_category(tags)
        place.subcategory = _clip(subcategory, "subcategory")
        place.description = str(tags.get("description", "")).strip()
        place.address = str(tags.get("addr:full", "")).strip() or street
        place.city = _clip(tags.get("addr:city"), "city") or city_fallback
        place.region = _clip(tags.get("addr:state"), "region")
        place.country = _clip(tags.get("addr:country"), "country")
        place.phone = _clip(_first_value(tags.get("phone") or tags.get("contact:phone") or ""), "phone")
        place.website = website if website.startswith(("http://", "https://")) and len(website) <= _field_max("website") else ""
        place.opening_hours = {"osm": hours} if hours else {}
        place.location = _point(feature)
        place.is_active = True
