"""Backend selection and SQL dialect helpers."""

from __future__ import annotations

import os

import pytest

from malla.config import AppConfig, _clear_config_cache, _override_config
from malla.database import dialect
from malla.database.backend import selected_backend, using_postgres
from malla.database.pg import prepare_sql

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_config(monkeypatch):
    monkeypatch.delenv("MALLA_DATABASE_URL", raising=False)
    monkeypatch.delenv("MALLA_DATABASE_BACKEND", raising=False)
    _clear_config_cache()
    _override_config(AppConfig())
    yield
    _clear_config_cache()


def test_default_backend_is_sqlite():
    assert selected_backend() == "sqlite"
    assert using_postgres() is False
    assert dialect.unix_now() == "strftime('%s', 'now')"
    assert dialect.unix_date("timestamp") == "date(timestamp, 'unixepoch')"
    assert dialect.node_hex("node_id") == "printf('!%08x', node_id)"
    assert dialect.insert_ignore_into() == "INSERT OR IGNORE INTO"
    assert dialect.indexed_by("idx_x", available=True) == "INDEXED BY idx_x"
    assert dialect.concat("a", "'/'", "b") == "(a || '/' || b)"
    assert "sqlite_sequence" in dialect.packet_history_seq_sql()
    assert dialect.trunc_int("timestamp / 3600") == "CAST(timestamp / 3600 AS INTEGER)"
    assert dialect.least("a", "b") == "MIN(a, b)"


def test_url_selects_postgres(monkeypatch):
    monkeypatch.setenv(
        "MALLA_DATABASE_URL", "postgresql://malla:malla@127.0.0.1:5432/malla"
    )
    assert selected_backend() == "postgres"
    assert using_postgres() is True
    assert "to_timestamp" in dialect.unix_datetime("timestamp")
    assert "AT TIME ZONE 'UTC'" in dialect.unix_datetime("timestamp")
    assert "to_char" in dialect.unix_date("timestamp")
    assert "AT TIME ZONE 'UTC'" in dialect.unix_date("timestamp")
    assert dialect.insert_ignore_into() == "INSERT INTO"
    assert dialect.on_conflict_do_nothing() == " ON CONFLICT DO NOTHING"
    assert dialect.indexed_by("idx_x", available=True) == ""
    assert "GREATEST" in dialect.greatest("a", "b")
    assert dialect.suffix2("gateway_id") == "right(gateway_id, 2)"
    assert "CAST(a AS TEXT)" in dialect.concat("a", "b")
    assert "MAX(id)" in dialect.packet_history_seq_sql()
    assert "BIGINT" in dialect.as_bigint("requested_pairs.last_byte")
    assert dialect.trunc_int("timestamp / 3600") == "TRUNC((timestamp / 3600))::integer"
    assert dialect.least("a", "b") == "LEAST(a, b)"


def test_explicit_sqlite_wins_over_url(monkeypatch):
    monkeypatch.setenv("MALLA_DATABASE_BACKEND", "sqlite")
    monkeypatch.setenv(
        "MALLA_DATABASE_URL", "postgresql://malla:malla@127.0.0.1:5432/malla"
    )
    assert selected_backend() == "sqlite"


def test_postgres_backend_requires_url(monkeypatch):
    monkeypatch.setenv("MALLA_DATABASE_BACKEND", "postgres")
    with pytest.raises(RuntimeError, match="MALLA_DATABASE_URL"):
        selected_backend()


def test_prepare_sql_placeholders_and_percent():
    sql = "SELECT * FROM packet_history WHERE gateway_id LIKE '!%' AND id = ?"
    prepared = prepare_sql(sql, (1,))
    assert prepared == "SELECT * FROM packet_history WHERE gateway_id LIKE '!%%' AND id = %s"


def test_prepare_sql_named_params():
    sql = "SELECT * FROM packet_history WHERE from_node_id = :node AND timestamp >= :since"
    prepared = prepare_sql(sql, {"node": 1, "since": 0})
    assert "%(node)s" in prepared
    assert "%(since)s" in prepared
    assert ":node" not in prepared
