"""Pipeline step 3: decide the lead's status with fixed rules. No LLM involved.

route() is a PURE function: the same input always gives the same output, it does no
I/O, and it changes nothing it is given. That makes every decision easy to test and explain.

Order of checks:
  0. couldn't read the lead (all LLMs failed)  -> NEEDS_REVIEW (never reject what we couldn't read)
  1. REJECTED rules
  2. AUTO_QUALIFIED: every condition must pass
  3. otherwise NEEDS_REVIEW, listing every condition that failed
"""

from dataclasses import dataclass

from triage.models import LeadStatus
from triage.schemas import Enrichment, ExtractedLead, Intent

AUTO_QUALIFY_MIN_CONFIDENCE = 0.75
SPAM_MIN_CONFIDENCE = 0.5  # below this, "SPAM" is only a weak guess -> a human looks
QUALIFYING_INTENTS = {Intent.SALES, Intent.PARTNERSHIP}


@dataclass(frozen=True)
class RoutingDecision:
    status: LeadStatus
    rules: tuple[str, ...]  # every rule that fired, in plain English

    @property
    def routing_reason(self) -> str:
        return "; ".join(self.rules)


def route(
    extracted: ExtractedLead,
    enrichment: Enrichment,
    *,
    extraction_failed: str | None = None,
) -> RoutingDecision:
    # 0. If no LLM could read the lead, its fields are just a regex guess. Don't judge it.
    if extraction_failed:
        return RoutingDecision(
            LeadStatus.NEEDS_REVIEW, (f"automatic extraction failed ({extraction_failed})",)
        )

    intent = extracted.intent
    confidence = extracted.confidence_score
    email = extracted.email

    # 1. REJECTED
    rejected: list[str] = []
    if intent == Intent.SPAM and confidence >= SPAM_MIN_CONFIDENCE:
        rejected.append(f"intent is SPAM (confidence {confidence:.2f})")
    if intent == Intent.UNKNOWN and email is None and extracted.company_domain is None:
        rejected.append("no actionable business request and no contact info")
    if rejected:
        return RoutingDecision(LeadStatus.REJECTED, tuple(rejected))

    # 2. AUTO_QUALIFIED conditions. Each one either passes or fails.
    passed: list[str] = []
    failed: list[str] = []

    if intent in QUALIFYING_INTENTS:
        passed.append(f"intent {intent}")
    elif intent == Intent.SPAM:
        failed.append(f"possible spam, low confidence ({confidence:.2f})")
    elif intent == Intent.SUPPORT:
        failed.append("SUPPORT request")
    else:
        failed.append("intent unclear (UNKNOWN)")

    if confidence >= AUTO_QUALIFY_MIN_CONFIDENCE:
        passed.append(f"confidence {confidence:.2f} >= {AUTO_QUALIFY_MIN_CONFIDENCE}")
    else:
        failed.append(f"confidence {confidence:.2f} < {AUTO_QUALIFY_MIN_CONFIDENCE}")

    if email is not None:
        passed.append("contact email present")
        email_domain = email.rsplit("@", 1)[-1]
        if enrichment.is_free_email is False:
            passed.append("business email domain")
        elif enrichment.is_free_email is True:
            failed.append(f"free email provider ({email_domain})")
        else:
            failed.append("email type not checked")
    else:
        failed.append("no contact email")

    # Verified = the email's domain receives mail (MX) OR the company website is live.
    # None ("not checked") never counts as verified.
    verified: list[str] = []
    if enrichment.domain_valid is True:
        verified.append("email domain has MX records")
    if enrichment.website_live is True:
        verified.append(f"company website live (HTTP {enrichment.website_status_code})")
    if verified:
        passed.extend(verified)
    else:
        failed.append("could not verify business email or company website")

    if not failed:
        return RoutingDecision(LeadStatus.AUTO_QUALIFIED, tuple(passed))
    # 3. NEEDS_REVIEW: list every reason, so the reviewer sees all of them at once.
    return RoutingDecision(LeadStatus.NEEDS_REVIEW, tuple(failed))
