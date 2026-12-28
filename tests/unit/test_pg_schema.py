"""PostgreSQL schema statements stay original Malla tables, not a foreign schema."""

from __future__ import annotations

import pytest

from malla.database.pg_schema import (
    INDEX_SQL,
    NODE_INFO_SQL,
    PACKET_HISTORY_SQL,
    ROLLUP_SQL,
)

pytestmark = pytest.mark.unit


def test_packet_history_uses_bigint_and_hypertable_time_column():
    assert "from_node_id BIGINT" in PACKET_HISTORY_SQL
    assert "observed_at TIMESTAMPTZ" in PACKET_HISTORY_SQL
    assert "PRIMARY KEY (id, observed_at)" in PACKET_HISTORY_SQL
    assert "BYTEA" in PACKET_HISTORY_SQL


def test_node_info_node_id_is_bigint():
    assert "node_id BIGINT PRIMARY KEY" in NODE_INFO_SQL


def test_rollup_and_index_names_match_sqlite_contract():
    joined = "\n".join(ROLLUP_SQL)
    for name in (
        "node_hour_rollup",
        "node_latest_position",
        "node_latest_telemetry",
        "traceroute_endpoint",
        "link_day_rollup",
        "route_day_rollup",
    ):
        assert name in joined
    index_sql = "\n".join(INDEX_SQL)
    assert "idx_packet_history_signal_time" in index_sql
    assert "right(gateway_id, 2)" in index_sql
    assert "substr(gateway_id, -2)" not in index_sql
