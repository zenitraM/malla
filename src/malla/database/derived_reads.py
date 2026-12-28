"""Read optional derived tables when they hold rows.

``packet_history`` stays the fallback so SQLite instances with the store
flags off keep serving the same UI. A derived table is used only after it
exists and contains at least one row.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..utils.telemetry_fields import field_label, series_meta
from ..utils.traceroute_utils import RouteData, parse_traceroute_payload
from . import dialect

logger = logging.getLogger(__name__)

TABLE_RECEPTION = "packet_reception"
TABLE_TELEMETRY = "telemetry_reading"
TABLE_POSITION = "position_fix"
TABLE_TRACEROUTE = "traceroute_hop"
TABLE_MAP_REPORT = "map_report"

_POSITION_VALID = (
    "latitude IS NOT NULL AND longitude IS NOT NULL "
    "AND latitude != 0 AND longitude != 0"
)


def _fetched_row(row: Any) -> bool:
    """True only for a real DB row, not a missing result or a test double."""
    if row is None:
        return False
    try:
        row[0]
        return True
    except TypeError:
        return False
    except (KeyError, IndexError):
        return True


def derived_table_ready(conn: Any, table: str) -> bool:
    """True when *table* exists and already holds at least one row."""
    try:
        present = conn.execute(dialect.table_exists_sql(), (table,)).fetchone()
        if not _fetched_row(present):
            return False
        return _fetched_row(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone())
    except Exception:  # noqa: BLE001 - missing derived schema stays on packet_history
        return False


def reception_table(conn: Any) -> str:
    """Reception listing source: ``packet_reception`` when filled, else raw."""
    if derived_table_ready(conn, TABLE_RECEPTION):
        return TABLE_RECEPTION
    return "packet_history"


def reception_id_column(table: str) -> str:
    return "packet_id" if table == TABLE_RECEPTION else "id"


def traceroute_source(conn: Any) -> str:
    """Traceroute packets come from receptions only when hops can rebuild routes."""
    if derived_table_ready(conn, TABLE_TRACEROUTE) and derived_table_ready(
        conn, TABLE_RECEPTION
    ):
        return TABLE_RECEPTION
    return "packet_history"


def traceroute_select_sql(table: str) -> str:
    """Column list matching the historic traceroute packet_history projection."""
    packet_id = reception_id_column(table)
    if table == TABLE_RECEPTION:
        payload = "NULL AS raw_payload"
        success = "TRUE AS processed_successfully"
    else:
        payload = "raw_payload"
        success = "processed_successfully"
    return (
        f"{packet_id} AS id, timestamp, from_node_id, to_node_id, gateway_id, "
        f"channel_id, hop_start, hop_limit, rssi, snr, payload_length, {payload}, "
        f"{success}, mesh_packet_id"
    )


def drop_success_filter(conditions: list[str], table: str) -> list[str]:
    """``packet_reception`` stores successful receptions only."""
    if table != TABLE_RECEPTION:
        return conditions
    return [item for item in conditions if "processed_successfully" not in item]


def route_data_from_packet(packet: dict[str, Any]) -> RouteData:
    """Prefer a hop-rebuilt route, then fall back to the raw payload."""
    existing = packet.get("route_data")
    if isinstance(existing, dict) and "route_nodes" in existing:
        return RouteData(
            route_nodes=list(existing.get("route_nodes") or []),
            snr_towards=list(existing.get("snr_towards") or []),
            route_back=list(existing.get("route_back") or []),
            snr_back=list(existing.get("snr_back") or []),
        )
    raw = packet.get("raw_payload")
    if raw:
        return parse_traceroute_payload(raw)
    return RouteData(route_nodes=[], snr_towards=[], route_back=[], snr_back=[])


def _hops_to_route(hops: list[dict[str, Any]]) -> RouteData | None:
    towards = sorted(
        (hop for hop in hops if hop.get("direction") == "towards"),
        key=lambda hop: int(hop["hop_index"]),
    )
    back = sorted(
        (hop for hop in hops if hop.get("direction") == "back"),
        key=lambda hop: int(hop["hop_index"]),
    )
    if not towards and not back:
        return None

    def _nodes(rows: list[dict[str, Any]]) -> list[int]:
        nodes: list[int] = []
        for row in rows:
            node = row.get("node_id")
            nodes.append(int(node) if node else 0)
        return nodes

    towards_nodes = _nodes(towards)
    back_nodes = _nodes(back)
    route_nodes = towards_nodes[1:-1] if len(towards_nodes) >= 2 else []
    route_back = back_nodes[1:-1] if len(back_nodes) >= 2 else []
    snr_towards = [
        float(row["snr"]) for row in towards[1:] if row.get("snr") is not None
    ]
    snr_back = [float(row["snr"]) for row in back[1:] if row.get("snr") is not None]
    return RouteData(
        route_nodes=route_nodes,
        snr_towards=snr_towards,
        route_back=route_back,
        snr_back=snr_back,
    )


def attach_traceroute_routes(conn: Any, packets: list[dict[str, Any]]) -> None:
    """Fill ``route_data`` / ``route`` from ``traceroute_hop`` when that table is live."""
    if not packets or not derived_table_ready(conn, TABLE_TRACEROUTE):
        return
    packet_ids = [int(packet["id"]) for packet in packets if packet.get("id") is not None]
    if not packet_ids:
        return
    placeholders = ",".join("?" for _ in packet_ids)
    rows = conn.execute(
        "SELECT packet_id, direction, hop_index, node_id, snr "
        f"FROM {TABLE_TRACEROUTE} WHERE packet_id IN ({placeholders}) "
        "ORDER BY packet_id, direction, hop_index",
        packet_ids,
    ).fetchall()
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(int(row["packet_id"]), []).append(dict(row))
    for packet in packets:
        packet_id = packet.get("id")
        if packet_id is None:
            continue
        route = _hops_to_route(grouped.get(int(packet_id), []))
        if route is None:
            continue
        packet["route_data"] = route
        packet["route"] = json.dumps(route["route_nodes"]) if route["route_nodes"] else None


def load_position_history(
    conn: Any, node_id: int, limit: int
) -> list[dict[str, Any]] | None:
    """Newest decoded fixes for one node, or ``None`` to keep the raw fallback."""
    if not derived_table_ready(conn, TABLE_POSITION):
        return None
    rows = conn.execute(
        f"""
        SELECT timestamp, latitude, longitude, altitude,
               {dialect.unix_datetime("timestamp")} AS timestamp_str
        FROM {TABLE_POSITION}
        WHERE node_id = ?
          AND {_POSITION_VALID}
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (node_id, limit),
    ).fetchall()
    return [
        {
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "altitude": row["altitude"],
            "timestamp": row["timestamp"],
            "timestamp_str": row["timestamp_str"],
        }
        for row in rows
    ]


def load_latest_position(conn: Any, node_id: int) -> dict[str, Any] | None | bool:
    """Latest fix, ``None`` if the node has none, ``False`` to use packet_history."""
    if not derived_table_ready(conn, TABLE_POSITION):
        return False
    row = conn.execute(
        f"""
        SELECT timestamp, latitude, longitude, altitude
        FROM {TABLE_POSITION}
        WHERE node_id = ?
          AND {_POSITION_VALID}
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (node_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "latitude": row["latitude"],
        "longitude": row["longitude"],
        "altitude": row["altitude"],
        "timestamp": row["timestamp"],
    }


def load_position_at_timestamp(
    conn: Any, node_id: int, target_timestamp: float
) -> dict[str, Any] | None | bool:
    """Closest fix around *target_timestamp*, or ``False`` for the raw fallback."""
    if not derived_table_ready(conn, TABLE_POSITION):
        return False
    before = conn.execute(
        f"""
        SELECT timestamp, latitude, longitude, altitude
        FROM {TABLE_POSITION}
        WHERE node_id = ?
          AND timestamp <= ?
          AND {_POSITION_VALID}
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (node_id, target_timestamp),
    ).fetchone()
    chosen = before
    later = False
    if chosen is None:
        chosen = conn.execute(
            f"""
            SELECT timestamp, latitude, longitude, altitude
            FROM {TABLE_POSITION}
            WHERE node_id = ?
              AND timestamp > ?
              AND {_POSITION_VALID}
            ORDER BY timestamp ASC
            LIMIT 1
            """,
            (node_id, target_timestamp),
        ).fetchone()
        later = chosen is not None
    if chosen is None:
        return None
    age_seconds = (
        chosen["timestamp"] - target_timestamp
        if later
        else target_timestamp - chosen["timestamp"]
    )
    age_hours = age_seconds / 3600
    suffix = "later" if later else "ago"
    if age_hours <= 24:
        age_warning = f"from {age_hours:.1f}h {suffix}"
    elif age_hours <= 168:
        age_warning = f"from {age_hours / 24:.1f}d {suffix}"
    else:
        age_warning = f"from {age_hours / 168:.1f}w {suffix}"
    return {
        "latitude": chosen["latitude"],
        "longitude": chosen["longitude"],
        "altitude": chosen["altitude"],
        "timestamp": chosen["timestamp"],
        "age_warning": age_warning,
    }


def load_window_positions(
    conn: Any,
    *,
    window_start: float | None,
    window_end: float | None,
    node_ids: list[int] | None,
    gateway_id: str | None,
) -> list[dict[str, Any]] | None:
    """Newest in-window fix per node, or ``None`` for the raw fallback."""
    if not derived_table_ready(conn, TABLE_POSITION):
        return None
    conditions = [_POSITION_VALID]
    params: list[Any] = []
    if window_start:
        conditions.append("timestamp >= ?")
        params.append(window_start)
    if window_end:
        conditions.append("timestamp <= ?")
        params.append(window_end)
    if node_ids:
        placeholders = ",".join("?" for _ in node_ids)
        conditions.append(f"node_id IN ({placeholders})")
        params.extend(node_ids)
    if gateway_id:
        conditions.append("gateway_id = ?")
        params.append(gateway_id)
    rows = conn.execute(
        f"""
        SELECT node_id, timestamp, latitude, longitude, altitude,
               precision_bits, sats_in_view, gateway_id
        FROM {TABLE_POSITION}
        WHERE {" AND ".join(conditions)}
        ORDER BY timestamp DESC
        """,
        params,
    ).fetchall()
    best: dict[int, dict[str, Any]] = {}
    for row in rows:
        node_id = int(row["node_id"])
        if node_id in best:
            continue
        best[node_id] = dict(row)
    return list(best.values())


def load_telemetry_rows(
    conn: Any,
    node_id: int,
    start_time: float | None,
    end_time: float | None,
) -> list[tuple[float, str, str, str, float]] | None:
    """``(timestamp, series_key, unit, group, value)`` rows, or ``None`` to fall back."""
    if not derived_table_ready(conn, TABLE_TELEMETRY):
        return None
    params: list[Any] = [node_id]
    time_clause = ""
    if start_time:
        time_clause += " AND timestamp >= ?"
        params.append(start_time)
    if end_time:
        time_clause += " AND timestamp <= ?"
        params.append(end_time)
    rows = conn.execute(
        f"""
        SELECT timestamp, metric, value
        FROM {TABLE_TELEMETRY}
        WHERE node_id = ?
        {time_clause}
        ORDER BY timestamp ASC
        """,
        params,
    ).fetchall()
    decoded: list[tuple[float, str, str, str, float]] = []
    for row in rows:
        metric = str(row["metric"] or "")
        if "." not in metric:
            continue
        sub_message, field = metric.split(".", 1)
        key, unit, group = series_meta(sub_message, field)
        decoded.append(
            (float(row["timestamp"]), key, unit, group, float(row["value"]))
        )
    return decoded


def telemetry_series_entry(key: str, unit: str, group: str) -> dict[str, Any]:
    return {
        "label": field_label(key),
        "unit": unit,
        "group": group,
        "points": [],
    }


def latest_map_firmware(conn: Any, node_id: int) -> str | None:
    if not derived_table_ready(conn, TABLE_MAP_REPORT):
        return None
    row = conn.execute(
        f"""
        SELECT firmware_version
        FROM {TABLE_MAP_REPORT}
        WHERE node_id = ?
          AND firmware_version IS NOT NULL
          AND firmware_version != ''
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (node_id,),
    ).fetchone()
    if not _fetched_row(row):
        return None
    try:
        value = row["firmware_version"]
    except (KeyError, IndexError, TypeError):
        return None
    return str(value) if value else None


def position_packet_counts(
    conn: Any, recent_since: float
) -> tuple[int, int] | None:
    """Total and recent usable fixes, or ``None`` for the raw fallback."""
    if not derived_table_ready(conn, TABLE_POSITION):
        return None
    total = conn.execute(
        f"SELECT COUNT(*) AS total_count FROM {TABLE_POSITION} WHERE {_POSITION_VALID}"
    ).fetchone()
    recent = conn.execute(
        f"""
        SELECT COUNT(*) AS recent_count
        FROM {TABLE_POSITION}
        WHERE {_POSITION_VALID} AND timestamp > ?
        """,
        (recent_since,),
    ).fetchone()
    return int(total["total_count"]), int(recent["recent_count"])
