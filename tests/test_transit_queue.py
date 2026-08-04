"""Tests for the transit job queue (§2.5, warunek stabilności nr 1).

There is no Redis here and there never will be — these fake the queue instead,
because the interesting behaviour is not "RQ works". It is the billing: a scan
that runs in another process cannot charge anyone, so the charge has to happen
when the result is collected, exactly once, by the key that paid for it.

The property worth guarding is the one the whole design turns on: **polling a
finished job must not bill twice.** Without it an honest client's retry loop
silently multiplies their bill, and that is the kind of bug that is discovered
by a customer, not by us.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.auth import get_store
from app.main import create_app

from tests.conftest import AUTH, SUBJECT


class FakeJob:
    """Stand-in for `rq.job.Job` with just the surface the routes touch."""

    def __init__(
        self,
        key_id: str,
        months: int = 12,
        finished: bool = True,
        failed: bool = False,
    ) -> None:
        self.id = "job-1"
        self.meta: dict[str, Any] = {"key_id": key_id, "charged": False}
        self.is_finished = finished
        self.is_failed = failed
        self.started_at = datetime.now(timezone.utc)
        self.ended_at = self.started_at + timedelta(milliseconds=932)
        self._months = months
        self.saves = 0

    def get_status(self) -> str:
        return "started"

    def save_meta(self) -> None:
        self.saves += 1

    def return_value(self) -> dict[str, Any]:
        # A fresh dict each call, like RQ deserialising from Redis — so a test
        # cannot pass by accident through a shared mutation.
        return {
            "meta": {"cached": False, "scan": {"months": self._months}},
            "subject": {},
            "transit_windows": [],
        }


@pytest.fixture
def business_key(store):
    """Transits need All Access or Business; the dev key is neither."""
    raw, record = store.create(name="tranzyty", plan="business")
    return raw, record


@pytest.fixture
def queued_client(monkeypatch) -> TestClient:
    """A client whose transit endpoint believes a worker exists."""
    monkeypatch.setattr(
        "app.routers.systems.enqueue_transit_scan",
        lambda *a, **k: "job-1",
    )
    with TestClient(create_app()) as test_client:
        yield test_client


def test_enqueued_scan_charges_nothing_yet(queued_client, business_key) -> None:
    """202 must not bill. `record_call` charges after success, never before."""
    raw, record = business_key
    before = record.credits_used

    response = queued_client.post(
        "/v1/transits/windows",
        json={"subject": SUBJECT, "months": 12},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 202
    body = response.json()
    assert body["job_id"] == "job-1"
    assert body["poll_url"] == "/v1/jobs/job-1"
    assert body["credits_charged"] == 0
    assert body["credits_reserved"] == 12
    assert record.credits_used == before, "queueing billed the customer"


def test_collecting_a_finished_job_charges_exactly_once(
    queued_client, business_key, monkeypatch
) -> None:
    """The property the design turns on.

    A client that polls a finished job ten times has received one scan. Billing
    per poll would turn an ordinary retry loop into a runaway invoice.
    """
    raw, record = business_key
    job = FakeJob(key_id=record.key_id, months=12)
    monkeypatch.setattr("app.routers.systems.fetch_job", lambda _: job)

    before = record.credits_used
    headers = {"Authorization": f"Bearer {raw}"}

    first = queued_client.get("/v1/jobs/job-1", headers=headers)
    assert first.status_code == 200
    assert first.json()["meta"]["credits_charged"] == 12
    assert record.credits_used == before + 12

    for _ in range(5):
        again = queued_client.get("/v1/jobs/job-1", headers=headers)
        assert again.status_code == 200
        assert again.json()["meta"]["credits_charged"] == 0

    assert record.credits_used == before + 12, "polling billed more than once"


def test_a_job_is_not_a_capability(queued_client, business_key, monkeypatch) -> None:
    """Another customer's job id must not hand over their result.

    Job ids are short and travel in URLs. Treating one as proof of ownership
    would let anyone who saw a log line collect someone else's paid scan.
    """
    raw, _ = business_key
    someone_else = FakeJob(key_id="not-this-customer")
    monkeypatch.setattr("app.routers.systems.fetch_job", lambda _: someone_else)

    response = queued_client.get(
        "/v1/jobs/job-1", headers={"Authorization": f"Bearer {raw}"}
    )

    assert response.status_code == 404
    assert someone_else.meta["charged"] is False


def test_a_failed_scan_costs_nothing(queued_client, business_key, monkeypatch) -> None:
    raw, record = business_key
    job = FakeJob(key_id=record.key_id, finished=False, failed=True)
    monkeypatch.setattr("app.routers.systems.fetch_job", lambda _: job)

    before = record.credits_used
    response = queued_client.get(
        "/v1/jobs/job-1", headers={"Authorization": f"Bearer {raw}"}
    )

    assert response.status_code >= 400
    assert record.credits_used == before


def test_unfinished_job_reports_progress_without_charging(
    queued_client, business_key, monkeypatch
) -> None:
    raw, record = business_key
    job = FakeJob(key_id=record.key_id, finished=False)
    monkeypatch.setattr("app.routers.systems.fetch_job", lambda _: job)

    before = record.credits_used
    response = queued_client.get(
        "/v1/jobs/job-1", headers={"Authorization": f"Bearer {raw}"}
    )

    assert response.status_code == 202
    assert response.json()["status"] == "started"
    assert record.credits_used == before


def test_without_a_queue_the_endpoint_behaves_exactly_as_before(
    client, business_key
) -> None:
    """No Redis, no worker: compute inline and bill on the spot.

    This is the path tests and local runs take, and it is why the change did not
    need a Redis in CI. It also matters in production as the failure mode: if
    the worker is down, the service degrades to slow rather than to broken.
    """
    raw, record = business_key
    before = record.credits_used

    response = client.post(
        "/v1/transits/windows",
        json={"subject": SUBJECT, "months": 3},
        headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 200
    body = response.json()
    assert "transit_windows" in body
    assert body["meta"]["credits_charged"] == 3
    assert record.credits_used == before + 3


def test_mark_charged_claims_once() -> None:
    """The lock itself, away from HTTP."""
    from app.jobs import mark_charged

    job = FakeJob(key_id="k")
    assert mark_charged(job) is True
    assert mark_charged(job) is False
    assert job.saves == 1, "the claim was not persisted"
