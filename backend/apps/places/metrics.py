"""Prometheus metrics for the nearby-places path, served at /metrics."""
from prometheus_client import Histogram

NEAR_SECONDS = Histogram(
    "places_near_seconds",
    "Server time for GET /api/v1/places/near/ (query, count, serialization)",
    ["strategy"],  # gist | h3
    buckets=(0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
