"""Create all tables in the database. Safe to run more than once.

Run from the project root:
    python -m scripts.init_db

create_all() only creates tables that don't exist yet. It never changes or deletes
existing tables, so running it again is harmless.
"""

from sqlalchemy import inspect

from triage.db import get_engine
from triage.models import Base


def main() -> None:
    engine = get_engine()
    print(f"Connecting to {engine.url.host} ...")  # host only, never the password
    Base.metadata.create_all(engine)
    tables = sorted(inspect(engine).get_table_names())
    print(f"OK. {len(tables)} tables: {', '.join(tables)}")


if __name__ == "__main__":
    main()
