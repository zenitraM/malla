"""UI reads prefer filled derived tables and fall back to packet_history."""

from __future__ import annotations

import sqlite3
import time

import pytest
from meshtastic import telemetry_pb2

from unittest.mock import Mock

from malla.database.derived_reads import (
    attach_traceroute_routes,
    derived_table_ready,
    latest_map_firmware,
    load_position_history,
    load_telemetry_rows,
    route_data_from_packet,
)
from malla.database.derived_schema import ensure_sqlite_schema
from malla.database.repositories import LocationRepository, NodeRepository

pytestmark = pytest.mark.unit


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE packet_history (
            id INTEGER PRIMARY KEY,
            timestamp REAL NOT NULL,
            from_node_id INTEGER,
            to_node_id INTEGER,
            gateway_id TEXT,
            portnum INTEGER,
            portnum_name TEXT,
            raw_payload BLOB,
            processed_successfully INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE node_info (
            node_id INTEGER PRIMARY KEY,
            hex_id TEXT,
            long_name TEXT,
            short_name TEXT,
            hw_model TEXT,
            role TEXT,
            primary_channel TEXT
        )
        """
    )
    ensure_sqlite_schema(conn)
    return conn


def test_empty_derived_table_is_not_ready():
    conn = _conn()
    assert derived_table_ready(conn, "position_fix") is False
    assert load_position_history(conn, 1, 10) is None
    assert load_telemetry_rows(conn, 1, None, None) is None


def test_mocked_connection_stays_on_raw_fallback():
    conn = Mock()
    assert derived_table_ready(conn, "map_report") is False
    assert latest_map_firmware(conn, 42) is None


def test_position_history_reads_position_fix_including_map_report():
    conn = _conn()
    now = time.time()
    conn.execute(
        """
        INSERT INTO position_fix
            (packet_id, timestamp, node_id, gateway_id, latitude, longitude,
             altitude, precision_bits, sats_in_view, source)
        VALUES (1, ?, 42, '!gw', 48.1, 11.5, 500, 16, 8, 'map_report')
        """,
        (now,),
    )
    rows = load_position_history(conn, 42, 10)
    assert rows is not None
    assert len(rows) == 1
    assert rows[0]["latitude"] == pytest.approx(48.1)
    assert rows[0]["longitude"] == pytest.approx(11.5)


def test_telemetry_rows_map_metric_keys():
    conn = _conn()
    now = time.time()
    conn.execute(
        """
        INSERT INTO telemetry_reading
            (packet_id, timestamp, node_id, gateway_id, metric, value)
        VALUES (7, ?, 42, '!gw', 'environment_metrics.temperature', 21.5)
        """,
        (now,),
    )
    rows = load_telemetry_rows(conn, 42, None, None)
    assert rows is not None
    assert rows[0][1] == "temperature"
    assert rows[0][4] == pytest.approx(21.5)


def test_traceroute_hops_rebuild_route_without_payload():
    conn = _conn()
    now = time.time()
    hops = [
        (9, now, 1, 4, "!gw", "towards", 0, 1, None),
        (9, now, 1, 4, "!gw", "towards", 1, 2, 5.0),
        (9, now, 1, 4, "!gw", "towards", 2, 3, 6.0),
        (9, now, 1, 4, "!gw", "towards", 3, 4, 7.0),
        (9, now, 1, 4, "!gw", "back", 0, 4, None),
        (9, now, 1, 4, "!gw", "back", 1, 3, 4.0),
        (9, now, 1, 4, "!gw", "back", 2, 1, 3.0),
    ]
    conn.executemany(
        """
        INSERT INTO traceroute_hop
            (packet_id, timestamp, from_node_id, to_node_id, gateway_id,
             direction, hop_index, node_id, snr)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        hops,
    )
    packets = [{"id": 9, "raw_payload": None}]
    attach_traceroute_routes(conn, packets)
    route = route_data_from_packet(packets[0])
    assert route["route_nodes"] == [2, 3]
    assert route["snr_towards"] == [5.0, 6.0, 7.0]
    assert route["route_back"] == [3]
    assert route["snr_back"] == [4.0, 3.0]


def test_location_repository_falls_back_when_position_fix_empty(monkeypatch, tmp_path):
    db_path = tmp_path / "history.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE packet_history (
            id INTEGER PRIMARY KEY,
            timestamp REAL NOT NULL,
            from_node_id INTEGER,
            portnum INTEGER,
            raw_payload BLOB
        )
        """
    )
    ensure_sqlite_schema(conn)
    from meshtastic import mesh_pb2

    position = mesh_pb2.Position()
    position.latitude_i = 481000000
    position.longitude_i = 115000000
    payload = position.SerializeToString()
    conn.execute(
        """
        INSERT INTO packet_history (timestamp, from_node_id, portnum, raw_payload)
        VALUES (?, 42, 3, ?)
        """,
        (time.time(), payload),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MALLA_DATABASE_FILE", str(db_path))
    history = LocationRepository.get_node_location_history(42, limit=5)
    assert history
    assert history[0]["latitude"] == pytest.approx(48.1)


def test_telemetry_repository_prefers_filled_table(monkeypatch, tmp_path):
    db_path = tmp_path / "history.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE packet_history (
            id INTEGER PRIMARY KEY,
            timestamp REAL NOT NULL,
            from_node_id INTEGER,
            portnum INTEGER,
            raw_payload BLOB
        )
        """
    )
    ensure_sqlite_schema(conn)
    telemetry = telemetry_pb2.Telemetry()
    telemetry.environment_metrics.temperature = 1.0
    conn.execute(
        """
        INSERT INTO packet_history (timestamp, from_node_id, portnum, raw_payload)
        VALUES (?, 42, 67, ?)
        """,
        (time.time(), telemetry.SerializeToString()),
    )
    conn.execute(
        """
        INSERT INTO telemetry_reading
            (packet_id, timestamp, node_id, gateway_id, metric, value)
        VALUES (1, ?, 42, '!gw', 'environment_metrics.temperature', 19.25)
        """,
        (time.time(),),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MALLA_DATABASE_FILE", str(db_path))
    series = NodeRepository.get_node_telemetry_history(42)["series"]
    assert series["temperature"]["points"][0][1] == pytest.approx(19.25)
