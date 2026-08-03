"""Tests for the administrative endpoints behind the Next.js panels.

Two properties matter here and the rest is plumbing:

1. **A customer key must never reach these endpoints.** However generous a plan
   is, it must not let its holder mint or revoke anyone's keys.
2. **An account can only ever touch its own keys.** The panel supplies the
   account id after verifying a session; this layer refuses to take its word for
   which key that account owns.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.auth import get_store
from app.config import get_settings
from app.main import create_app

from tests.conftest import AUTH

ADMIN_KEY = "adm_test_secret"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}


@pytest.fixture
def admin_client(monkeypatch) -> TestClient:
    monkeypatch.setenv("ELDERMIND_ADMIN_API_KEY", ADMIN_KEY)
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        yield client
    get_settings.cache_clear()


# --- The auth boundary -----------------------------------------------------


def test_customer_key_cannot_reach_admin_endpoints(admin_client: TestClient) -> None:
    """The development key is `all_access`. That must still not be enough."""
    response = admin_client.get("/admin/keys", params={"user_id": "u1"}, headers=AUTH)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_API_KEY"


def test_no_credential_is_rejected(admin_client: TestClient) -> None:
    response = admin_client.get("/admin/keys", params={"user_id": "u1"})
    assert response.status_code == 401


def test_admin_router_is_disabled_when_no_key_is_configured() -> None:
    """Deny by default: an unconfigured deployment must not be wide open."""
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        response = client.get(
            "/admin/keys", params={"user_id": "u1"}, headers=ADMIN
        )
    assert response.status_code == 401


def test_admin_endpoints_stay_out_of_the_public_schema(
    admin_client: TestClient,
) -> None:
    schema = admin_client.get("/openapi.json").json()
    assert not [path for path in schema["paths"] if path.startswith("/admin")]


# --- Ownership -------------------------------------------------------------


def test_listing_returns_only_that_accounts_keys(admin_client: TestClient) -> None:
    store = get_store()
    store.create(name="mine", user_id="user-a")
    store.create(name="theirs", user_id="user-b")

    response = admin_client.get(
        "/admin/keys", params={"user_id": "user-a"}, headers=ADMIN
    )

    assert response.status_code == 200
    assert [k["name"] for k in response.json()["keys"]] == ["mine"]


def test_cannot_revoke_another_accounts_key(admin_client: TestClient) -> None:
    """The blast radius of a panel bug stops here."""
    _, victim = get_store().create(name="victim", user_id="user-b")

    response = admin_client.delete(
        f"/admin/keys/{victim.key_id}",
        params={"user_id": "user-a"},
        headers=ADMIN,
    )

    assert response.status_code == 404
    assert victim.revoked_at is None


def test_can_revoke_own_key(admin_client: TestClient) -> None:
    _, record = get_store().create(name="mine", user_id="user-a")

    response = admin_client.delete(
        f"/admin/keys/{record.key_id}",
        params={"user_id": "user-a"},
        headers=ADMIN,
    )

    assert response.status_code == 200
    assert response.json()["revoked"] is True
    assert record.revoked_at is not None


# --- What the panel is allowed to see --------------------------------------


def test_listing_never_exposes_the_hash(admin_client: TestClient) -> None:
    get_store().create(name="mine", user_id="user-a")

    body = admin_client.get(
        "/admin/keys", params={"user_id": "user-a"}, headers=ADMIN
    ).text

    assert "hmac-sha256$" not in body
    assert "$argon2id$" not in body
    assert "key_hash" not in body


def test_minting_refuses_without_durable_storage(admin_client: TestClient) -> None:
    """Better a clear failure than a key that quietly dies at the next deploy."""
    response = admin_client.post(
        "/admin/keys",
        json={"user_id": "user-a", "name": "panel", "plan": "free"},
        headers=ADMIN,
    )

    assert response.status_code == 500
    assert "durable storage" in response.json()["error"]["message"]


def test_minting_rejects_an_unknown_plan(admin_client: TestClient) -> None:
    response = admin_client.post(
        "/admin/keys",
        json={"user_id": "user-a", "plan": "platinum"},
        headers=ADMIN,
    )

    assert response.status_code == 400
    assert response.json()["error"]["field"] == "plan"


# --- Usage -----------------------------------------------------------------


def test_usage_for_an_account_with_no_keys_is_empty_not_an_error(
    admin_client: TestClient,
) -> None:
    response = admin_client.get(
        "/admin/usage", params={"user_id": "nobody"}, headers=ADMIN
    )

    assert response.status_code == 200
    assert response.json()["keys"] == []
    assert response.json()["daily"] == []


def test_usage_falls_back_to_the_process_buffer_without_a_database(
    admin_client: TestClient,
) -> None:
    """Local development must show real numbers, not a blank page."""
    from app.auth import UsageEvent

    store = get_store()
    _, record = store.create(name="mine", user_id="user-a")
    store.record_usage(
        UsageEvent(
            api_key_id=record.key_id,
            endpoint="/v1/bazi/chart",
            system="bazi",
            credits=1,
            cached=False,
            duration_ms=8,
            status_code=200,
            request_id="req_x",
            channel="mcp",
        )
    )

    body = admin_client.get(
        "/admin/usage", params={"user_id": "user-a"}, headers=ADMIN
    ).json()

    assert body["totals"]["requests"] == 1
    assert body["totals"]["mcp_share"] == 1.0
    assert body["daily"][0]["credits"] == 1
    assert body["recent"][0]["endpoint"] == "/v1/bazi/chart"


def test_console_needs_the_admin_credential_too(admin_client: TestClient) -> None:
    """The operator routes are not scoped to an account, so the credential is
    the only thing standing between a customer key and everyone's traffic."""
    for path in ("/console/stats", "/console/events", "/console/keys", "/console/health"):
        response = admin_client.get(f"/admin{path}", headers=AUTH)
        assert response.status_code == 401, path


def test_usage_never_leaks_events_between_accounts(
    admin_client: TestClient,
) -> None:
    from app.auth import UsageEvent

    store = get_store()
    _, mine = store.create(name="mine", user_id="user-a")
    _, theirs = store.create(name="theirs", user_id="user-b")
    for key_id in (mine.key_id, theirs.key_id):
        store.record_usage(
            UsageEvent(
                api_key_id=key_id,
                endpoint="/v1/numerology/profile",
                system="numerology",
                credits=1,
                cached=False,
                duration_ms=1,
                status_code=200,
                request_id=f"req_{key_id}",
            )
        )

    body = admin_client.get(
        "/admin/usage", params={"user_id": "user-a"}, headers=ADMIN
    ).json()

    assert body["totals"]["requests"] == 1
    assert body["recent"][0]["request_id"] == f"req_{mine.key_id}"
