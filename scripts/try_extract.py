"""Try the extraction step on real Groq/Gemini, without the database.

Run from the project root:
    python -m scripts.try_extract                      # runs the spec's sample leads
    python -m scripts.try_extract "your lead text"     # runs one text of your own
"""

import json
import sys

from triage.pipeline.extract import extract

SAMPLES = [
    "fwd: hi!! got your contact from a friend. we run a 40-person logistics startup called "
    "FreightPulse (freightpulse.com) and our ops team is drowning in manual whatsapp orders. "
    "can we hop on a call this week? need to fix this before Q1. - Neha, neha@freightpulse.com",
    "hey do u guys build custom ai agents? we might need one for our clinic soon, let me know "
    "pricing. reach me at doc.rahul99@gmail.com",
    "Hi, I'm Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration "
    "by next month, budget $12k. Reach me at aarav@northstar.ai",
    "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!",
    "looking for help with a billing bug on our account, no email attached",
]


def main() -> None:
    texts = [" ".join(sys.argv[1:])] if len(sys.argv) > 1 else SAMPLES
    for text in texts:
        result = extract(text)
        print("=" * 80)
        print(text[:100] + ("..." if len(text) > 100 else ""))
        print("-" * 80)
        for a in result.attempts:
            print(f"  {a.provider:<7} try {a.attempt_no}  {a.outcome:<18} {a.duration_ms:>6} ms  {a.error or ''}")
        print(json.dumps(result.summary(), indent=2))


if __name__ == "__main__":
    main()
