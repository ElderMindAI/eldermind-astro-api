"""Background queue for transit scans (§2.5, warunek stabilności nr 1).

**Why only transits.** Every other endpoint is tens of milliseconds. A transit
scan is **932 ms of solid CPU on the production box**, measured — 25× the cost
of all eight systems together. The machine has one vCPU shared with the report
backend, its RQ worker, the Next.js frontend and an unrelated live service.
Three concurrent transit requests would stall all of them for nearly three
seconds. `run_calculation`'s semaphore keeps that work off the event loop, but
it does not move it off the *process*, and the process is what has to keep
answering `/health` and every cheap request behind it.

So the scan goes to a **separate worker process**, on its **own queue**. Not the
report backend's `reports` queue: a report takes minutes of LLM round-trips, and
a transit scan queued behind one would wait minutes for 932 ms of work. Two
queues, two workers, no shared latency.

**Billing invariant preserved.** `record_call` charges only after a successful
calculation — "a failed request costs the client nothing". Enqueueing therefore
*checks* entitlement and balance but charges nothing; the charge happens when
the finished result is handed over, with the real duration. A job the client
abandons costs us the CPU and them nothing, which is the same direction of risk
the rest of the metering already takes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any

from app.config import get_settings

logger = logging.getLogger(__name__)

#: Queue name. Deliberately not `reports` — see the module docstring.
QUEUE_NAME = "transits"

#: A 24-month scan is ~1.6 s of CPU; the timeout is generous enough that a
#: queued job never dies of a burst, and short enough that a wedged job is not
#: still holding the worker an hour later.
JOB_TIMEOUT_SECONDS = 300
#: How long a finished result stays fetchable. Long enough for a client that
#: polls lazily, short enough that Redis does not accumulate payloads.
RESULT_TTL_SECONDS = 60 * 60
FAILURE_TTL_SECONDS = 24 * 60 * 60


def _queue():
    """The RQ queue, or None when the service runs without Redis.

    Returning None rather than raising is what lets tests and local runs keep
    the old synchronous behaviour: no Redis, no worker, no queue — the caller
    computes inline. Production cannot reach that branch because
    `validate_production` refuses to start without Redis.
    """
    settings = get_settings()
    if not settings.use_redis:
        return None
    try:
        from redis import Redis
        from rq import Queue
    except ImportError:  # pragma: no cover - rq missing is a packaging error
        logger.warning("rq nie jest zainstalowane - tranzyty policza sie w procesie API")
        return None

    return Queue(
        QUEUE_NAME,
        connection=Redis.from_url(settings.jobs_redis_url),
        default_timeout=JOB_TIMEOUT_SECONDS,
    )


def queue_available() -> bool:
    """Whether a scan can be handed off. False means compute inline."""
    return _queue() is not None


# --- The job itself --------------------------------------------------------


def run_transit_scan(payload: dict[str, Any]) -> dict[str, Any]:
    """Executed **in the worker process**, not in the API.

    Synchronous because RQ calls it that way; the async engine call is driven by
    a private event loop. The worker has its own cache client and its own
    semaphore, which is correct — it is a separate process with its own budget,
    and its concurrency should not be governed by the API's.
    """
    from app.schemas import Subject
    from app.service import compute_transits

    subject = Subject.model_validate(payload["subject"])
    start = payload.get("start_date")

    return asyncio.run(
        compute_transits(
            subject,
            months=payload["months"],
            start_date=date.fromisoformat(start) if start else None,
            max_windows=payload["max_windows"],
        )
    )


# --- API side --------------------------------------------------------------


def enqueue_transit_scan(
    subject: Any, months: int, start_date: date | None, max_windows: int, key_id: str
) -> str | None:
    """Hand a scan to the worker. Returns the job id, or None without a queue.

    `key_id` travels in the job's metadata so the charge can be applied when the
    result is collected — the worker cannot do it itself, because credits live
    in the API process's memory and are flushed from there.
    """
    queue = _queue()
    if queue is None:
        return None

    job = queue.enqueue(
        run_transit_scan,
        {
            "subject": subject.model_dump(mode="json"),
            "months": months,
            "start_date": start_date.isoformat() if start_date else None,
            "max_windows": max_windows,
        },
        job_timeout=JOB_TIMEOUT_SECONDS,
        result_ttl=RESULT_TTL_SECONDS,
        failure_ttl=FAILURE_TTL_SECONDS,
        meta={"key_id": key_id, "charged": False},
    )
    return job.id


def queue_health() -> dict[str, Any]:
    """What the operator console shows for the transit queue (§6.5).

    Every number is `None` when it could not be read, never `0`. The rule is
    from phase 8 and it matters most exactly here: "0 jobs waiting" and "I could
    not reach Redis" look identical on a dashboard and mean opposite things —
    one is a healthy idle queue, the other is a queue nobody is draining.
    """
    queue = _queue()
    if queue is None:
        return {
            "available": False,
            "depth": None,
            "workers": None,
            "reason": "Serwis dziala bez Redisa - tranzyty licza sie w procesie API.",
        }

    try:
        from rq import Worker

        return {
            "available": True,
            "depth": queue.count,
            "failed": queue.failed_job_registry.count,
            "started": queue.started_job_registry.count,
            "workers": len(Worker.all(queue=queue)),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Nie udalo sie odczytac stanu kolejki: %r", exc)
        return {
            "available": False,
            "depth": None,
            "workers": None,
            "reason": f"Redis nie odpowiada: {exc.__class__.__name__}",
        }


def fetch_job(job_id: str):
    """The job, or None if it never existed or its result has expired."""
    queue = _queue()
    if queue is None:
        return None
    from rq.job import Job

    try:
        return Job.fetch(job_id, connection=queue.connection)
    except Exception:  # noqa: BLE001 - NoSuchJobError and connection trouble alike
        return None


async def await_transit_scan(
    subject: Any, months: int, start_date: date | None, max_windows: int, key_id: str
) -> dict[str, Any]:
    """Queue a scan and wait for it. For callers that cannot poll.

    The MCP tool is the reason this exists: a chat model would have to decide to
    call a second tool to collect a job id, and an answer of "your job id is
    abc123" is a worse product than one that takes two seconds. The scan still
    runs in the worker — which is the point, since that is what keeps it out of
    the API process — this just blocks on the outcome instead of returning it.

    Falls back to computing inline when there is no queue, so local runs and
    tests behave exactly as they did before.
    """
    from app.service import compute_transits

    job_id = enqueue_transit_scan(subject, months, start_date, max_windows, key_id)
    if job_id is None:
        return await compute_transits(
            subject, months=months, start_date=start_date, max_windows=max_windows
        )

    deadline = asyncio.get_running_loop().time() + get_settings().transit_wait_timeout_seconds
    delay = 0.1
    while True:
        job = fetch_job(job_id)
        if job is None:
            raise RuntimeError("Zadanie zniknelo z kolejki przed ukonczeniem.")
        if job.is_finished:
            mark_charged(job)  # the caller meters; claim the charge here
            return job.return_value()
        if job.is_failed:
            raise RuntimeError("Skan tranzytow nie powiodl sie w workerze.")
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError(
                "Skan tranzytow trwa dluzej niz przewidziano. "
                f"Wynik bedzie dostepny pod /v1/jobs/{job_id}."
            )
        await asyncio.sleep(delay)
        # Backs off so a two-second scan is not polled twenty times, while a
        # fast one still returns promptly.
        delay = min(delay * 1.5, 2.0)


def mark_charged(job) -> bool:
    """Claim the right to charge for this job exactly once.

    Returns True the first time and False afterwards, so a client that polls a
    finished job ten times is billed once. Without it, polling would be a way to
    spend someone else's credits — or, more likely, an honest client's retry
    loop would quietly multiply their bill.
    """
    if job.meta.get("charged"):
        return False
    job.meta["charged"] = True
    job.save_meta()
    return True
