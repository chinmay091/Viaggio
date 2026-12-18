"""
Celery tasks for geo domain: weather and air-quality refresh (P2-F4, P2-F5).
"""

import logging

from celery import shared_task
from django.conf import settings

from apps.geo.services import fetch_air_quality_for_city, fetch_weather_for_city

logger = logging.getLogger(__name__)


def weather_cities() -> list[str]:
    """
    Cities for the periodic refresh jobs, from ``VIAGGIO_WEATHER_CITIES``
    (comma-separated env, default "Mumbai" — P3-F7, P3-D9). Read at call time
    so env changes and test overrides take effect without importing a constant.
    """
    return list(settings.VIAGGIO_WEATHER_CITIES)


def _refresh_each_city(fetch) -> dict:
    """
    Run ``fetch`` for every configured city. One city failing (after the HTTP
    retries) does not stop the others; the task still fails at the end so the
    failure is visible. Each city's write is all-or-nothing (see services).
    """
    name = getattr(fetch, "__name__", "refresh")
    summaries, failures = {}, {}
    for city in weather_cities():
        try:
            summaries[city] = fetch(city)
        except Exception as exc:
            logger.exception("%s failed for %s", name, city)
            failures[city] = f"{type(exc).__name__}: {exc}"
    if failures:
        raise RuntimeError(f"{name} failed for {failures}; succeeded for {sorted(summaries)}")
    return summaries


@shared_task(name="geo.refresh_weather")
def refresh_weather():
    """
    Periodic task to refresh weather forecast data for active cities.
    Triggered hourly at minute :05 via Celery Beat.
    """
    return _refresh_each_city(fetch_weather_for_city)


@shared_task(name="geo.refresh_air_quality")
def refresh_air_quality():
    """
    Periodic task to refresh hourly air-quality data for active cities.
    Triggered every 6 hours via Celery Beat.
    """
    return _refresh_each_city(fetch_air_quality_for_city)
