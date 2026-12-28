"""Optional decoded history tables.

These tables sit beside ``packet_history``. Capture writes them only when the
matching instance flag is on. ``packet_history`` stays the backwards-compatible
raw archive. On Timescale each table is a hypertable on ``observed_at``.
"""

from __future__ import annotations

from typing import Any

SQLITE_TABLES_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS packet_reception (
        packet_id INTEGER PRIMARY KEY,
        timestamp REAL NOT NULL,
        from_node_id INTEGER NOT NULL,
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
        payload_length INTEGER
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packet_reception_node_time
        ON packet_reception(from_node_id, timestamp)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packet_reception_gateway_time
        ON packet_reception(gateway_id, timestamp)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packet_reception_mesh
        ON packet_reception(mesh_packet_id, from_node_id, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_reading (
        packet_id INTEGER NOT NULL,
        timestamp REAL NOT NULL,
        node_id INTEGER NOT NULL,
        gateway_id TEXT,
        metric TEXT NOT NULL,
        value REAL NOT NULL,
        PRIMARY KEY (packet_id, metric)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_telemetry_reading_node_metric_time
        ON telemetry_reading(node_id, metric, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS position_fix (
        packet_id INTEGER PRIMARY KEY,
        timestamp REAL NOT NULL,
        node_id INTEGER NOT NULL,
        gateway_id TEXT,
        latitude REAL,
        longitude REAL,
        altitude INTEGER,
        precision_bits INTEGER,
        sats_in_view INTEGER,
        ground_speed INTEGER,
        ground_track INTEGER,
        source TEXT NOT NULL DEFAULT 'position'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_position_fix_node_time
        ON position_fix(node_id, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS traceroute_hop (
        packet_id INTEGER NOT NULL,
        timestamp REAL NOT NULL,
        from_node_id INTEGER,
        to_node_id INTEGER,
        gateway_id TEXT,
        direction TEXT NOT NULL,
        hop_index INTEGER NOT NULL,
        node_id INTEGER,
        snr REAL,
        PRIMARY KEY (packet_id, direction, hop_index)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_traceroute_hop_nodes_time
        ON traceroute_hop(from_node_id, to_node_id, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS map_report (
        packet_id INTEGER PRIMARY KEY,
        timestamp REAL NOT NULL,
        node_id INTEGER NOT NULL,
        gateway_id TEXT,
        long_name TEXT,
        short_name TEXT,
        hw_model INTEGER,
        role INTEGER,
        firmware_version TEXT,
        region INTEGER,
        modem_preset INTEGER,
        has_default_channel INTEGER,
        latitude REAL,
        longitude REAL,
        altitude INTEGER,
        position_precision INTEGER,
        num_online_local_nodes INTEGER,
        has_opted_report_location INTEGER
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_map_report_node_time
        ON map_report(node_id, timestamp)
    """,
)

POSTGRES_TABLES_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS packet_reception (
        packet_id BIGINT NOT NULL,
        timestamp DOUBLE PRECISION NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        from_node_id BIGINT NOT NULL,
        to_node_id BIGINT,
        gateway_id TEXT,
        channel_id TEXT,
        mesh_packet_id BIGINT,
        portnum INTEGER,
        portnum_name TEXT,
        rssi INTEGER,
        snr DOUBLE PRECISION,
        hop_limit INTEGER,
        hop_start INTEGER,
        relay_node INTEGER,
        payload_length INTEGER,
        PRIMARY KEY (packet_id, observed_at)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packet_reception_node_time
        ON packet_reception(from_node_id, timestamp)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packet_reception_gateway_time
        ON packet_reception(gateway_id, timestamp)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packet_reception_mesh
        ON packet_reception(mesh_packet_id, from_node_id, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_reading (
        packet_id BIGINT NOT NULL,
        timestamp DOUBLE PRECISION NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        node_id BIGINT NOT NULL,
        gateway_id TEXT,
        metric TEXT NOT NULL,
        value DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (packet_id, metric, observed_at)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_telemetry_reading_node_metric_time
        ON telemetry_reading(node_id, metric, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS position_fix (
        packet_id BIGINT NOT NULL,
        timestamp DOUBLE PRECISION NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        node_id BIGINT NOT NULL,
        gateway_id TEXT,
        latitude DOUBLE PRECISION,
        longitude DOUBLE PRECISION,
        altitude INTEGER,
        precision_bits INTEGER,
        sats_in_view INTEGER,
        ground_speed INTEGER,
        ground_track INTEGER,
        source TEXT NOT NULL DEFAULT 'position',
        PRIMARY KEY (packet_id, observed_at)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_position_fix_node_time
        ON position_fix(node_id, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS traceroute_hop (
        packet_id BIGINT NOT NULL,
        timestamp DOUBLE PRECISION NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        from_node_id BIGINT,
        to_node_id BIGINT,
        gateway_id TEXT,
        direction TEXT NOT NULL,
        hop_index INTEGER NOT NULL,
        node_id BIGINT,
        snr DOUBLE PRECISION,
        PRIMARY KEY (packet_id, direction, hop_index, observed_at)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_traceroute_hop_nodes_time
        ON traceroute_hop(from_node_id, to_node_id, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS map_report (
        packet_id BIGINT NOT NULL,
        timestamp DOUBLE PRECISION NOT NULL,
        observed_at TIMESTAMPTZ NOT NULL,
        node_id BIGINT NOT NULL,
        gateway_id TEXT,
        long_name TEXT,
        short_name TEXT,
        hw_model INTEGER,
        role INTEGER,
        firmware_version TEXT,
        region INTEGER,
        modem_preset INTEGER,
        has_default_channel BOOLEAN,
        latitude DOUBLE PRECISION,
        longitude DOUBLE PRECISION,
        altitude INTEGER,
        position_precision INTEGER,
        num_online_local_nodes INTEGER,
        has_opted_report_location BOOLEAN,
        PRIMARY KEY (packet_id, observed_at)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_map_report_node_time
        ON map_report(node_id, timestamp)
    """,
)

HYPERTABLES: tuple[tuple[str, str], ...] = (
    ("packet_reception", "gateway_id"),
    ("telemetry_reading", "node_id"),
    ("position_fix", "node_id"),
    ("traceroute_hop", "gateway_id"),
    ("map_report", "node_id"),
)

DERIVED_TABLE_NAMES: tuple[str, ...] = tuple(name for name, _ in HYPERTABLES)


def ensure_sqlite_schema(conn: Any) -> None:
    for statement in SQLITE_TABLES_SQL:
        conn.execute(statement)


def ensure_postgres_schema(conn: Any, *, timescale: bool) -> None:
    for statement in POSTGRES_TABLES_SQL:
        conn.execute(statement)
    conn.commit()
    if not timescale:
        return
    for table, segment_by in HYPERTABLES:
        conn.execute(
            "SELECT create_hypertable("
            f"'{table}', 'observed_at', "
            "chunk_time_interval => INTERVAL '1 day', "
            "if_not_exists => TRUE, "
            "migrate_data => TRUE)"
        )
        try:
            conn.execute(
                f"ALTER TABLE {table} SET ("
                "timescaledb.compress, "
                f"timescaledb.compress_segmentby = '{segment_by}', "
                "timescaledb.compress_orderby = 'observed_at DESC')"
            )
            conn.execute(
                "SELECT add_compression_policy("
                f"'{table}', INTERVAL '7 days', if_not_exists => TRUE)"
            )
        except Exception:
            conn.rollback()
            conn.execute(
                "SELECT create_hypertable("
                f"'{table}', 'observed_at', "
                "chunk_time_interval => INTERVAL '1 day', "
                "if_not_exists => TRUE, "
                "migrate_data => TRUE)"
            )
        conn.commit()
