"""Database connection: one engine, and short-lived sessions."""

from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from triage.config import get_database_url


@lru_cache
def get_engine() -> Engine:
    """Create the engine once, the first time it's needed (not at import time).

    - NullPool: SQLAlchemy keeps no connections open between requests. On serverless the
      function can be frozen at any moment, so idle connections would go stale. Neon's
      pooler (the "-pooler" host) does the pooling for us instead.
    - prepare_threshold=None: turn off psycopg's automatic prepared statements, which can
      fail behind a connection pooler ("prepared statement ... does not exist").
    """
    return create_engine(
        get_database_url(),
        poolclass=NullPool,
        connect_args={"prepare_threshold": None},
    )


def get_session() -> Iterator[Session]:
    """Give one request its own session, and always close it afterwards.

    Used later in routes as:  session: Session = Depends(get_session)
    expire_on_commit=False keeps objects readable after commit (no surprise extra queries).
    """
    with Session(get_engine(), expire_on_commit=False) as session:
        yield session
