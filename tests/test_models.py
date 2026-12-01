"""Checks on the table definitions and config. No database connection needed."""

import pytest

from triage.config import get_database_url
from triage.models import Base, BatchRow, Lead, RowStatus


def test_all_six_tables_are_defined() -> None:
    assert set(Base.metadata.tables) == {
        "leads",
        "lead_events",
        "batches",
        "batch_rows",
        "webhook_deliveries",
        "settings",
    }


def test_content_hash_is_unique() -> None:
    assert Lead.__table__.c.content_hash.unique is True


def test_external_id_has_plain_non_unique_index() -> None:
    indexes = [
        index
        for index in Lead.__table__.indexes
        if [column.name for column in index.columns] == ["external_id"]
    ]
    assert len(indexes) == 1
    assert not indexes[0].unique


def test_batch_rows_can_be_claimed() -> None:
    columns = BatchRow.__table__.c
    assert columns.claimed_at.nullable is True
    assert columns.attempts.server_default.arg == "0"
    assert RowStatus.PROCESSING == "PROCESSING"


@pytest.mark.parametrize("raw", ["postgresql://u:p@host/db", "postgres://u:p@host/db"])
def test_database_url_uses_psycopg3_driver(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("DATABASE_URL", raw)
    assert get_database_url() == "postgresql+psycopg://u:p@host/db"


def test_missing_database_url_gives_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL is not set"):
        get_database_url()
