"""
HTTP session for calls to external data APIs (Open-Meteo, Overpass).

Retries connection errors, read timeouts, HTTP 429 and 5xx with exponential
backoff, and honours ``Retry-After``. When retries run out, the last response is
returned and the caller's ``raise_for_status()`` raises.
"""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

USER_AGENT = "viaggio-ingest/2.0"
RETRY_STATUSES = (429, 500, 502, 503, 504)


def retrying_session(retries: int = 3, backoff_factor: float = 2.0) -> requests.Session:
    """Session that retries GET and POST ``retries`` times (waits 2 s, 4 s, 8 s by default)."""
    retry = Retry(
        total=retries,
        connect=retries,
        read=retries,
        status=retries,
        backoff_factor=backoff_factor,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=frozenset({"GET", "POST"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session
