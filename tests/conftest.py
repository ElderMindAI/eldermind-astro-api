"""Shared fixtures.

The service runs entirely in-process here: no Redis, no network. Geocoding is
the one exception and the tests that would touch it are skipped rather than
allowed to hit Nominatim from CI.
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.auth import get_store, reset_store
from app.cache import reset_cache
from app.concurrency import reset_semaphore
from app.config import Settings, get_settings
from app.main import create_app
from app.oauth import reset_provider
from app.subscriptions import reset_subscription_store

#: The development key, seeded automatically outside production.
DEV_KEY = "sk_test_development"
AUTH = {"Authorization": f"Bearer {DEV_KEY}"}

#: Reference date pinned so every assertion is stable regardless of when the
#: suite runs — the point of bloker B1, exercised here as a client would.
REFERENCE_DATE = "2026-07-31"

SUBJECT = {
    "birth_date": "1993-09-01",
    "birth_time": "14:30",
    "latitude": 52.2297,
    "longitude": 21.0122,
    "timezone": "Europe/Warsaw",
    "gender": "male",
    "full_name": "Marcin Jan Kowalski",
    "reference_date": REFERENCE_DATE,
}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    # Run against an empty configuration, never a developer's file. `Settings`
    # reads `.env.local`, which on a machine that also runs the service locally
    # holds real Supabase and Resend credentials — picking those up turns the
    # whole suite into an integration test against production data, minting keys
    # in the live table and failing on a network hiccup. The suite passed
    # without this only because nobody had created that file yet, and depending
    # on the absence of a file is luck, not isolation.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in [key for key in os.environ if key.startswith("ELDERMIND_")]:
        monkeypatch.delenv(name, raising=False)

    get_settings.cache_clear()
    reset_cache()
    reset_semaphore()
    reset_store()
    reset_provider()
    reset_subscription_store()
    yield
    reset_cache()
    reset_semaphore()
    reset_store()
    reset_provider()
    reset_subscription_store()


@pytest.fixture
def client() -> TestClient:
    """Authenticated client — what almost every test wants."""
    with TestClient(create_app()) as test_client:
        test_client.headers.update(AUTH)
        yield test_client


@pytest.fixture
def anonymous_client() -> TestClient:
    """No Authorization header, for testing the auth boundary itself."""
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def store():
    """The key store, already seeded with the development key."""
    return get_store()


#: The operator credential the `/admin/*` routes expect. Lives here rather than
#: in one test module because two of them now drive those routes: the console
#: tests, and the commerce tests covering the customer's own key operations.
ADMIN_KEY = "adm_test_secret"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}


@pytest.fixture
def admin_client(monkeypatch) -> TestClient:
    """A client holding the operator key.

    The settings cache is cleared on both sides: the key is read once at
    startup, so setting the variable without clearing would have no effect, and
    leaving it set would hand the credential to every test that ran afterwards.
    """
    monkeypatch.setenv("ELDERMIND_ADMIN_API_KEY", ADMIN_KEY)
    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        yield test_client
    get_settings.cache_clear()
