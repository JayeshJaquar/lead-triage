"""Try the enrichment step on real DNS and real websites, without the database.

Run from the project root:
    python -m scripts.try_enrich                       # runs the built-in cases
    python -m scripts.try_enrich neha@acme.io acme.io  # email and domain of your own
                                                       # (use - to leave one out)
"""

import asyncio
import json
import sys

from triage.pipeline.enrich import enrich

CASES: list[tuple[str | None, str | None]] = [
    ("neha@freightpulse.com", "freightpulse.com"),
    ("aarav@northstar.ai", "northstar.ai"),
    ("doc.rahul99@gmail.com", None),  # free email, no company domain
    ("someone@this-domain-should-not-exist-12345.com", "this-domain-should-not-exist-12345.com"),
    (None, "127.0.0.1.nip.io"),  # public name that points to 127.0.0.1 -> must be blocked
]


def main() -> None:
    if len(sys.argv) == 3:
        cases = [tuple(None if arg == "-" else arg for arg in sys.argv[1:])]
    else:
        cases = CASES
    for email, domain in cases:
        result = asyncio.run(enrich(email, domain))
        print("=" * 80)
        print(f"email={email}  domain={domain}  ({result.duration_ms} ms)")
        print("-" * 80)
        print(json.dumps({"stored": result.enrichment.model_dump(), "details": result.details}, indent=2))


if __name__ == "__main__":
    main()
