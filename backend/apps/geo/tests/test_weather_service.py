"""
Hermetic unit and integration tests for weather ingestion pipeline (P2-F4).
"""

from datetime import datetime, timedelta, timezone as dt_timezone
import json
from unittest.mock import MagicMock, patch
import pytest
import requests
from django.contrib.gis.geos import Point
from django.utils import timezone
import h3

from apps.geo.models import WeatherData
from apps.geo.services import (
    _map_weather_response,
    city_weather_cells,
    fetch_weather_for_city,
)
from apps.geo.tasks import refresh_weather
from apps.places.models import Place

FIXTURE_PATH = "apps/geo/fixtures/open_meteo_forecast_hourly.json"


@pytest.fixture
def sample_weather_payload():
    with open(FIXTURE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.mark.django_db
class TestWeatherCellDerivation:
    def test_city_weather_cells_derivation(self):
        """Active places in a city have their res8 H3 cells converted to distinct parent res7 cells."""
        # 18.94, 72.835
        p1 = Place.objects.create(
            name="Place 1",
            city="Mumbai",
            location=Point(72.835, 18.940, srid=4326),
            is_active=True,
        )
        p1.fill_derived_fields()
        p1.save()

        # Near location, might share or be adjacent
        p2 = Place.objects.create(
            name="Place 2",
            city="Mumbai",
            location=Point(72.836, 18.941, srid=4326),
            is_active=True,
        )
        p2.fill_derived_fields()
        p2.save()

        cells = city_weather_cells("Mumbai")
        assert len(cells) >= 1
        for cell in cells:
            assert h3.get_resolution(cell) == 7

    def test_city_weather_cells_ignores_inactive_and_blank(self):
        """Inactive places and places without res8 cells are ignored."""
        p_inactive = Place.objects.create(
            name="Inactive Place",
            city="Mumbai",
            location=Point(72.835, 18.940, srid=4326),
            is_active=False,
        )
        p_inactive.fill_derived_fields()
        p_inactive.save()

        p_other_city = Place.objects.create(
            name="Pune Place",
            city="Pune",
            location=Point(73.856, 18.520, srid=4326),
            is_active=True,
        )
        p_other_city.fill_derived_fields()
        p_other_city.save()

        assert city_weather_cells("Mumbai") == []

    def test_a_cached_boundary_picks_places_by_location_not_by_name(self):
        """With a boundary, untagged and differently spelled places count; tagged ones outside do not."""
        from django.contrib.gis.geos import MultiPolygon, Polygon

        from apps.geo.models import City

        City.objects.create(
            name="Mumbai",
            slug="mumbai",
            boundary=MultiPolygon(Polygon.from_bbox((72.80, 18.90, 72.90, 19.00)), srid=4326),
            source="bbox",
        )
        inside = []
        for name, city, lng, lat in (
            ("Untagged", "", 72.835, 18.940),
            ("Other spelling", "Bombay", 72.880, 18.990),
        ):
            p = Place.objects.create(name=name, city=city, location=Point(lng, lat, srid=4326), is_active=True)
            p.fill_derived_fields()
            p.save()
            inside.append(h3.cell_to_parent(p.h3_index_res8, 7))
        outside = Place.objects.create(
            name="Tagged but outside", city="Mumbai", location=Point(73.856, 18.520, srid=4326), is_active=True
        )
        outside.fill_derived_fields()
        outside.save()

        assert city_weather_cells("Mumbai") == sorted(set(inside))


class TestWeatherMapping:
    def test_weather_response_mapping(self, sample_weather_payload):
        """Recorded fixture correctly maps into WeatherData rows with is_forecast split at now."""
        # Fix now at a middle timestamp
        times = sample_weather_payload["hourly"]["time"]
        split_time = times[len(times) // 2]
        now = datetime.fromisoformat(split_time).replace(tzinfo=dt_timezone.utc)

        batch = [(18.94, 72.835, "87608b032ffffff")]
        rows = _map_weather_response(sample_weather_payload, batch, now)

        assert len(rows) > 0
        forecast_count = sum(1 for r in rows if r.is_forecast)
        observation_count = sum(1 for r in rows if not r.is_forecast)
        assert forecast_count > 0
        assert observation_count > 0

        first = rows[0]
        assert first.h3_index == "87608b032ffffff"
        assert first.temperature_c is not None
        assert first.weather_code is not None
        assert first.source == "open_meteo"

    def test_mapping_skips_null_metric_rows(self):
        """If any required metric is None/null, the row is dropped to avoid NULL metrics in DB."""
        payload = {
            "hourly": {
                "time": ["2026-10-06T00:00", "2026-10-06T01:00"],
                "temperature_2m": [25.0, None],  # second row has None
                "relative_humidity_2m": [60.0, 65.0],
                "precipitation_probability": [10.0, 20.0],
                "precipitation": [0.0, 0.0],
                "weather_code": [1, 2],
                "wind_speed_10m": [15.0, 12.0],
            }
        }
        batch = [(18.94, 72.835, "87608b032ffffff")]
        now = timezone.now()
        rows = _map_weather_response(payload, batch, now)

        assert len(rows) == 1
        assert float(rows[0].temperature_c) == 25.0

    def test_multi_point_vs_single_point_mapping(self):
        """Both single-point (dict) and multi-point (list of dicts) responses are parsed correctly."""
        single_payload = {
            "hourly": {
                "time": ["2026-10-06T00:00"],
                "temperature_2m": [28.5],
                "relative_humidity_2m": [70.0],
                "precipitation_probability": [0.0],
                "precipitation": [0.0],
                "weather_code": [0],
                "wind_speed_10m": [10.0],
            }
        }
        multi_payload = [
            single_payload,
            {
                "hourly": {
                    "time": ["2026-10-06T00:00"],
                    "temperature_2m": [29.1],
                    "relative_humidity_2m": [68.0],
                    "precipitation_probability": [0.0],
                    "precipitation": [0.0],
                    "weather_code": [0],
                    "wind_speed_10m": [11.0],
                }
            },
        ]
        now = timezone.now()
        batch = [(18.94, 72.83, "cell_1"), (18.95, 72.84, "cell_2")]

        rows_single = _map_weather_response(single_payload, [batch[0]], now)
        assert len(rows_single) == 1
        assert rows_single[0].h3_index == "cell_1"

        rows_multi = _map_weather_response(multi_payload, batch, now)
        assert len(rows_multi) == 2
        assert rows_multi[0].h3_index == "cell_1"
        assert rows_multi[1].h3_index == "cell_2"


@pytest.mark.django_db
class TestWeatherServiceExecution:
    @pytest.fixture(autouse=True)
    def setup_places(self):
        p = Place.objects.create(
            name="Gateway of India",
            city="Mumbai",
            location=Point(72.8347, 18.9220, srid=4326),
            is_active=True,
        )
        p.fill_derived_fields()
        p.save()

    def test_upsert_idempotency(self, sample_weather_payload):
        """Running fetch_weather twice with the same response creates rows first time, updates on second."""
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = sample_weather_payload
        mock_session.get.return_value = mock_resp

        # Pin `now` at the middle of the recorded fixture so the retention
        # prune (now - 14d) stays inside the fixture window regardless of when
        # the suite runs (the service prunes rows older than 14 days from `now`).
        times = sample_weather_payload["hourly"]["time"]
        now = datetime.fromisoformat(times[len(times) // 2]).replace(tzinfo=dt_timezone.utc)
        res1 = fetch_weather_for_city("Mumbai", hours_ahead=48, now=now, session=mock_session)
        assert res1["cells"] >= 1
        initial_count = WeatherData.objects.count()
        assert initial_count > 0

        # Second run with same data
        res2 = fetch_weather_for_city("Mumbai", hours_ahead=48, now=now, session=mock_session)
        second_count = WeatherData.objects.count()
        assert second_count == initial_count

    def test_retention_pruning(self, sample_weather_payload):
        """Pruning deletes WeatherData rows older than 14 days and preserves newer ones."""
        now = timezone.now()
        cell = city_weather_cells("Mumbai")[0]

        # Seed an old row (15 days ago) and a recent row (1 day ago)
        old_time = now - timedelta(days=15)
        recent_time = now - timedelta(days=1)

        WeatherData.objects.create(
            h3_index=cell,
            timestamp=old_time,
            temperature_c=25.0,
            humidity_pct=50.0,
            precipitation_probability=0.0,
            precipitation_mm=0.0,
            wind_speed_kmh=10.0,
            weather_code=0,
            is_forecast=False,
            source="open_meteo",
        )
        WeatherData.objects.create(
            h3_index=cell,
            timestamp=recent_time,
            temperature_c=26.0,
            humidity_pct=55.0,
            precipitation_probability=0.0,
            precipitation_mm=0.0,
            wind_speed_kmh=12.0,
            weather_code=0,
            is_forecast=False,
            source="open_meteo",
        )

        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = sample_weather_payload
        mock_session.get.return_value = mock_resp

        res = fetch_weather_for_city("Mumbai", hours_ahead=48, now=now, session=mock_session)
        assert res["pruned"] >= 1
        assert not WeatherData.objects.filter(timestamp=old_time).exists()
        assert WeatherData.objects.filter(timestamp=recent_time).exists()

    def test_batching_multiple_cells(self):
        """When cells exceed 500, requests are batched into multiple HTTP calls."""
        # Mock city_weather_cells to return 600 cells
        fake_cells = [f"87608b032ffffff_{i}" for i in range(600)]

        empty_location = {
            "hourly": {
                "time": [],
                "temperature_2m": [],
                "relative_humidity_2m": [],
                "precipitation_probability": [],
                "precipitation": [],
                "weather_code": [],
                "wind_speed_10m": [],
            }
        }

        def _get(url, params=None, timeout=None):
            resp = MagicMock()
            resp.json.return_value = [empty_location] * len(params["latitude"].split(","))
            return resp

        mock_session = MagicMock()
        mock_session.get.side_effect = _get

        with patch("apps.geo.services.city_weather_cells", return_value=fake_cells):
            with patch("h3.cell_to_latlng", return_value=(18.94, 72.83)):
                res = fetch_weather_for_city("Mumbai", hours_ahead=24, session=mock_session)

        assert mock_session.get.call_count == 2
        assert res["cells"] == 600

    def test_refresh_weather_task_wrapper(self, sample_weather_payload):
        """refresh_weather shared_task executes for WEATHER_CITIES and returns summary."""
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = sample_weather_payload
        mock_session.get.return_value = mock_resp

        with patch("requests.Session", return_value=mock_session):
            summaries = refresh_weather()

        assert "Mumbai" in summaries
        assert summaries["Mumbai"]["cells"] >= 1

    def test_timeout_raises_and_no_corruption(self):
        """Network failure / timeout raises RequestException without creating corrupted rows."""
        mock_session = MagicMock()
        mock_session.get.side_effect = requests.RequestException("Open-Meteo down")

        with pytest.raises(requests.RequestException):
            fetch_weather_for_city("Mumbai", hours_ahead=24, session=mock_session)


def _hours_48_payload() -> dict:
    """Deterministic 48-hour Open-Meteo-style payload; every metric present."""
    base = datetime(2026, 10, 6, 0, 0, tzinfo=dt_timezone.utc)
    return {
        "hourly": {
            "time": [
                (base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(48)
            ],
            "temperature_2m": [25.0 + (i % 10) * 0.5 for i in range(48)],
            "relative_humidity_2m": [60.0 + (i % 5) for i in range(48)],
            "precipitation_probability": [float(i % 20) for i in range(48)],
            "precipitation": [0.0 for _ in range(48)],
            "weather_code": [i % 4 for i in range(48)],
            "wind_speed_10m": [10.0 + (i % 8) for i in range(48)],
        }
    }


def _two_res7_cells() -> list[str]:
    cells = [h3.latlng_to_cell(18.94, 72.835, 7), h3.latlng_to_cell(19.10, 72.95, 7)]
    assert len(set(cells)) == 2
    return cells


@pytest.mark.django_db
class TestWeatherVolumeAndBoundary:
    """P2-F7 hardening: 48h backfill volume = cells x 48 rows, exact retention
    boundary (now - 14d survives, now - 14d - 1h pruned)."""

    def test_backfill_volume_is_cells_times_48(self):
        cells = _two_res7_cells()
        mock_session = MagicMock()
        mock_resp = MagicMock()
        # Multi-point API returns one response per requested point (list).
        mock_resp.json.return_value = [_hours_48_payload(), _hours_48_payload()]
        mock_session.get.return_value = mock_resp

        now = datetime(2026, 10, 6, 12, 0, tzinfo=dt_timezone.utc)
        with patch("apps.geo.services.city_weather_cells", return_value=cells):
            res = fetch_weather_for_city("Mumbai", hours_ahead=48, now=now, session=mock_session)

        assert res["cells"] == 2
        assert res["rows"] == 96
        assert WeatherData.objects.count() == 96
        for cell in cells:
            assert WeatherData.objects.filter(h3_index=cell).count() == 48

        # is_forecast splits strictly after `now` per cell: hours 13..47 forecast.
        # 2 cells x (35 forecast + 13 observation).
        assert WeatherData.objects.filter(is_forecast=True).count() == 70
        assert WeatherData.objects.filter(is_forecast=False).count() == 26

    def test_idempotent_second_run_adds_zero(self):
        cells = _two_res7_cells()
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = [_hours_48_payload(), _hours_48_payload()]
        mock_session.get.return_value = mock_resp

        now = datetime(2026, 10, 6, 12, 0, tzinfo=dt_timezone.utc)
        with patch("apps.geo.services.city_weather_cells", return_value=cells):
            first = fetch_weather_for_city("Mumbai", hours_ahead=48, now=now, session=mock_session)
            second = fetch_weather_for_city("Mumbai", hours_ahead=48, now=now, session=mock_session)

        assert first["rows"] == second["rows"] == 96
        assert WeatherData.objects.count() == 96  # no duplicates on re-run

    def test_retention_boundary_exactly_14d_survives(self):
        cell = _two_res7_cells()[0]
        now = timezone.now()
        boundary_time = now - timedelta(days=14)           # == cutoff: strict < keeps it
        just_old = now - timedelta(days=14) - timedelta(hours=1)  # pruned

        for ts, temp in ((boundary_time, 20.0), (just_old, 19.0)):
            WeatherData.objects.create(
                h3_index=cell,
                timestamp=ts,
                temperature_c=temp,
                humidity_pct=50.0,
                precipitation_probability=0.0,
                precipitation_mm=0.0,
                wind_speed_kmh=5.0,
                weather_code=0,
                is_forecast=False,
                source="open_meteo",
            )

        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "hourly": {
                "time": [],
                "temperature_2m": [],
                "relative_humidity_2m": [],
                "precipitation_probability": [],
                "precipitation": [],
                "weather_code": [],
                "wind_speed_10m": [],
            }
        }
        mock_session.get.return_value = mock_resp

        with patch("apps.geo.services.city_weather_cells", return_value=[cell]):
            res = fetch_weather_for_city("Mumbai", hours_ahead=48, now=now, session=mock_session)

        assert res["rows"] == 0
        assert res["pruned"] == 1
        assert WeatherData.objects.filter(timestamp=boundary_time).exists()
        assert not WeatherData.objects.filter(timestamp=just_old).exists()
