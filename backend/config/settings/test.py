"""
Test settings.

Fast, hermetic configuration for the automated test suite:
- MD5 password hashing (no PBKDF2 latency)
- LocMem cache (no Redis needed)
- Celery runs eager (synchronously)

Database:
- The real PostGIS engine inherited from base. Django creates and drops a
  throwaway ``test_<NAME>`` database, so spatial queries are tested against
  real PostGIS. Requires the PostGIS service from docker-compose (or CI).
"""
from .base import *

DEBUG = False
SECRET_KEY = "test-secret-key-viaggio-not-for-production"

# Fast hashing for tests
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

# In-memory cache for tests (the health endpoint's "redis" check reports
# healthy via LocMem — no Redis service needed)
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "test-cache",
    }
}


# Celery tasks executed synchronously in tests
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

# --- Test database --------------------------------------------------------
# PostGIS test DB: Django prefixes NAME with ``test_`` and drops it when
# the suite finishes. Override the base name if the environment demands it.
DATABASES["default"]["NAME"] = os.environ.get("TEST_DB_NAME", "viaggio")
