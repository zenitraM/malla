"""Gateway inventory and counts read the capture-maintained quarter rollup.

``SELECT DISTINCT gateway_id FROM packet_history`` and the windowed
``COUNT(DISTINCT ...)`` scans take seconds on a multi-gigabyte table; the
``activity_gateway_quarter``/``activity_node_quarter`` buckets hold the same
facts in a few hundred rows. These tests pin the rollup read path and its
live-data fallback (fresh database or a capture that has not backfilled).
"""

import sqlite3
import time

import pytest

from malla.services.gateway_service import GatewayService


@pytest.fixture()
def gw_db(temp_database, monkeypatch):
    monkeypatch.setenv("MALLA_DATABASE_FILE", temp_database)
    GatewayService._cache.clear()
    conn = sqlite3.connect(temp_database)
    conn.execute("DELETE FROM packet_history")
    conn.execute("DELETE FROM activity_gateway_quarter")
    conn.execute("DELETE FROM activity_node_quarter")
    conn.execute("DELETE FROM node_info")
    conn.commit()
    conn.close()
    yield temp_database
    GatewayService._cache.clear()


def _insert_packet(conn, *, timestamp, from_node_id, gateway_id):
    conn.execute(
        "INSERT INTO packet_history (timestamp, topic, from_node_id, gateway_id)"
        " VALUES (?, 'test', ?, ?)",
        (timestamp, from_node_id, gateway_id),
    )


def test_gateway_count_uses_rollup(gw_db):
    now = time.time()
    floor = int((now - 24 * 3600) // 900) * 900
    conn = sqlite3.connect(gw_db)
    conn.executemany(
        "INSERT INTO activity_gateway_quarter (bucket, gateway_id) VALUES (?, ?)",
        [
            (floor + 900, "!00000001"),
            (floor + 900, "!00000002"),
            (floor + 1800, "!00000001"),
            (floor - 100 * 900, "!0000dead"),  # outside the window
        ],
    )
    conn.commit()
    conn.close()

    assert GatewayService.get_gateway_count(hours=24) == 2


def test_gateway_count_falls_back_to_packet_history(gw_db):
    now = time.time()
    conn = sqlite3.connect(gw_db)
    _insert_packet(conn, timestamp=now - 3600, from_node_id=1, gateway_id="!gw1")
    _insert_packet(conn, timestamp=now - 7200, from_node_id=2, gateway_id="!gw2")
    _insert_packet(conn, timestamp=now - 7200, from_node_id=1, gateway_id="!gw1")
    _insert_packet(conn, timestamp=now - 40 * 86400, from_node_id=3, gateway_id="!old")
    conn.commit()
    conn.close()

    assert GatewayService.get_gateway_count(hours=24) == 2


def test_gateway_count_all_ignores_the_window(gw_db):
    """``hours=None`` counts every retained gateway for the tile's hint."""
    now = time.time()
    floor = int((now - 24 * 3600) // 900) * 900
    conn = sqlite3.connect(gw_db)
    conn.executemany(
        "INSERT INTO activity_gateway_quarter (bucket, gateway_id) VALUES (?, ?)",
        [(floor + 900, "!00000001"), (floor - 100 * 900, "!0000dead")],
    )
    conn.commit()
    conn.close()

    assert GatewayService.get_gateway_count(hours=24) == 1
    assert GatewayService.get_gateway_count(hours=None) == 2


def test_gateway_statistics_totals_use_rollups(gw_db):
    now = time.time()
    floor = int((now - 24 * 3600) // 900) * 900
    conn = sqlite3.connect(gw_db)
    conn.executemany(
        "INSERT INTO activity_gateway_quarter (bucket, gateway_id) VALUES (?, ?)",
        [(floor + 900, "!00000001"), (floor + 900, "!00000002")],
    )
    conn.executemany(
        "INSERT INTO activity_node_quarter (bucket, node_id) VALUES (?, ?)",
        [(floor + 900, 11), (floor + 1800, 22), (floor + 1800, 11)],
    )
    conn.commit()
    conn.close()

    stats = GatewayService.get_gateway_statistics(hours=24)

    assert stats["total_gateways"] == 2
    assert stats["nodes_with_gateway_counts"] == 2
    # No packet rows: the top-talker distribution is legitimately empty.
    assert stats["gateway_distribution"] == []


def test_available_gateways_reads_rollup(gw_db):
    now = time.time()
    floor = int((now - 24 * 3600) // 900) * 900
    conn = sqlite3.connect(gw_db)
    conn.executemany(
        "INSERT INTO activity_gateway_quarter (bucket, gateway_id) VALUES (?, ?)",
        [
            (floor + 900, "!00000002"),
            (floor + 900, "!00000001"),
            (floor + 1800, "opaque-gateway"),
        ],
    )
    conn.commit()
    conn.close()

    gateways = GatewayService.get_available_gateways()
    ids = {gateway["id"] for gateway in gateways}

    assert ids == {"!00000001", "!00000002", "opaque-gateway"}

    # Second call is served from the in-process cache.
    GatewayService._cache.pop("available_gateways")
    assert {g["id"] for g in GatewayService.get_available_gateways()} == ids
