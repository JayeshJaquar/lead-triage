"""Create all tables in the database. Safe to run more than once.

Run from the project root:
    python -m scripts.init_db

create_all() only creates tables that don't exist yet. It never changes or deletes
existing tables, so running it again is harmless. Additions to tables that already
exist are listed in UPGRADES below as "IF NOT EXISTS" statements (also safe to repeat).
"""

from sqlalchemy import inspect, text

from triage.db import get_engine
from triage.models import Base

# Changes to tables created by an earlier version of this script.
UPGRADES = [
    # Added with the outbound webhook step: one attempt number per lead.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_webhook_deliveries_lead_attempt "
    "ON webhook_deliveries (lead_id, attempt)",
]


def main() -> None:
    engine = get_engine()
    print(f"Connecting to {engine.url.host} ...")  # host only, never the password
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        for statement in UPGRADES:
            connection.execute(text(statement))
    tables = sorted(inspect(engine).get_table_names())
    print(f"OK. {len(tables)} tables: {', '.join(tables)}")
    print(f"Upgrades applied (or already present): {len(UPGRADES)}")


if __name__ == "__main__":
    main()
