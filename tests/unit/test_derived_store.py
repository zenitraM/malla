"""Optional decoded history tables keep packet_history compatible."""

from __future__ import annotations

import sqlite3
import time

import pytest
from meshtastic import mqtt_pb2, portnums_pb2, telemetry_pb2

from malla.config import AppConfig, _override_config
from malla.database.derived_schema import ensure_sqlite_schema
from malla.derived_store import (
    backfill_batch_size,
    backfill_chunk,
    backfill_cursor,
    live_enabled,
    parse_node_ids,
    ports_needing_payload,
    write_decoded_packet,
)

pytestmark = pytest.mark.unit


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE node_info (
            node_id INTEGER PRIMARY KEY,
            hex_id TEXT,
            long_name TEXT,
            short_name TEXT,
            hw_model TEXT,
            role TEXT,
            primary_channel TEXT,
            is_licensed BOOLEAN,
            mac_address TEXT,
            first_seen REAL NOT NULL,
            last_updated REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE malla_meta (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at REAL NOT NULL
        )
        """
    )
    ensure_sqlite_schema(conn)
    conn.execute(
        """
        INSERT INTO node_info (
            node_id, hex_id, long_name, short_name, first_seen, last_updated
        ) VALUES (42, '!0000002a', 'FW-Alpha', 'FWA', 1, 1)
        """
    )
    return conn


def test_parse_node_ids_accepts_hex_and_decimal():
    assert parse_node_ids("!0000002a, 42, 0x2a") == frozenset({42})


def test_disabled_flags_write_nothing():
    _override_config(AppConfig())
    conn = _conn()
    write_decoded_packet(
        conn,
        packet_id=1,
        timestamp=time.time(),
        from_node_id=42,
        to_node_id=0xFFFFFFFF,
        gateway_id="!gw",
        channel_id="LongFast",
        mesh_packet_id=7,
        portnum=67,
        portnum_name="TELEMETRY_APP",
        rssi=-70,
        snr=5.0,
        hop_limit=3,
        hop_start=3,
        relay_node=0,
        payload_length=4,
        raw_payload=b"xxxx",
        processed_successfully=True,
    )
    assert conn.execute("SELECT COUNT(*) FROM packet_reception").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM telemetry_reading").fetchone()[0] == 0


def test_telemetry_stores_every_reported_field_and_honours_name_regex():
    _override_config(AppConfig(store_telemetry=True, telemetry_name_regex="^FW-"))
    conn = _conn()
    telemetry = telemetry_pb2.Telemetry()
    telemetry.device_metrics.battery_level = 81
    telemetry.device_metrics.voltage = 4.05
    payload = telemetry.SerializeToString()
    write_decoded_packet(
        conn,
        packet_id=2,
        timestamp=time.time(),
        from_node_id=42,
        to_node_id=0xFFFFFFFF,
        gateway_id="!gw",
        channel_id="LongFast",
        mesh_packet_id=8,
        portnum=int(portnums_pb2.PortNum.TELEMETRY_APP),
        portnum_name="TELEMETRY_APP",
        rssi=-70,
        snr=5.0,
        hop_limit=3,
        hop_start=3,
        relay_node=0,
        payload_length=len(payload),
        raw_payload=payload,
        processed_successfully=True,
    )
    rows = {
        row["metric"]: row["value"]
        for row in conn.execute("SELECT metric, value FROM telemetry_reading")
    }
    assert rows["device_metrics.battery_level"] == 81
    assert rows["device_metrics.voltage"] == pytest.approx(4.05)

    write_decoded_packet(
        conn,
        packet_id=3,
        timestamp=time.time(),
        from_node_id=99,
        to_node_id=0xFFFFFFFF,
        gateway_id="!gw",
        channel_id="LongFast",
        mesh_packet_id=9,
        portnum=int(portnums_pb2.PortNum.TELEMETRY_APP),
        portnum_name="TELEMETRY_APP",
        rssi=-70,
        snr=5.0,
        hop_limit=3,
        hop_start=3,
        relay_node=0,
        payload_length=len(payload),
        raw_payload=payload,
        processed_successfully=True,
    )
    assert conn.execute("SELECT COUNT(*) FROM telemetry_reading").fetchone()[0] == 2


def test_map_report_writes_history_and_opted_in_position():
    _override_config(AppConfig(store_map_report=True, store_position=True))
    conn = _conn()
    report = mqtt_pb2.MapReport()
    report.long_name = "FW-Alpha"
    report.short_name = "FWA"
    report.firmware_version = "2.7.0"
    report.latitude_i = 481234567
    report.longitude_i = 141234567
    report.altitude = 320
    report.position_precision = 14
    report.has_opted_report_location = True
    payload = report.SerializeToString()
    write_decoded_packet(
        conn,
        packet_id=4,
        timestamp=time.time(),
        from_node_id=42,
        to_node_id=0xFFFFFFFF,
        gateway_id="!0000002a",
        channel_id="LongFast",
        mesh_packet_id=0,
        portnum=73,
        portnum_name="MAP_REPORT_APP",
        rssi=None,
        snr=None,
        hop_limit=None,
        hop_start=None,
        relay_node=None,
        payload_length=len(payload),
        raw_payload=payload,
        processed_successfully=True,
    )
    row = conn.execute("SELECT firmware_version, long_name FROM map_report").fetchone()
    assert row["firmware_version"] == "2.7.0"
    assert row["long_name"] == "FW-Alpha"
    pos = conn.execute("SELECT source, latitude FROM position_fix").fetchone()
    assert pos["source"] == "map_report"
    assert pos["latitude"] == pytest.approx(48.1234567)


def test_allowlist_keeps_only_listed_nodes():
    _override_config(
        AppConfig(store_packet_reception=True, packet_reception_node_ids="!0000002a")
    )
    conn = _conn()
    for packet_id, node_id in ((5, 42), (6, 99)):
        write_decoded_packet(
            conn,
            packet_id=packet_id,
            timestamp=time.time(),
            from_node_id=node_id,
            to_node_id=0xFFFFFFFF,
            gateway_id="!gw",
            channel_id="LongFast",
            mesh_packet_id=packet_id,
            portnum=1,
            portnum_name="TEXT_MESSAGE_APP",
            rssi=-80,
            snr=1.0,
            hop_limit=2,
            hop_start=3,
            relay_node=0,
            payload_length=1,
            raw_payload=b"x",
            processed_successfully=True,
        )
    ids = [row[0] for row in conn.execute("SELECT from_node_id FROM packet_reception")]
    assert ids == [42]


def test_background_backfill_decodes_existing_map_report():
    _override_config(AppConfig(store_map_report=True, derived_decode_mode="background"))
    conn = _conn()
    conn.execute(
        """
        CREATE TABLE packet_history (
            id INTEGER PRIMARY KEY,
            timestamp REAL NOT NULL,
            from_node_id INTEGER,
            to_node_id INTEGER,
            gateway_id TEXT,
            channel_id TEXT,
            mesh_packet_id INTEGER,
            portnum INTEGER,
            portnum_name TEXT,
            rssi INTEGER,
            snr REAL,
            hop_limit INTEGER,
            hop_start INTEGER,
            relay_node INTEGER,
            payload_length INTEGER,
            raw_payload BLOB,
            processed_successfully INTEGER
        )
        """
    )
    report = mqtt_pb2.MapReport()
    report.long_name = "FW-Alpha"
    report.firmware_version = "2.7.1"
    payload = report.SerializeToString()
    conn.execute(
        """
        INSERT INTO packet_history (
            id, timestamp, from_node_id, to_node_id, gateway_id, channel_id,
            mesh_packet_id, portnum, portnum_name, payload_length, raw_payload,
            processed_successfully
        ) VALUES (11, ?, 42, 4294967295, '!0000002a', 'LongFast', 0, 73,
                  'MAP_REPORT_APP', ?, ?, 1)
        """,
        (time.time(), len(payload), payload),
    )
    filled = backfill_chunk(conn)
    assert filled == 11
    assert backfill_cursor(conn) == 11
    row = conn.execute("SELECT firmware_version FROM map_report").fetchone()
    assert row["firmware_version"] == "2.7.1"


def test_default_decode_mode_is_background_worker():
    _override_config(AppConfig(store_map_report=True))
    assert live_enabled() is False


def test_backfill_skips_unparsed_rows_and_advances_cursor():
    _override_config(AppConfig(store_map_report=True, derived_decode_mode="background"))
    conn = _conn()
    conn.execute(
        """
        CREATE TABLE packet_history (
            id INTEGER PRIMARY KEY,
            timestamp REAL NOT NULL,
            from_node_id INTEGER,
            to_node_id INTEGER,
            gateway_id TEXT,
            channel_id TEXT,
            mesh_packet_id INTEGER,
            portnum INTEGER,
            portnum_name TEXT,
            rssi INTEGER,
            snr REAL,
            hop_limit INTEGER,
            hop_start INTEGER,
            relay_node INTEGER,
            payload_length INTEGER,
            raw_payload BLOB,
            processed_successfully INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT INTO packet_history (
            id, timestamp, from_node_id, processed_successfully, raw_payload
        ) VALUES (1, 1.0, 42, 0, NULL), (2, 2.0, 42, 0, NULL)
        """
    )
    advanced = backfill_chunk(conn)
    assert advanced == 2
    assert backfill_cursor(conn) == 2
    assert conn.execute("SELECT COUNT(*) FROM map_report").fetchone()[0] == 0


def test_backfill_honours_table_ttl():
    _override_config(
        AppConfig(
            store_map_report=True,
            derived_decode_mode="background",
            map_report_ttl_hours=24,
        )
    )
    conn = _conn()
    conn.execute(
        """
        CREATE TABLE packet_history (
            id INTEGER PRIMARY KEY,
            timestamp REAL NOT NULL,
            from_node_id INTEGER,
            to_node_id INTEGER,
            gateway_id TEXT,
            channel_id TEXT,
            mesh_packet_id INTEGER,
            portnum INTEGER,
            portnum_name TEXT,
            rssi INTEGER,
            snr REAL,
            hop_limit INTEGER,
            hop_start INTEGER,
            relay_node INTEGER,
            payload_length INTEGER,
            raw_payload BLOB,
            processed_successfully INTEGER
        )
        """
    )
    report = mqtt_pb2.MapReport()
    report.firmware_version = "2.7.2"
    payload = report.SerializeToString()
    old_ts = time.time() - 48 * 3600
    conn.execute(
        """
        INSERT INTO packet_history (
            id, timestamp, from_node_id, to_node_id, gateway_id, channel_id,
            mesh_packet_id, portnum, portnum_name, payload_length, raw_payload,
            processed_successfully
        ) VALUES (3, ?, 42, 4294967295, '!0000002a', 'LongFast', 0, 73,
                  'MAP_REPORT_APP', ?, ?, 1)
        """,
        (old_ts, len(payload), payload),
    )
    backfill_chunk(conn)
    assert conn.execute("SELECT COUNT(*) FROM map_report").fetchone()[0] == 0
    assert backfill_cursor(conn) == 3


def test_backfill_batch_size_is_configurable_and_clamped():
    _override_config(AppConfig(derived_backfill_batch=250))
    assert backfill_batch_size() == 250
    assert backfill_batch_size(10) == 50
    assert backfill_batch_size(9000) == 5000


def test_reception_only_backfill_does_not_need_payload_ports():
    _override_config(
        AppConfig(store_packet_reception=True, derived_decode_mode="background")
    )
    assert ports_needing_payload() == frozenset()
    conn = _conn()
    conn.execute(
        """
        CREATE TABLE packet_history (
            id INTEGER PRIMARY KEY,
            timestamp REAL NOT NULL,
            from_node_id INTEGER,
            to_node_id INTEGER,
            gateway_id TEXT,
            channel_id TEXT,
            mesh_packet_id INTEGER,
            portnum INTEGER,
            portnum_name TEXT,
            rssi INTEGER,
            snr REAL,
            hop_limit INTEGER,
            hop_start INTEGER,
            relay_node INTEGER,
            payload_length INTEGER,
            raw_payload BLOB,
            processed_successfully INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT INTO packet_history (
            id, timestamp, from_node_id, to_node_id, gateway_id, channel_id,
            mesh_packet_id, portnum, portnum_name, payload_length, raw_payload,
            processed_successfully
        ) VALUES (4, ?, 42, 4294967295, '!0000002a', 'LongFast', 0, 1,
                  'TEXT_MESSAGE_APP', 1, X'78', 1)
        """,
        (time.time(),),
    )
    backfill_chunk(conn)
    assert conn.execute("SELECT COUNT(*) FROM packet_reception").fetchone()[0] == 1
