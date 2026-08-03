"""Request and response models (§3.1 of the product plan).

The `subject` object is the single input shape shared by every system endpoint.
Two design decisions carried over from the blocker list:

* `full_name` is optional (B2) — seven of the eight systems never need it, and
  a service that does not ask for a name has far less to explain under GDPR.
* `reference_date` is an explicit field (B1) — pin it and the response is
  reproducible forever, which is what makes both the cache and the SLA possible.
"""

from __future__ import annotations

from datetime import date, time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, model_validator

from eldermind_core.core.reference import MAX_SUPPORTED_DATE, MIN_SUPPORTED_DATE
from eldermind_core.detail import DETAIL_LEVELS
from eldermind_core.profile import ALL_SYSTEMS, MAX_TRANSIT_MONTHS

DetailLevel = Literal["summary", "standard", "full"]
SystemName = Literal[
    "western", "vedic", "human_design", "gene_keys",
    "matrix", "bazi", "numerology", "draconic",
]

Latitude = Annotated[float, Field(ge=-90, le=90, examples=[52.2297])]
Longitude = Annotated[float, Field(ge=-180, le=180, examples=[21.0122])]


class Subject(BaseModel):
    """Birth data. Either coordinates + timezone, or a place name to geocode."""

    birth_date: date = Field(
        description=(
            f"Local date of birth. Supported range "
            f"{MIN_SUPPORTED_DATE.isoformat()}..{MAX_SUPPORTED_DATE.isoformat()}."
        ),
        examples=["1993-09-01"],
    )
    birth_time: time | None = Field(
        default=None,
        description=(
            "Local time of birth. Omit if unknown: 12:00 is assumed and every "
            "time-sensitive field is flagged in `warnings`."
        ),
        examples=["14:30"],
    )
    birth_time_unknown: bool = Field(
        default=False,
        description="Set true to state explicitly that the time is not known.",
    )

    latitude: Latitude | None = Field(default=None, description="Required unless birth_place is given.")
    longitude: Longitude | None = Field(default=None)
    timezone: str | None = Field(
        default=None,
        description="IANA timezone, e.g. 'Europe/Warsaw'. Required unless birth_place is given.",
        examples=["Europe/Warsaw"],
    )
    birth_place: str | None = Field(
        default=None,
        description=(
            "Free-text place name, resolved to coordinates and timezone. "
            "An alternative to latitude/longitude/timezone, not an addition."
        ),
        examples=["Warszawa, Polska"],
    )

    gender: Literal["male", "female"] | None = Field(
        default=None,
        description="Only used to pick the BaZi Da Yun direction. Nothing else reads it.",
    )
    full_name: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Optional. Only name-based numerology uses it; without it those four "
            "numbers return null and no personal identifier is processed."
        ),
    )
    reference_date: date | None = Field(
        default=None,
        description=(
            "Date the time-dependent systems are computed against (Dasha, Sade "
            "Sati, Personal Year, Matrix decade). Defaults to today in UTC. "
            "Pin it to make the response reproducible."
        ),
    )

    @model_validator(mode="after")
    def _require_a_location(self) -> Subject:
        has_coordinates = self.latitude is not None and self.longitude is not None
        if not has_coordinates and not self.birth_place:
            raise ValueError(
                "Provide either latitude+longitude+timezone, or birth_place."
            )
        if has_coordinates and not self.timezone and not self.birth_place:
            raise ValueError(
                "timezone is required when latitude and longitude are given."
            )
        return self


class SystemRequest(BaseModel):
    """Body of every single-system endpoint."""

    subject: Subject
    detail: DetailLevel = Field(
        default="standard",
        description=f"Payload depth. One of: {', '.join(DETAIL_LEVELS)}.",
    )


class ProfileRequest(BaseModel):
    """Body of the 8-in-1 bundle."""

    subject: Subject
    systems: list[SystemName] = Field(
        default_factory=lambda: list(ALL_SYSTEMS),
        description="Which systems to compute. Defaults to all eight.",
    )
    detail: DetailLevel = "standard"

    @model_validator(mode="after")
    def _reject_empty_selection(self) -> ProfileRequest:
        if not self.systems:
            raise ValueError("systems must not be empty.")
        return self


class TransitRequest(BaseModel):
    """Body of the transit-window scan.

    `months` is the price: one credit each. It is also the whole cost of the
    call — the scan steps day by day from `start_date`, so doubling the span
    doubles the work with no economy of scale to pass on.

    `max_windows` is exposed rather than fixed because the two interact. The
    scan truncates to the cap, and the default of 20 is already reached at
    around a year — so asking for 24 months while leaving the cap at 20 buys
    twice the CPU and returns the same list. A client paying per month deserves
    to be able to make the extra months count.
    """

    subject: Subject
    start_date: date | None = Field(
        default=None,
        description="Scan start. Defaults to today (UTC) when omitted.",
    )
    months: int = Field(
        default=12,
        ge=1,
        le=MAX_TRANSIT_MONTHS,
        description=(
            f"Months to scan ahead, 1-{MAX_TRANSIT_MONTHS}. Costs one credit "
            f"per month."
        ),
    )
    max_windows: int = Field(
        default=20,
        ge=5,
        le=100,
        description=(
            "Cap on returned windows, strongest first. Raise it alongside "
            "`months`, or a longer scan returns the same list as a shorter one."
        ),
    )


class EphemerisRequest(BaseModel):
    """Raw planetary positions — no birth data, so no personal data (§3.3)."""

    datetime_utc: str = Field(
        description="Instant in ISO 8601 UTC, e.g. '2026-07-31T14:30:00Z'.",
        examples=["2026-07-31T14:30:00Z"],
    )
    bodies: list[str] | None = Field(
        default=None,
        description="Subset of bodies to return. Defaults to all eleven.",
    )
    zodiac: Literal["tropical", "sidereal", "draconic"] = "tropical"
    latitude: Latitude | None = Field(
        default=None, description="Without coordinates there is no Ascendant, MC or houses."
    )
    longitude: Longitude | None = None
    house_system: Literal["placidus", "whole_sign"] = "placidus"


class GeocodeRequest(BaseModel):
    place: str = Field(min_length=2, max_length=200, examples=["Warszawa, Polska"])


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: str
    docs_url: str
    field: str | None = None


class ErrorResponse(BaseModel):
    """Every failure in this service looks like this (§3.6)."""

    error: ErrorDetail


class SystemInfo(BaseModel):
    key: str
    name: str
    credits: int
    description: str


class SystemCatalogue(BaseModel):
    engine_version: str
    systems: list[SystemInfo]
    detail_levels: list[str]


class HealthResponse(BaseModel):
    status: Literal["ok"]
    engine_version: str
    calculation_slots: int


def to_engine_subject(subject: Subject) -> dict[str, Any]:
    """Field mapping from the wire model to the engine dataclass."""
    return {
        "birth_date": subject.birth_date,
        "latitude": subject.latitude,
        "longitude": subject.longitude,
        "timezone": subject.timezone,
        "birth_time": subject.birth_time,
        "birth_time_unknown": subject.birth_time_unknown,
        "gender": subject.gender,
        "full_name": subject.full_name,
        "reference_date": subject.reference_date,
    }
