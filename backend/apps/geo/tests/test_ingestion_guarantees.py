"""
Weather and air-quality ingestion guarantees (see INGESTION.md):

- an identical re-run writes nothing; an hour passing does not add a second row;
- two overlapping runs produce no extra rows;
- a response with missing locations or hours, or a request that still fails
  after retries, writes nothing (all-or-nothing per city);
- 429, 5xx and timeouts are retried over real HTTP;
- each cell keeps its own values; one city failing does not stop the others.
"""

import threading
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import h3
import pytest
import requests
from django.db import connections

from apps.common.http import retrying_session
from apps.common.testing import Reply
from apps.geo import services
from apps.geo.models import AirQualityData, WeatherData
from apps.geo.services import (
    AQ_VARIABLES,
    PartialResponseError,
    fetch_air_quality_for_city,
    fetch_weather_for_city,
)
from apps.geo.tasks import refresh_weather

START = datetime(2026, 10, 6, 0, 0, tzinfo=dt_timezone.utc)
HOURS = 48
TIMES = [(START + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(HOURS)]
NOW = START + timedelta(hours=12)  # 12 past hours, 36 forecast hours
CELLS = [h3.latlng_to_cell(18.94, 72.835, 7), h3.latlng_to_cell(19.10, 72.95, 7)]


def weather_location(index: int, hours: int = HOURS) -> dict:
    """One location's forecast; values differ per location so cells can be told apart."""
    return {
        "hourly": {
            "time": TIMES[:hours],
            "temperature_2m": [20.0 + index + i * 0.1 for i in range(hours)],
            "relative_humidity_2m": [60.0 + index for _ in range(hours)],
            "precipitation_probability": [float(i % 20) for i in range(hours)],
            "precipitation": [0.0] * hours,
            "weather_code": [index] * hours,
            "wind_speed_10m": [10.0 + index] * hours,
        }
    }


def aq_location(index: int, var: str) -> dict:
    base = 1108.0 if var == "carbon_monoxide" else 10.0 * (index + 1)  # live Mumbai CO was 1108
    return {"hourly": {"time": TIMES, var: [base + i for i in range(HOURS)]}}


def n_points(params: dict) -> int:
    return len(str(params["latitude"]).split(","))


def weather_session(locations=None) -> MagicMock:
    """Mock session answering like Open-Meteo: one entry per requested point."""

    def _get(url, params=None, timeout=None):
        resp = MagicMock()
        resp.json.return_value = locations if locations is not None else [
            weather_location(i) for i in range(n_points(params))
        ]
        return resp

    session = MagicMock()
    session.get.side_effect = _get
    return session


def aq_session(fail_var: str | None = None) -> MagicMock:
    def _get(url, params=None, timeout=None):
        var = params["hourly"]
        if var == fail_var:
            raise requests.HTTPError("500 Server Error")
        resp = MagicMock()
        resp.json.return_value = [aq_location(i, var) for i in range(n_points(params))]
        return resp

    session = MagicMock()
    session.get.side_effect = _get
    return session


@pytest.fixture
def two_cells():
    with patch("apps.geo.services.city_weather_cells", return_value=CELLS):
        yield


def run_in_threads(*targets) -> list:
    barrier = threading.Barrier(len(targets))
    outcomes: list = [None] * len(targets)

    def wrap(i, target):
        try:
            barrier.wait(timeout=30)
            outcomes[i] = target()
        except Exception as exc:
            outcomes[i] = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=wrap, args=(i, t)) for i, t in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    return outcomes


@pytest.mark.django_db
@pytest.mark.usefixtures("two_cells")
class TestWeather:
    def test_identical_rerun_writes_nothing(self):
        first = fetch_weather_for_city("Mumbai", now=NOW, session=weather_session())
        written_at = sorted(WeatherData.objects.values_list("id", "fetched_at"))
        second = fetch_weather_for_city("Mumbai", now=NOW, session=weather_session())

        assert (first["inserted"], first["updated"]) == (96, 0)
        assert (second["inserted"], second["updated"], second["unchanged"]) == (0, 0, 96)
        assert sorted(WeatherData.objects.values_list("id", "fetched_at")) == written_at

    def test_hour_passing_updates_the_row_instead_of_adding_one(self):
        """The old key included is_forecast, so a later run stored a second row per hour."""
        fetch_weather_for_city("Mumbai", now=NOW, session=weather_session())
        later = fetch_weather_for_city("Mumbai", now=NOW + timedelta(hours=3), session=weather_session())

        assert WeatherData.objects.count() == 96
        assert (later["inserted"], later["updated"]) == (0, 3 * len(CELLS))  # 3 hours flipped to observed
        hour = START + timedelta(hours=14)
        assert WeatherData.objects.get(h3_index=CELLS[0], timestamp=hour).is_forecast is False

    def test_each_cell_keeps_its_own_values(self):
        fetch_weather_for_city("Mumbai", now=NOW, session=weather_session())
        for index, cell in enumerate(CELLS):  # locations come back in request order
            assert set(WeatherData.objects.filter(h3_index=cell).values_list("weather_code", flat=True)) == {index}

    def test_missing_location_writes_nothing(self):
        with pytest.raises(PartialResponseError, match="1 location"):
            fetch_weather_for_city("Mumbai", now=NOW, session=weather_session([weather_location(0)]))
        assert WeatherData.objects.count() == 0

    def test_truncated_hourly_arrays_write_nothing(self):
        truncated = [weather_location(0), weather_location(1)]
        truncated[1]["hourly"]["temperature_2m"] = truncated[1]["hourly"]["temperature_2m"][:20]
        with pytest.raises(PartialResponseError, match="shorter than 48 hours"):
            fetch_weather_for_city("Mumbai", now=NOW, session=weather_session(truncated))
        assert WeatherData.objects.count() == 0

    def test_one_city_failing_does_not_stop_the_others(self, settings):
        settings.VIAGGIO_WEATHER_CITIES = ["Mumbai", "Pune", "Delhi"]
        called = []

        def fake_fetch(city):
            called.append(city)
            if city == "Pune":
                raise requests.ConnectionError("Open-Meteo unreachable")
            return {"rows": 1}

        with patch("apps.geo.tasks.fetch_weather_for_city", fake_fetch):
            with pytest.raises(RuntimeError, match="Pune"):
                refresh_weather()
        assert called == ["Mumbai", "Pune", "Delhi"]


@pytest.mark.django_db
@pytest.mark.usefixtures("two_cells")
class TestAirQuality:
    def test_each_cell_keeps_its_own_values(self):
        """Regression: every cell used to get the last location's values."""
        fetch_air_quality_for_city("Mumbai", now=NOW, session=aq_session())
        first_hour = {r.h3_index: r for r in AirQualityData.objects.filter(timestamp=START)}
        assert float(first_hour[CELLS[0]].pm10) == 10.0
        assert float(first_hour[CELLS[1]].pm10) == 20.0

    def test_values_above_999_are_stored(self):
        """Live Mumbai CO reached 1108 ug/m3; the old numeric(5,2) columns overflowed."""
        fetch_air_quality_for_city("Mumbai", now=NOW, session=aq_session())
        assert max(AirQualityData.objects.values_list("carbon_monoxide", flat=True)) == 1108 + HOURS - 1

    def test_identical_rerun_writes_nothing(self):
        fetch_air_quality_for_city("Mumbai", now=NOW, session=aq_session())
        second = fetch_air_quality_for_city("Mumbai", now=NOW, session=aq_session())
        assert (second["inserted"], second["updated"], second["unchanged"]) == (0, 0, 96)
        assert AirQualityData.objects.count() == 96

    def test_one_variable_failing_writes_nothing(self):
        with pytest.raises(requests.HTTPError):
            fetch_air_quality_for_city("Mumbai", now=NOW, session=aq_session(fail_var="ozone"))
        assert AirQualityData.objects.count() == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("two_cells")
class TestOverlappingRuns:
    def test_two_weather_runs_at_once(self):
        outcomes = run_in_threads(
            lambda: fetch_weather_for_city("Mumbai", now=NOW, session=weather_session()),
            lambda: fetch_weather_for_city("Mumbai", now=NOW, session=weather_session()),
        )
        assert all(isinstance(o, dict) for o in outcomes), outcomes
        assert WeatherData.objects.count() == 96
        assert sorted(o["inserted"] for o in outcomes) == [0, 96]

    def test_two_air_quality_runs_at_once(self):
        outcomes = run_in_threads(
            lambda: fetch_air_quality_for_city("Mumbai", now=NOW, session=aq_session()),
            lambda: fetch_air_quality_for_city("Mumbai", now=NOW, session=aq_session()),
        )
        assert all(isinstance(o, dict) for o in outcomes), outcomes
        assert AirQualityData.objects.count() == 96
        assert sorted(o["inserted"] for o in outcomes) == [0, 96]


def open_meteo_reply(request) -> Reply:
    """What Open-Meteo would answer for this request (one location per point)."""
    params = {k: v[0] for k, v in parse_qs(urlparse(request["path"]).query).items()}
    return Reply(200, [weather_location(i) for i in range(n_points(params))])


@pytest.mark.django_db
@pytest.mark.usefixtures("two_cells")
class TestOverRealHTTP:
    """Retries through the real requests/urllib3 stack against a scripted local server."""

    @pytest.fixture(autouse=True)
    def server(self, scripted_server, monkeypatch):
        monkeypatch.setattr(services, "OPEN_METEO_FORECAST_URL", scripted_server.url)
        monkeypatch.setattr(services, "HTTP_TIMEOUT_S", 0.5)
        self.server = scripted_server

    def fetch(self):
        return fetch_weather_for_city("Mumbai", now=NOW, session=retrying_session(backoff_factor=0))

    def test_rate_limited_then_ok(self):
        self.server.script(Reply(429, {"reason": "Too many requests"}, {"Retry-After": "0"}), open_meteo_reply)
        assert self.fetch()["inserted"] == 96
        assert len(self.server.requests) == 2

    def test_timeout_then_ok(self):
        self.server.script(Reply(200, [], delay_s=1.5), open_meteo_reply)
        assert self.fetch()["inserted"] == 96
        assert len(self.server.requests) == 2

    def test_server_error_on_every_attempt_writes_nothing(self):
        self.server.script(Reply(503, {"reason": "unavailable"}))
        with pytest.raises(requests.HTTPError, match="503"):
            self.fetch()
        assert len(self.server.requests) == 4  # first try + 3 retries
        assert WeatherData.objects.count() == 0
