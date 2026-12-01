"""Write a 50-row CSV of varied, made-up leads for a load test.

Run from the project root:
    python -m scripts.make_load_csv out.csv

Every row is tagged "[load-<timestamp>]" so the leads are easy to find and delete afterwards.
Mix: sales, partnership, support, spam, free emails, missing fields, dead domains, a few real
domains, multi-line text, and 3 exact duplicates.
"""

import csv
import sys
from datetime import UTC, datetime

TEMPLATES = [
    ("email", "Hi, I'm {name} from {company} ({domain}). We need {need}, budget ${budget}k, ideally within {when}. {email}"),
    ("form", "hey, do you build {need}? we're a small team at {company}. reach me: {email}"),
    ("dm", "our {thing} has been broken since yesterday, can someone help? no email, just reply here"),
    ("email", "Partnership: {company} ({domain}) resells AI tools in {region}. Would love to talk.\n{name}, {email}"),
    ("form", "WIN FREE {prize}!!! CLICK HERE NOW >>> limited offer"),
    ("transcript", "Call notes: {name} from {company} wants {need}. Budget unclear. Follow up next week."),
]
PEOPLE = ["Aisha", "Bruno", "Chen", "Divya", "Elena", "Farid", "Grace", "Hiro", "Ines", "Jonas"]
COMPANIES = [
    ("Ledgerline", "ledgerline-{run}.io"),  # made up -> no MX, no website
    ("Cartwise", "cartwise-{run}.com"),
    ("GitHub", "github.com"),  # real
    ("Notion", "notion.so"),  # real
    ("Brightpath Labs", "brightpath-{run}.ai"),
]
NEEDS = ["a custom CRM integration", "an invoice OCR pipeline", "a support chatbot", "a data warehouse", "an AI agent"]
THINGS = ["dashboard login", "billing page", "export button"]
PRIZES = ["IPHONE", "CRYPTO", "FOLLOWERS"]
REGIONS = ["APAC", "LATAM", "the Nordics"]


def build_rows(run: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for i in range(47):
        source, template = TEMPLATES[i % len(TEMPLATES)]
        name = PEOPLE[i % len(PEOPLE)]
        company, domain = COMPANIES[i % len(COMPANIES)]
        domain = domain.format(run=run)
        free = i % 4 == 1
        email = f"{name.lower()}{i}@gmail.com" if free else f"{name.lower()}@{domain}"
        text = template.format(
            name=name, company=company, domain=domain, need=NEEDS[i % len(NEEDS)], budget=5 + i,
            when=["2 weeks", "next month", "Q1"][i % 3], email=email, thing=THINGS[i % len(THINGS)],
            region=REGIONS[i % len(REGIONS)], prize=PRIZES[i % len(PRIZES)],
        )
        rows.append((source, f"[{run}] #{i} {text}"))
    rows += rows[:3]  # 3 exact duplicates -> DUPLICATE rows
    return rows


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "load.csv"
    run = "load-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    rows = build_rows(run)
    with open(out, "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["source", "raw_text", "external_id"])
        for number, (source, text) in enumerate(rows, start=1):
            writer.writerow([source, text, f"LOAD-{number}"])
    print(f"wrote {len(rows)} rows to {out} (tag [{run}])")


if __name__ == "__main__":
    main()
