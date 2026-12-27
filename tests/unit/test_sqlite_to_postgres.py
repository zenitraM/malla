"""SQLite → PostgreSQL copy helpers (no live Postgres required)."""

from __future__ import annotations

import sqlite3

import pytest

from malla.database.sqlite_to_postgres import (
    convert_row,
    convert_value,
    main,
    plan_tables,
    sqlite_uri,
)
from tests.fixtures.database_fixtures import DatabaseFixtures
from tests.sqlite_cleanup import unlink_sqlite

pytestmark = pytest.mark.unit


def test_bool_and_blob_conversion():
    assert convert_value("packet_history", "processed_successfully", 1) is True
    assert convert_value("packet_history", "via_mqtt", 0) is False
    assert convert_value("node_info", "is_licensed", None) is None
    assert convert_value("map_report", "has_opted_report_location", 1) is True
    assert convert_value("map_report", "has_default_channel", 0) is False
    assert convert_value("packet_history", "raw_payload", b"\x01\x02") == b"\x01\x02"
    assert convert_value("packet_history", "from_node_id", 0xFFFFFFFF) == 0xFFFFFFFF
    hashed = convert_value("packet_history", "mesh_packet_id", "multi_gw_000")
    assert isinstance(hashed, int)
    assert hashed == convert_value("packet_history", "mesh_packet_id", "multi_gw_000")
    assert convert_value("packet_history", "mesh_packet_id", "3512470016") == 3512470016


def test_convert_row_uses_column_names():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE packet_history (processed_successfully INTEGER, raw_payload BLOB)")
    conn.execute("INSERT INTO packet_history VALUES (1, ?)", (b"abc",))
    row = conn.execute("SELECT processed_successfully, raw_payload FROM packet_history").fetchone()
    converted = convert_row(
        "packet_history", ["processed_successfully", "raw_payload"], row
    )
    conn.close()
    assert converted == (True, b"abc")


def test_plan_tables_counts_fixture_rows(tmp_path):
    db_path = tmp_path / "src.db"
    DatabaseFixtures().create_test_database(str(db_path))
    conn = sqlite3.connect(str(db_path))
    try:
        plans = {plan.name: plan for plan in plan_tables(conn)}
    finally:
        conn.close()
        unlink_sqlite(str(db_path))
    assert plans["packet_history"].source_rows > 0
    assert "id" in plans["packet_history"].columns
    assert "observed_at" not in plans["packet_history"].columns
    assert plans["node_info"].source_rows > 0


def test_dry_run_cli(tmp_path, capsys):
    db_path = tmp_path / "src.db"
    DatabaseFixtures().create_test_database(str(db_path))
    try:
        rc = main(["--sqlite", str(db_path), "--dry-run"])
    finally:
        unlink_sqlite(str(db_path))
    captured = capsys.readouterr()
    assert rc == 0
    assert "packet_history:" in captured.out
    assert "dry run: nothing copied" in captured.out


def test_sqlite_uri_is_readonly(tmp_path):
    db_path = tmp_path / "src.db"
    db_path.write_bytes(b"")
    uri = sqlite_uri(str(db_path))
    assert uri.endswith("?mode=ro")
    assert uri.startswith("file:")
