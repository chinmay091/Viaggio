"""Connection-level Postgres settings the app relies on."""

import pytest
from django.db import connection

pytestmark = pytest.mark.django_db


def test_jit_is_off_for_app_connections():
    """JIT added 13-19 ms per large near/ query and helped none (BENCHMARKS.md, section 4)."""
    with connection.cursor() as cur:
        cur.execute("SHOW jit")
        assert cur.fetchone()[0] == "off"
