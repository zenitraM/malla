"""Unit tests for the node-reach report.

``packet_history`` stores one row per gateway reception, so reach is "how many
distinct gateways heard each transmitted packet". These tests drive the report
from a controlled set of receptions rather than the fixture packet layout, and
pin the contracts the reach page depends on: per-packet audience counts,
quartile thresholds derived from the node's own distribution, the relay
candidate resolution (including its distance sanity check) and the unpinned
fallback while the BLOCKING index migration is still building indexes.
"""

import sqlite3
import statistics
import time

import pytest

from malla.database import reach_repository as rr

NODE = 1000
RELAY_NODE = 0x0000ABCD
COINCIDENT_FAR_NODE = 0x0000FFCD


@pytest.fixture()
def reach_db(temp_database, monkeypatch):
    """Empty packet_history backed by the fixture schema, wired into the repo."""
    conn = sqlite3.connect(temp_database)
    conn.execute("DELETE FROM packet_history")
    conn.execute("DELETE FROM node_latest_position")
    conn.commit()
    conn.close()

    def _connect():
        db = sqlite3.connect(temp_database)
        db.row_factory = sqlite3.Row
        return db

    monkeypatch.setattr(rr, "get_db_connection", _connect)
    monkeypatch.setattr(rr, "_retention_cap_days", lambda: 0)
    return temp_database


def _insert(
    db,
    *,
    from_node_id,
    mesh_packet_id,
    timestamp,
    gateway_id,
    hop_start=3,
    hop_limit=3,
    relay_node=None,
    snr=5.0,
    rssi=-70,
):
    conn = sqlite3.connect(db)
    conn.execute(
        """
        INSERT INTO packet_history (
            timestamp, topic, from_node_id, portnum, portnum_name, gateway_id,
            mesh_packet_id, hop_start, hop_limit, relay_node, snr, rssi
        ) VALUES (?, 'msh/test', ?, 1, 'TEXT_MESSAGE_APP', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            timestamp,
            from_node_id,
            gateway_id,
            mesh_packet_id,
            hop_start,
            hop_limit,
            relay_node,
            snr,
            rssi,
        ),
    )
    conn.commit()
    conn.close()


def _seed_reach_distribution(db):
    """Eight packets heard by 1,1,2,2,3,3,4,4 gateways respectively."""
    now = time.time()
    reaches = [1, 1, 2, 2, 3, 3, 4, 4]
    for packet_index, reach in enumerate(reaches):
        for gateway_index in range(reach):
            _insert(
                db,
                from_node_id=NODE,
                mesh_packet_id=5000 + packet_index,
                timestamp=now - 3600 - packet_index,
                gateway_id=f"!0000000{gateway_index + 1}",
            )


def test_per_packet_audience_and_quartiles(reach_db):
    _seed_reach_distribution(reach_db)

    report = rr.get_node_reach(NODE, days=7)

    reaches = [1, 1, 2, 2, 3, 3, 4, 4]
    assert report["total_packets"] == 8
    assert report["unique_gateways"] == 4
    assert report["median_reach"] == round(statistics.median(reaches))
    assert report["q1_reach"] == max(
        1, round(statistics.quantiles(reaches, n=4, method="inclusive")[0])
    )
    assert report["robust_pct"] == round(
        100 * sum(1 for n in reaches if n >= report["robust_threshold"]) / len(reaches)
    )
    assert sum(day["packets"] for day in report["timeline"]) == 8
    assert sum(row["packets"] for row in report["reach_histogram"]) == 8
    assert [g["heard"] for g in report["gateways"]] == [8, 6, 4, 2]


@pytest.mark.usefixtures("reach_db")
def test_empty_report_shape():
    report = rr.get_node_reach(NODE, days=7)

    assert report["total_packets"] == 0
    assert report["unique_gateways"] == 0
    assert report["timeline"] == []
    assert report["gateways"] == []
    assert report["best_day"] is None


def test_relay_candidate_obs_counts_this_nodes_packets(reach_db):
    now = time.time()
    gateway = "!00000001"
    # Two of this node's packets carried relay byte 0xcd at the gateway.
    for packet_index in range(2):
        _insert(
            reach_db,
            from_node_id=NODE,
            mesh_packet_id=7000 + packet_index,
            timestamp=now - 60,
            gateway_id=gateway,
            relay_node=RELAY_NODE,
        )
    # The gateway heard the matching node directly (0 hops) on its own traffic.
    for packet_index in range(7):
        _insert(
            reach_db,
            from_node_id=RELAY_NODE,
            mesh_packet_id=8000 + packet_index,
            timestamp=now - 120,
            gateway_id=gateway,
        )
    # A node sharing only the last byte, far away, must be rejected.
    _insert(
        reach_db,
        from_node_id=COINCIDENT_FAR_NODE,
        mesh_packet_id=9000,
        timestamp=now - 130,
        gateway_id=gateway,
    )

    conn = sqlite3.connect(reach_db)
    conn.executemany(
        "INSERT INTO node_latest_position"
        " (node_id, last_seen, packet_id, latitude, longitude) VALUES (?, ?, ?, ?, ?)",
        [
            (0x00000001, now, 1, 40.0, -3.0),
            (RELAY_NODE, now, 2, 40.01, -3.01),
            (COINCIDENT_FAR_NODE, now, 3, 48.0, 2.0),
        ],
    )
    conn.commit()
    conn.close()

    report = rr.get_node_reach(NODE, days=7)

    candidates = report["gateways"][0]["relay_candidates"]
    assert [c["node_id"] for c in candidates] == [RELAY_NODE]
    assert candidates[0]["obs"] == 2


def test_relay_resolution_survives_missing_index(reach_db, monkeypatch):
    """The BLOCKING index build window must degrade, not 500 the page."""
    now = time.time()
    _insert(
        reach_db,
        from_node_id=NODE,
        mesh_packet_id=7100,
        timestamp=now - 60,
        gateway_id="!00000001",
        relay_node=RELAY_NODE,
    )
    _insert(
        reach_db,
        from_node_id=RELAY_NODE,
        mesh_packet_id=8100,
        timestamp=now - 120,
        gateway_id="!00000001",
    )

    monkeypatch.setattr(rr, "pinned_index_available", lambda _name: False)
    assert rr._pinned_index_hint("idx_packet_history_direct_gateway_lastbyte") == ""

    report = rr.get_node_reach(NODE, days=7)

    assert report["total_packets"] == 1
    assert [c["node_id"] for c in report["gateways"][0]["relay_candidates"]] == [
        RELAY_NODE
    ]


def test_unique_gateway_count_is_not_capped(reach_db):
    """The stat counts every gateway; only the rendered rows are capped."""
    now = time.time()
    for gateway_index in range(rr.MAX_GATEWAY_ROWS + 1):
        _insert(
            reach_db,
            from_node_id=NODE,
            mesh_packet_id=5100,
            timestamp=now - 60,
            gateway_id=f"!{gateway_index:08x}",
        )
    # A reception without a gateway id is not a gateway and must be ignored.
    _insert(
        reach_db,
        from_node_id=NODE,
        mesh_packet_id=5200,
        timestamp=now - 60,
        gateway_id=None,
    )

    report = rr.get_node_reach(NODE, days=7)

    assert report["total_packets"] == 1
    assert report["unique_gateways"] == rr.MAX_GATEWAY_ROWS + 1
    assert len(report["gateways"]) == rr.MAX_GATEWAY_ROWS
    assert all(g["gateway_id"] for g in report["gateways"])


def test_retention_cap_converts_hours_to_whole_days(monkeypatch):
    """360h of retention is 15 days, not a 1-day report window."""
    from malla import config as config_module

    class _Cfg:
        data_retention_hours = 360

    monkeypatch.setattr(config_module, "get_config", lambda: _Cfg())
    assert rr._retention_cap_days() == 15

    _Cfg.data_retention_hours = 36
    assert rr._retention_cap_days() == 2

    _Cfg.data_retention_hours = 0
    assert rr._retention_cap_days() == 0
