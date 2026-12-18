"""
Overture Maps data provider (P2-F2).

Fixture mode only. Overture publishes its data as GeoParquet files on S3 and
Azure; there is no HTTP API to query by bbox (the ``api.overturemaps.org``
endpoint this provider used to call does not exist). Live place data comes
from the OSM provider (``apps.ingestion.providers.osm``). This provider still
maps Overture-shaped GeoJSON (``--fixture``) through the shared upsert.
"""

import json
from pathlib import Path
from typing import Callable, Optional

from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.management.base import CommandError

from apps.ingestion.providers.base import (  # noqa: F401  (re-exported for callers)
    PlaceProvider,
    Region,
    _bbox_from_center,
    _tile_bbox,
    resolve_bbox,
)
from apps.places.models import Place, PlaceSource

BATCH_SIZE = 500             # bulk_create / bulk_update batch size
NO_LIVE_API = (
    "Overture Maps has no HTTP API (it publishes GeoParquet files), so only "
    "--fixture works for this provider. Use --provider osm for live data."
)

# Overture label -> canonical Place.category (Phase-1 plan F5 table).
CATEGORY_MAP = {
    "restaurant": "restaurant",
    "cafe": "cafe",
    "bar": "bar",
    "pub": "bar",
    "hotel": "hotel",
    "motel": "hotel",
    "lodging": "hotel",
    "museum": "attraction",
    "gallery": "attraction",
    "monument": "attraction",
    "park": "attraction",
    "zoo": "attraction",
    "shop": "shopping",
    "supermarket": "shopping",
    "mall": "shopping",
    "market": "shopping",
    "bank": "services",
    "pharmacy": "services",
    "clinic": "services",
    "transit_station": "services",
    "fuel": "services",
}
DEFAULT_CATEGORY = "other"


def _labels(props: dict) -> list[str]:
    """Overture labels: finer ``subcategory`` first, then top-level ``category``."""
    out = []
    for key in ("subcategory", "category"):
        value = props.get(key) or []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple)):
            continue
        for item in value:
            label = str(item or "").strip().lower()
            if label and label not in out:
                out.append(label)
    return out


def _map_category(labels: list[str]) -> tuple[str, str]:
    """Canonical category + Overture label to preserve as ``subcategory``."""
    for label in labels:
        if label in CATEGORY_MAP:
            return CATEGORY_MAP[label], label
    return DEFAULT_CATEGORY, (labels[0] if labels else "")


def _first_str(value) -> str:
    """First non-empty string from a plain string or a list of strings."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return ""


def _point_from_geometry(geometry: Optional[dict]) -> Optional[Point]:
    """WGS84 geography Point from a GeoJSON Point geometry, else None."""
    if not isinstance(geometry, dict) or geometry.get("type") != "Point":
        return None
    coords = geometry.get("coordinates")
    if not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return None
    try:
        lng, lat = float(coords[0]), float(coords[1])
    except (TypeError, ValueError):
        return None
    if not (-180.0 <= lng <= 180.0 and -90.0 <= lat <= 90.0):
        return None
    return Point(lng, lat, srid=4326)


def _load_fixture(path_str: str) -> dict[str, dict]:
    """Offline mode: read an Overture-style GeoJSON file (FeatureCollection or list)."""
    path = Path(path_str)
    if not path.is_absolute() and not path.exists():
        candidate = settings.BASE_DIR / path_str
        if candidate.exists():
            path = candidate
    if not path.exists():
        raise CommandError(f"fixture not found: {path_str}")
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        features = data.get("features") or []
    elif isinstance(data, list):
        features = data
    else:
        raise CommandError("fixture must be a GeoJSON FeatureCollection or a list of features")
    out = {}
    for feature in features:
        if isinstance(feature, dict) and feature.get("id") and feature["id"] not in out:
            out[feature["id"]] = feature
    return out


class OvertureProvider(PlaceProvider):
    PROVIDER = PlaceSource.OVERTURE
    BATCH_SIZE = BATCH_SIZE

    def fetch(
        self,
        region: Region,
        log: Callable = print,
        on_error: Optional[Callable[[dict], None]] = None,
    ) -> tuple[dict[str, dict], int]:
        """Load features from an Overture-style GeoJSON fixture (the only mode)."""
        if not region.fixture_path:
            raise CommandError(NO_LIVE_API)
        # Fixture load failures (missing file, bad shape) raise CommandError /
        # ValueError -> structural job failure in the task, not silent empty runs.
        return _load_fixture(region.fixture_path), 0

    def apply(self, place: Place, feature: dict, city_fallback: str) -> None:
        """Map Overture properties onto a Place instance."""
        props = feature.get("properties") or {}
        address = props.get("address") if isinstance(props, dict) else {}
        point = _point_from_geometry(feature.get("geometry"))

        place.name = _first_str(props.get("name"))
        place.address = _first_str(address.get("street")) if isinstance(address, dict) else ""
        place.city = _first_str(props.get("locality")) or city_fallback
        place.region = _first_str(props.get("region"))
        place.country = _first_str(props.get("country"))
        place.phone = _first_str(props.get("phone"))
        place.website = _first_str(props.get("website"))
        hours = props.get("opening_hours")
        place.opening_hours = hours if isinstance(hours, dict) else {}
        place.description = _first_str(props.get("description"))
        place.location = point
        place.category, place.subcategory = _map_category(_labels(props))
        place.is_active = True
