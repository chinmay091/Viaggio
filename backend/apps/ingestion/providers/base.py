"""
Base provider abstractions for Viaggio ingestion framework (P2-F2).
"""

import hashlib
import math
import zlib
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Optional

from django.core.management.base import CommandError
from django.db import connection, transaction
from django.utils import timezone
from django.utils.text import slugify

from apps.places.models import Place, PlaceSource

TILE_DEG = 0.05              # default grid cell size for bbox tiling
M_PER_DEG_LAT = 111_320.0    # planar approx: meters per degree latitude
SLUG_MAX_LENGTH = Place._meta.get_field("slug").max_length


@dataclass(frozen=True)
class Region:
    bbox: tuple | None = None        # (west, south, east, north)
    city: str = ""                   # fallback city name
    fixture_path: str | None = None  # offline mode
    limit: int | None = None


@dataclass
class UpsertResult:
    created: int = 0
    updated: int = 0
    unchanged: int = 0               # matched an existing source with identical data: no write
    skipped: int = 0
    fetch_errors: int = 0
    errors: list = field(default_factory=list)  # bounded to last 100 entries (P2-D5)


# --- Region helpers (shared by every provider, the job task and the commands) ---

def _bbox_from_center(lat: float, lng: float, radius_km: float) -> tuple[float, float, float, float]:
    """(west, south, east, north) around a center for a radius, planar approx."""
    radius_m = radius_km * 1000.0
    dlat = radius_m / M_PER_DEG_LAT
    dlng = radius_m / (M_PER_DEG_LAT * max(math.cos(math.radians(lat)), 0.01))
    return (round(lng - dlng, 6), round(lat - dlat, 6),
            round(lng + dlng, 6), round(lat + dlat, 6))


def _tile_bbox(
    west: float, south: float, east: float, north: float, tile_deg: float = TILE_DEG,
) -> list[tuple[float, float, float, float]]:
    """Split a bbox into ``tile_deg`` grid cells (one provider request each)."""
    cells = []
    eps = 1e-9  # guard against float drift (e.g. 72.80 + 0.05 + 0.05 < 72.90)
    lon = west
    while lon < east - eps:
        cell_east = min(lon + tile_deg, east)
        lat = south
        while lat < north - eps:
            cell_north = min(lat + tile_deg, north)
            cells.append((round(lon, 6), round(lat, 6),
                          round(cell_east, 6), round(cell_north, 6)))
            lat = cell_north
        lon = cell_east
    return cells


def resolve_bbox(
    bbox_str: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    radius_km: Optional[float] = None,
) -> tuple[float, float, float, float]:
    """Shared validator / resolver for bbox and center+radius coordinates."""
    if bbox_str:
        try:
            west, south, east, north = (float(part) for part in bbox_str.split(","))
        except ValueError:
            raise CommandError("--bbox must be west,south,east,north")
        if not (west < east and south < north):
            raise CommandError("--bbox must satisfy west<east and south<north")
        if not (-180.0 <= west <= 180.0 and -180.0 <= east <= 180.0
                and -90.0 <= south <= 90.0 and -90.0 <= north <= 90.0):
            raise CommandError("--bbox values out of WGS84 range")
        return (west, south, east, north)
    if lat is not None and lng is not None and radius_km is not None:
        return _bbox_from_center(lat, lng, radius_km)
    raise CommandError("provide --fixture, or --bbox, or --lat+--lng+--radius-km")


# --- Write-path helpers -------------------------------------------------------

@contextmanager
def provider_lock(provider: str):
    """
    Postgres session advisory lock, one per provider. Two overlapping runs of
    the same provider (any regions: they can share features) queue up here
    instead of both deciding that a feature is new. The lock is released on
    exit, or by Postgres when the connection dies with the worker.
    """
    key = zlib.crc32(f"ingestion:{provider}".encode())
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [key])
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


def ingest_slug(name: str, provider: str, provider_id: str) -> str:
    """
    Slug for an ingested place: name prefix + hash of (provider, provider_id).
    Deterministic, so a retried batch gets the same slug; unique without a
    query per row; never longer than the slug column.
    """
    digest = hashlib.sha1(f"{provider}:{provider_id}".encode()).hexdigest()[:10]
    prefix = slugify(name, allow_unicode=True)[: SLUG_MAX_LENGTH - len(digest) - 1].strip("-")
    return f"{prefix or 'place'}-{digest}"


class PlaceProvider(ABC):
    PROVIDER: str = ""               # PlaceSource.* value
    BATCH_SIZE: int = 500
    UPDATE_FIELDS: list[str] = [
        "name", "normalized_name", "slug", "category", "subcategory",
        "description", "address", "city", "region", "country",
        "phone", "website", "opening_hours", "location",
        "h3_index_res8", "h3_index_res9", "is_active",
    ]

    @abstractmethod
    def fetch(
        self,
        region: Region,
        log: Callable = print,
        on_error: Optional[Callable[[dict], None]] = None,
    ) -> tuple[dict | list, int]:
        """
        Fetch features for a region. Returns (features, fetch_error_count).
        ``on_error``, when provided, receives one dict per isolated fetch failure:
        ``{"where": "<tile bbox or 'fixture'>", "error": "<message>"}`` so callers
        (e.g. the job task) can record them in the job's error_log.
        """
        pass

    @abstractmethod
    def apply(self, place: Place, feature: dict, city_fallback: str) -> None:
        """Map feature properties and geometry onto a Place instance."""
        pass

    def _record_error(
        self,
        result: UpsertResult,
        entry: dict,
        on_error: Optional[Callable[[dict], None]] = None,
    ) -> None:
        result.errors.append(entry)
        if len(result.errors) > 100:
            result.errors = result.errors[-100:]
        if on_error:
            on_error(entry)

    def upsert(
        self,
        region: Region,
        features: dict | list,
        log: Callable = print,
        progress_cb: Optional[Callable[[int, int, int, int], None]] = None,
        on_error: Optional[Callable[[dict], None]] = None,
    ) -> UpsertResult:
        """
        Idempotent upsert keyed on PlaceSource(provider, provider_id), which is
        unique in the database (``uniq_place_source_provider_id``):

        - new id -> Place + PlaceSource; changed data -> UPDATE_FIELDS +
          provider_data; identical data -> no write (``unchanged``).
        - Runs of one provider are serialised by ``provider_lock``.
        - Each batch of BATCH_SIZE features commits in one transaction, so a
          crash leaves whole batches only: never a Place without its source.
        - Enrichment fields (rating, photos, ...) are never overwritten.

        ``progress_cb(created, updated, skipped, unchanged)`` runs after each batch.
        """
        now = timezone.now()
        result = UpsertResult()

        if isinstance(features, dict):
            feature_items = list(features.items())
        elif isinstance(features, list):
            feature_items = [
                (f.get("id") if isinstance(f, dict) else None, f)
                for f in features
            ]
        else:
            feature_items = []

        seen: set[str] = set()
        accepted = 0
        limit_reached = False

        with provider_lock(self.PROVIDER):
            for start in range(0, len(feature_items), self.BATCH_SIZE):
                batch: list[tuple[str, dict, Place]] = []
                skipped = 0
                for fid, feature in feature_items[start:start + self.BATCH_SIZE]:
                    if region.limit is not None and accepted >= region.limit:
                        limit_reached = True
                        break
                    if not isinstance(feature, dict) or not fid:
                        skipped += 1
                        self._record_error(
                            result,
                            {"where": "upsert", "error": f"Missing or invalid feature ID: {fid}"},
                            on_error,
                        )
                        continue
                    fid = str(fid)
                    if fid in seen:
                        skipped += 1
                        self._record_error(
                            result, {"where": "upsert", "error": f"Duplicate feature id={fid}"}, on_error
                        )
                        continue

                    # Build a candidate Place to validate geometry and name
                    candidate = Place()
                    self.apply(candidate, feature, region.city)
                    if not candidate.name or candidate.location is None:
                        skipped += 1
                        self._record_error(
                            result,
                            {"where": "upsert", "error": f"Malformed feature geometry or name for id={fid}"},
                            on_error,
                        )
                        continue

                    seen.add(fid)
                    accepted += 1
                    batch.append((fid, feature, candidate))

                created, updated, unchanged = self._write_batch(batch, region, now)
                result.created += created
                result.updated += updated
                result.unchanged += unchanged
                result.skipped += skipped
                if progress_cb and (created or updated or skipped or unchanged):
                    progress_cb(created, updated, skipped, unchanged)
                if limit_reached:
                    break

        log(f"fetched:  {len(feature_items)}")
        log(f"created:  {result.created}")
        log(f"updated:  {result.updated}")
        log(f"unchanged: {result.unchanged}")
        log(f"skipped:  {result.skipped}")
        return result

    def _snapshot(self, place: Place) -> dict:
        return {name: getattr(place, name) for name in self.UPDATE_FIELDS}

    def _write_batch(self, batch, region: Region, now) -> tuple[int, int, int]:
        """Write one batch in one transaction; returns (created, updated, unchanged)."""
        if not batch:
            return 0, 0, 0
        existing = {
            source.provider_id: source
            for source in PlaceSource.objects.filter(
                provider=self.PROVIDER, provider_id__in=[fid for fid, _, _ in batch]
            ).select_related("place")
        }

        new_places, new_sources = [], []
        changed_places, changed_sources = [], []
        unchanged = 0
        for fid, feature, candidate in batch:
            source = existing.get(fid)
            if source is None:
                candidate.slug = ingest_slug(candidate.name, self.PROVIDER, fid)
                candidate.fill_derived_fields()  # bulk_create bypasses save()
                new_places.append(candidate)
                new_sources.append(
                    PlaceSource(
                        place=candidate,
                        provider=self.PROVIDER,
                        provider_id=fid,
                        provider_data=feature,
                        confidence=1.00,
                        last_synced_at=now,
                    )
                )
                continue

            place = source.place
            before = self._snapshot(place)
            self.apply(place, feature, region.city)
            place.fill_derived_fields()  # keep h3 cells in sync on location change
            if self._snapshot(place) == before and source.provider_data == feature:
                unchanged += 1
                continue
            changed_places.append(place)
            source.provider_data = feature
            source.last_synced_at = now
            changed_sources.append(source)

        with transaction.atomic():
            if new_places:
                Place.objects.bulk_create(new_places)
                PlaceSource.objects.bulk_create(new_sources)
            if changed_places:
                Place.objects.bulk_update(changed_places, self.UPDATE_FIELDS)
                PlaceSource.objects.bulk_update(changed_sources, ["provider_data", "last_synced_at"])
        return len(new_places), len(changed_places), unchanged
