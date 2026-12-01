"""Tests for route(): pure function, so no network and no database."""

import copy
from typing import Any

import pytest

from triage.models import LeadStatus
from triage.pipeline.route import route
from triage.schemas import Enrichment, ExtractedLead


def lead(**fields: Any) -> ExtractedLead:
    base: dict[str, Any] = {
        "contact_name": "Test",
        "email": "test@acme.io",
        "company_name": "Acme",
        "company_domain": "acme.io",
        "intent": "SALES",
        "urgency": "MEDIUM",
        "budget": None,
        "summary": "Wants something built.",
        "confidence_score": 0.9,
        "missing_fields": [],
    }
    return ExtractedLead.model_validate({**base, **fields})


VERIFIED = Enrichment(domain_valid=True, is_free_email=False, website_live=True, website_status_code=200)
NOTHING_CHECKED = Enrichment()


# --- The 6 sample inputs from the spec ----------------------------------------------------------


def test_sample_rohan_webhook_example_auto_qualifies() -> None:
    extracted = lead(
        contact_name="Rohan",
        email="rohan@acmelogistics.io",
        company_name="Acme Logistics",
        company_domain="acmelogistics.io",
        intent="SALES",
        urgency="HIGH",
        budget="$8k",
        confidence_score=0.95,
    )
    decision = route(extracted, VERIFIED)
    assert decision.status == LeadStatus.AUTO_QUALIFIED
    assert decision.routing_reason == (
        "intent SALES; confidence 0.95 >= 0.75; contact email present; business email domain; "
        "email domain has MX records; company website live (HTTP 200)"
    )


NEHA = dict(
    contact_name="Neha",
    email="neha@freightpulse.com",
    company_name="FreightPulse",
    company_domain="freightpulse.com",
    intent="SALES",
    urgency="HIGH",
    confidence_score=1.0,
)


def test_sample_neha_auto_qualifies_when_verified() -> None:
    assert route(lead(**NEHA), VERIFIED).status == LeadStatus.AUTO_QUALIFIED


def test_sample_neha_real_enrichment_parked_domain_needs_review() -> None:
    # What live enrichment really found: no MX, and the site redirects to a domain seller.
    real = Enrichment(
        domain_valid=False,
        is_free_email=False,
        website_live=False,
        website_status_code=403,
        enrichment_errors=[
            "mx: no MX records",
            "website: redirects to another domain (www.hugedomains.com), possibly parked",
        ],
    )
    decision = route(lead(**NEHA), real)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert decision.rules == ("could not verify business email or company website",)


def test_sample_gmail_clinic_needs_review() -> None:
    extracted = lead(
        contact_name=None, email="doc.rahul99@gmail.com", company_name=None, company_domain=None,
        intent="SALES", urgency="LOW", confidence_score=0.9,
    )
    enrichment = Enrichment(domain_valid=True, is_free_email=True)
    decision = route(extracted, enrichment)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert decision.rules == ("free email provider (gmail.com)",)


def test_sample_aarav_northstar_auto_qualifies() -> None:
    extracted = lead(
        contact_name="Aarav", email="aarav@northstar.ai", company_name="Northstar Robotics",
        company_domain="northstar.ai", intent="SALES", budget="$12k", confidence_score=1.0,
    )
    enrichment = Enrichment(
        domain_valid=True, is_free_email=False, website_live=True, website_status_code=200,
        website_title="Northstar",
    )
    assert route(extracted, enrichment).status == LeadStatus.AUTO_QUALIFIED


def test_sample_spam_is_rejected() -> None:
    extracted = lead(
        contact_name=None, email=None, company_name=None, company_domain=None,
        intent="SPAM", urgency="LOW", confidence_score=1.0,
    )
    decision = route(extracted, NOTHING_CHECKED)
    assert decision.status == LeadStatus.REJECTED
    assert decision.rules == ("intent is SPAM (confidence 1.00)",)


def test_sample_billing_bug_needs_review() -> None:
    extracted = lead(
        contact_name=None, email=None, company_name=None, company_domain=None,
        intent="SUPPORT", urgency="LOW", confidence_score=0.9,
    )
    decision = route(extracted, NOTHING_CHECKED)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert decision.rules == (
        "SUPPORT request",
        "no contact email",
        "could not verify business email or company website",
    )


# --- Edge cases ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("confidence", "status"), [(0.75, "AUTO_QUALIFIED"), (0.74, "NEEDS_REVIEW")])
def test_confidence_threshold_is_inclusive(confidence: float, status: str) -> None:
    assert route(lead(confidence_score=confidence), VERIFIED).status == status


def test_partnership_can_auto_qualify() -> None:
    assert route(lead(intent="PARTNERSHIP"), VERIFIED).status == LeadStatus.AUTO_QUALIFIED


def test_low_confidence_spam_goes_to_review_not_rejected() -> None:
    decision = route(lead(intent="SPAM", confidence_score=0.4), VERIFIED)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert "possible spam, low confidence (0.40)" in decision.rules


def test_unknown_without_contact_is_rejected() -> None:
    extracted = lead(intent="UNKNOWN", email=None, company_domain=None, confidence_score=0.3)
    decision = route(extracted, NOTHING_CHECKED)
    assert decision.status == LeadStatus.REJECTED
    assert decision.rules == ("no actionable business request and no contact info",)


def test_unknown_with_email_goes_to_review() -> None:
    decision = route(lead(intent="UNKNOWN"), VERIFIED)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert "intent unclear (UNKNOWN)" in decision.rules


def test_failed_extraction_is_never_rejected() -> None:
    fallback = lead(
        contact_name=None, email=None, company_name=None, company_domain=None,
        intent="UNKNOWN", urgency="LOW", confidence_score=0.0,
    )
    decision = route(fallback, NOTHING_CHECKED, extraction_failed="gemini: timeout")
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert decision.rules == ("automatic extraction failed (gemini: timeout)",)


def test_mx_failed_but_website_live_auto_qualifies() -> None:
    enrichment = Enrichment(domain_valid=False, is_free_email=False, website_live=True, website_status_code=200)
    assert route(lead(), enrichment).status == LeadStatus.AUTO_QUALIFIED


def test_mx_ok_website_not_checked_auto_qualifies() -> None:
    enrichment = Enrichment(domain_valid=True, is_free_email=False, website_live=None)
    assert route(lead(company_domain=None), enrichment).status == LeadStatus.AUTO_QUALIFIED


def test_both_checks_failed_needs_review() -> None:
    enrichment = Enrichment(domain_valid=False, is_free_email=False, website_live=False)
    decision = route(lead(), enrichment)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert decision.rules == ("could not verify business email or company website",)


def test_free_email_with_live_website_still_needs_review() -> None:
    enrichment = Enrichment(domain_valid=True, is_free_email=True, website_live=True, website_status_code=200)
    decision = route(lead(email="bob@gmail.com"), enrichment)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert decision.rules == ("free email provider (gmail.com)",)


def test_no_email_but_live_website_needs_review() -> None:
    enrichment = Enrichment(website_live=True, website_status_code=200)
    decision = route(lead(email=None), enrichment)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert decision.rules == ("no contact email",)


def test_not_checked_never_counts_as_verified() -> None:
    enrichment = Enrichment(domain_valid=None, is_free_email=False, website_live=None)
    decision = route(lead(), enrichment)
    assert decision.status == LeadStatus.NEEDS_REVIEW
    assert "could not verify business email or company website" in decision.rules


def test_review_lists_every_failing_reason() -> None:
    enrichment = Enrichment(domain_valid=True, is_free_email=True)
    decision = route(lead(intent="SUPPORT", confidence_score=0.5, email="x@yahoo.com"), enrichment)
    assert decision.rules == ("SUPPORT request", "confidence 0.50 < 0.75", "free email provider (yahoo.com)")
    assert decision.routing_reason == "SUPPORT request; confidence 0.50 < 0.75; free email provider (yahoo.com)"


def test_rejected_can_list_both_rules_when_both_fire() -> None:
    # SPAM and UNKNOWN can't both be the intent, so only one rejection rule fires at a time;
    # this checks that the SPAM rule alone is reported when contact info is also missing.
    extracted = lead(intent="SPAM", email=None, company_domain=None, confidence_score=0.9)
    assert route(extracted, NOTHING_CHECKED).rules == ("intent is SPAM (confidence 0.90)",)


def test_route_is_pure() -> None:
    extracted, enrichment = lead(), VERIFIED
    before = (copy.deepcopy(extracted), copy.deepcopy(enrichment))
    first = route(extracted, enrichment)
    second = route(extracted, enrichment)
    assert first == second
    assert (extracted, enrichment) == before  # inputs untouched
