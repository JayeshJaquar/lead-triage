"""Pydantic models: the exact shape of data we accept and return."""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Intent(StrEnum):
    SALES = "SALES"
    PARTNERSHIP = "PARTNERSHIP"
    SUPPORT = "SUPPORT"
    SPAM = "SPAM"
    UNKNOWN = "UNKNOWN"


class Urgency(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


# Fields that may be null. If null, their name goes into missing_fields.
NULLABLE_FIELDS = ("contact_name", "email", "company_name", "company_domain", "budget")


class ExtractedLead(BaseModel):
    """The `extracted` object from the spec. Every LLM reply must fit this shape."""

    # Extra keys the LLM adds are ignored. Missing keys or wrong values -> ValidationError.
    model_config = ConfigDict(extra="ignore")

    contact_name: str | None
    email: str | None
    company_name: str | None
    company_domain: str | None
    intent: Intent
    urgency: Urgency
    budget: str | None
    summary: str = Field(min_length=1, max_length=500)
    confidence_score: float = Field(ge=0, le=1)
    missing_fields: list[str] = Field(default_factory=list)

    # --- small clean-ups, so trivial formatting differences don't waste a retry ---

    @field_validator(*NULLABLE_FIELDS, mode="before")
    @classmethod
    def blank_to_none(cls, value: Any) -> Any:
        """"" / "null" / "N/A" -> None, trim spaces, a number budget 8000 -> "8000"."""
        if isinstance(value, int | float) and not isinstance(value, bool):
            value = str(value)
        if isinstance(value, str):
            value = value.strip()
            if value.lower() in {"", "null", "none", "n/a"}:
                return None
        return value

    @field_validator("intent", "urgency", mode="before")
    @classmethod
    def uppercase(cls, value: Any) -> Any:
        """"sales" -> "SALES"."""
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("summary", mode="before")
    @classmethod
    def strip_summary(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


ALLOWED_SOURCES = ("dm", "email", "form", "transcript")
MAX_RAW_TEXT_CHARS = 20_000
MAX_EXTERNAL_ID_CHARS = 255


def validate_ingest_body(body: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Check one incoming lead (API body or UI form). Returns (clean values, None) or (None, error).

    Done by hand because FastAPI's automatic validation answers 422, and the spec
    requires 400 with a clear JSON error.
    """
    if not isinstance(body, dict):
        return None, "request body must be a JSON object"

    raw_text = body.get("raw_text")
    if "raw_text" not in body or raw_text is None:
        return None, "raw_text is required"
    if not isinstance(raw_text, str):
        return None, "raw_text must be a string"
    if not raw_text.strip():
        return None, "raw_text must not be empty"
    if len(raw_text) > MAX_RAW_TEXT_CHARS:
        return None, f"raw_text is too long (max {MAX_RAW_TEXT_CHARS} characters)"

    source = body.get("source")
    if source is None:
        source = "unknown"
    elif not isinstance(source, str) or source.strip().lower() not in ALLOWED_SOURCES:
        return None, f"source must be one of: {', '.join(ALLOWED_SOURCES)}"
    else:
        source = source.strip().lower()

    external_id = body.get("external_id")
    if external_id is not None and (
        not isinstance(external_id, str) or len(external_id) > MAX_EXTERNAL_ID_CHARS
    ):
        return None, f"external_id must be a string of at most {MAX_EXTERNAL_ID_CHARS} characters"

    return {"source": source, "raw_text": raw_text, "external_id": external_id}, None


class Enrichment(BaseModel):
    """The `enrichment` object from the spec.

    Stored values: None = "not checked" (e.g. no email, so no MX lookup),
    False = "checked and failed". route() and the trace use that difference.
    """

    domain_valid: bool | None = None
    is_free_email: bool | None = None
    website_live: bool | None = None
    website_status_code: int | None = None
    website_title: str | None = None
    enrichment_errors: list[str] = Field(default_factory=list)

    def to_api(self) -> dict[str, Any]:
        """Spec-shaped view for /api/ingest: plain booleans, with skipped checks explained."""
        errors = list(self.enrichment_errors)
        if self.domain_valid is None:
            errors.append("mx: skipped (no email)")
        if self.website_live is None:
            errors.append("website: skipped (no domain)")
        return {
            "domain_valid": bool(self.domain_valid),
            "is_free_email": bool(self.is_free_email),
            "website_live": bool(self.website_live),
            "website_status_code": self.website_status_code,
            "website_title": self.website_title,
            "enrichment_errors": errors,
        }
