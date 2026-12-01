"""The JSON shapes we send out: the /api/ingest response (also the webhook payload)."""

from typing import Any

from triage.models import Lead
from triage.pipeline.extract import apply_guards, regex_fallback
from triage.schemas import Enrichment, ExtractedLead


def build_ingest_response(lead: Lead) -> dict[str, Any]:
    """Exactly the response shape from the spec (same for new and duplicate leads)."""
    if lead.extracted is None:  # shouldn't happen for a finished lead, but never return a broken shape
        extracted = apply_guards(regex_fallback(lead.raw_text), lead.raw_text).extracted.model_dump(mode="json")
    else:
        # Postgres JSONB doesn't keep key order. Re-building through the model puts the
        # keys back in the spec's order (contact_name, email, company_name, ...).
        extracted = ExtractedLead.model_validate(lead.extracted).model_dump(mode="json")
    return {
        "lead_id": str(lead.id),
        "status": str(lead.status),
        "extracted": extracted,
        "enrichment": Enrichment.model_validate(lead.enrichment or {}).to_api(),
        "routing_reason": lead.routing_reason or "",
    }


def build_processing_response(lead: Lead) -> dict[str, Any]:
    return {
        "lead_id": str(lead.id),
        "status": "PROCESSING",
        "message": "identical lead is already being processed",
    }
