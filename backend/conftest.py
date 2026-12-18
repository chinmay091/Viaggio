"""Root pytest fixtures shared by all app test suites."""
import pytest
from rest_framework.test import APIClient

from apps.common.testing import ScriptedServer


@pytest.fixture
def api_client():
    """DRF API test client (CSRF not enforced, like Django's test client)."""
    return APIClient()


@pytest.fixture
def user(db):
    """A regular active user, built via factory-boy."""
    from apps.accounts.factories import UserFactory

    return UserFactory()


@pytest.fixture
def scripted_server():
    """A ScriptedServer on 127.0.0.1, shut down after the test."""
    server = ScriptedServer()
    yield server
    server.close()
