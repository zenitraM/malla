"""Write decoded packet history into optional per-table stores.

``packet_history`` remains the raw archive. When an instance enables a derived
table, capture stores every decryptable value for matching nodes: all telemetry
fields, every position fix, every traceroute hop, and one reception row per
parsed packet. Filters are per table: node-id allowlist and/or a name regex.
Empty filters keep every node.

``packet_history`` is the durable queue. The default path is an async worker
that reads committed rows and writes the derived tables. Live decode on ingest
stays available as ``derived_decode_mode=live|both`` when a view needs the
derived row in the same second.
"""

from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any

from meshtastic import mesh_pb2, mqtt_pb2, telemetry_pb2

from malla.config import get_config
from malla.database.backend import using_postgres
from malla.utils.traceroute_utils import parse_traceroute_payload

logger = logging.getLogger(__name__)

TABLE_RECEPTION = "packet_reception"
TABLE_TELEMETRY = "telemetry_reading"
TABLE_POSITION = "position_fix"
TABLE_TRACEROUTE = "traceroute_hop"
TABLE_MAP_REPORT = "map_report"

_DECODE_MODES = frozenset({"live", "background", "both"})
_BACKFILL_BATCH = 2000
_BACKFILL_BATCH_MIN = 50
_BACKFILL_BATCH_MAX = 5000
_PAYLOAD_PORTS = {
    TABLE_TELEMETRY: frozenset({67}),
    TABLE_POSITION: frozenset({3, 73}),
    TABLE_MAP_REPORT: frozenset({73}),
    TABLE_TRACEROUTE: frozenset({70}),
}
_FILTER_FINGERPRINT_KEY = "derived_filter_fingerprint"
_BACKFILL_CURSOR_KEY = "derived_backfill_cursor"
_WORKER_IDLE_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class TablePolicy:
    name: str
    enabled: bool
    node_ids: frozenset[int]
    name_regex: re.Pattern[str] | None
    ttl_hours: int


def decode_mode() -> str:
    mode = (get_config().derived_decode_mode or "background").strip().lower()
    if mode not in _DECODE_MODES:
        logger.warning("Unknown derived_decode_mode %r; using background", mode)
        return "background"
    return mode


def live_enabled() -> bool:
    return decode_mode() in {"live", "both"} and any_table_enabled()


def background_enabled() -> bool:
    return decode_mode() in {"background", "both"} and any_table_enabled()


def any_table_enabled() -> bool:
    return any(policy.enabled for policy in table_policies().values())


def backfill_batch_size(limit: int | None = None) -> int:
    """Rows per worker chunk. Explicit *limit* wins over the configured batch."""
    if limit is None:
        raw = int(
            getattr(get_config(), "derived_backfill_batch", _BACKFILL_BATCH)
            or _BACKFILL_BATCH
        )
    else:
        raw = int(limit)
    return max(_BACKFILL_BATCH_MIN, min(raw, _BACKFILL_BATCH_MAX))


def ports_needing_payload() -> frozenset[int]:
    """Port numbers whose derived write needs ``raw_payload``."""
    ports: set[int] = set()
    policies = table_policies()
    for table, table_ports in _PAYLOAD_PORTS.items():
        if policies[table].enabled:
            ports.update(table_ports)
    return frozenset(ports)


def parse_node_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        try:
            if token.startswith("!"):
                ids.add(int(token[1:], 16))
            elif token.lower().startswith("0x"):
                ids.add(int(token, 16))
            elif token.isdigit():
                ids.add(int(token))
            else:
                ids.add(int(token, 16))
        except ValueError:
            logger.warning("Ignoring invalid derived node id %r", token)
    return frozenset(ids)


def _compile_regex(raw: str, table: str) -> re.Pattern[str] | None:
    pattern = (raw or "").strip()
    if not pattern:
        return None
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid name regex for {table}: {exc}") from exc


def table_policies() -> dict[str, TablePolicy]:
    cfg = get_config()
    return {
        TABLE_RECEPTION: TablePolicy(
            TABLE_RECEPTION,
            bool(cfg.store_packet_reception),
            parse_node_ids(cfg.packet_reception_node_ids),
            _compile_regex(cfg.packet_reception_name_regex, TABLE_RECEPTION),
            int(cfg.packet_reception_ttl_hours or 0),
        ),
        TABLE_TELEMETRY: TablePolicy(
            TABLE_TELEMETRY,
            bool(cfg.store_telemetry),
            parse_node_ids(cfg.telemetry_node_ids),
            _compile_regex(cfg.telemetry_name_regex, TABLE_TELEMETRY),
            int(cfg.telemetry_ttl_hours or 0),
        ),
        TABLE_POSITION: TablePolicy(
            TABLE_POSITION,
            bool(cfg.store_position),
            parse_node_ids(cfg.position_node_ids),
            _compile_regex(cfg.position_name_regex, TABLE_POSITION),
            int(cfg.position_ttl_hours or 0),
        ),
        TABLE_TRACEROUTE: TablePolicy(
            TABLE_TRACEROUTE,
            bool(cfg.store_traceroute),
            parse_node_ids(cfg.traceroute_node_ids),
            _compile_regex(cfg.traceroute_name_regex, TABLE_TRACEROUTE),
            int(cfg.traceroute_ttl_hours or 0),
        ),
        TABLE_MAP_REPORT: TablePolicy(
            TABLE_MAP_REPORT,
            bool(cfg.store_map_report),
            parse_node_ids(cfg.map_report_node_ids),
            _compile_regex(cfg.map_report_name_regex, TABLE_MAP_REPORT),
            int(cfg.map_report_ttl_hours or 0),
        ),
    }


def filter_fingerprint() -> str:
    parts = []
    for policy in table_policies().values():
        regex = policy.name_regex.pattern if policy.name_regex else ""
        ids = ",".join(str(n) for n in sorted(policy.node_ids))
        parts.append(f"{policy.name}:{int(policy.enabled)}:{ids}:{regex}")
    return "|".join(parts)


def ttl_allows(policy: TablePolicy, timestamp: float, now: float | None = None) -> bool:
    """TTL 0 keeps every row. Otherwise skip packets older than the table TTL."""
    if policy.ttl_hours <= 0:
        return True
    cutoff_now = time.time() if now is None else now
    return float(timestamp) >= cutoff_now - policy.ttl_hours * 3600


def node_allowed(conn: Any, policy: TablePolicy, node_id: int | None) -> bool:
    if not policy.enabled:
        return False
    if not policy.node_ids and policy.name_regex is None:
        return node_id is not None
    if node_id is None:
        return False
    node_id = int(node_id)
    if node_id in policy.node_ids:
        return True
    if policy.name_regex is None:
        return False
    row = conn.execute(
        "SELECT hex_id, long_name, short_name FROM node_info WHERE node_id = ?",
        (node_id,),
    ).fetchone()
    if row is None:
        return False
    return any(
        bool(policy.name_regex.search(str(value)))
        for value in (row[0], row[1], row[2])
        if value
    )


def _insert_sql(table: str, columns: tuple[str, ...]) -> str:
    placeholders = ", ".join("?" for _ in columns)
    col_sql = ", ".join(columns)
    if using_postgres():
        return (
            f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders}) "
            "ON CONFLICT DO NOTHING"
        )
    return f"INSERT OR IGNORE INTO {table} ({col_sql}) VALUES ({placeholders})"


def _with_observed(columns: tuple[str, ...], values: tuple[Any, ...], timestamp: float):
    if not using_postgres():
        return columns, values
    # observed_at follows timestamp; Timescale routes before triggers.
    cols = list(columns)
    vals = list(values)
    ts_index = cols.index("timestamp") + 1
    cols.insert(ts_index, "observed_at")
    vals.insert(ts_index, timestamp)
    return tuple(cols), tuple(vals)


def _execute_insert(
    conn: Any,
    table: str,
    columns: tuple[str, ...],
    values: tuple[Any, ...],
    timestamp: float,
) -> None:
    cols, vals = _with_observed(columns, values, timestamp)
    if using_postgres():
        placeholders = []
        for col in cols:
            placeholders.append("to_timestamp(?)" if col == "observed_at" else "?")
        sql = (
            f"INSERT INTO {table} ({', '.join(cols)}) "
            f"VALUES ({', '.join(placeholders)}) ON CONFLICT DO NOTHING"
        )
        conn.execute(sql, vals)
        return
    conn.execute(_insert_sql(table, cols), vals)


def telemetry_metrics(payload: bytes) -> list[tuple[str, float]]:
    telemetry = telemetry_pb2.Telemetry()
    telemetry.ParseFromString(payload)
    metrics: list[tuple[str, float]] = []
    for sub_field, sub_value in telemetry.ListFields():
        if sub_field.name == "time" or sub_field.message_type is None:
            continue
        for field, value in sub_value.ListFields():
            if field.is_repeated:
                for idx, item in enumerate(value):
                    if isinstance(item, (int, float)) and not isinstance(item, bool):
                        num = float(item)
                        if math.isfinite(num):
                            metrics.append(
                                (f"{sub_field.name}.{field.name}_{idx}", num)
                            )
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                num = float(value)
                if math.isfinite(num):
                    metrics.append((f"{sub_field.name}.{field.name}", num))
    return metrics


def write_decoded_packet(
    conn: Any,
    *,
    packet_id: int,
    timestamp: float,
    from_node_id: int | None,
    to_node_id: int | None,
    gateway_id: str | None,
    channel_id: str | None,
    mesh_packet_id: int | None,
    portnum: int | None,
    portnum_name: str | None,
    rssi: int | None,
    snr: float | None,
    hop_limit: int | None,
    hop_start: int | None,
    relay_node: int | None,
    payload_length: int | None,
    raw_payload: bytes | None,
    processed_successfully: bool,
) -> None:
    if not processed_successfully or from_node_id is None:
        return
    policies = table_policies()
    reception = policies[TABLE_RECEPTION]
    if ttl_allows(reception, timestamp) and node_allowed(conn, reception, from_node_id):
        _execute_insert(
            conn,
            TABLE_RECEPTION,
            (
                "packet_id",
                "timestamp",
                "from_node_id",
                "to_node_id",
                "gateway_id",
                "channel_id",
                "mesh_packet_id",
                "portnum",
                "portnum_name",
                "rssi",
                "snr",
                "hop_limit",
                "hop_start",
                "relay_node",
                "payload_length",
            ),
            (
                int(packet_id),
                float(timestamp),
                int(from_node_id),
                int(to_node_id) if to_node_id is not None else None,
                gateway_id,
                channel_id,
                int(mesh_packet_id) if mesh_packet_id is not None else None,
                int(portnum) if portnum is not None else None,
                portnum_name,
                int(rssi) if rssi is not None else None,
                float(snr) if snr is not None else None,
                int(hop_limit) if hop_limit is not None else None,
                int(hop_start) if hop_start is not None else None,
                int(relay_node) if relay_node is not None else None,
                int(payload_length) if payload_length is not None else None,
            ),
            float(timestamp),
        )

    if not raw_payload:
        return

    if (
        portnum == 67
        and ttl_allows(policies[TABLE_TELEMETRY], timestamp)
        and node_allowed(conn, policies[TABLE_TELEMETRY], from_node_id)
    ):
        try:
            metrics = telemetry_metrics(raw_payload)
        except Exception:  # noqa: BLE001 - undecodable telemetry stays in packet_history
            metrics = []
        for metric, value in metrics:
            _execute_insert(
                conn,
                TABLE_TELEMETRY,
                ("packet_id", "timestamp", "node_id", "gateway_id", "metric", "value"),
                (
                    int(packet_id),
                    float(timestamp),
                    int(from_node_id),
                    gateway_id,
                    metric,
                    float(value),
                ),
                float(timestamp),
            )

    if (
        portnum == 3
        and ttl_allows(policies[TABLE_POSITION], timestamp)
        and node_allowed(conn, policies[TABLE_POSITION], from_node_id)
    ):
        try:
            position = mesh_pb2.Position()
            position.ParseFromString(raw_payload)
        except Exception:  # noqa: BLE001
            position = None
        if position is not None:
            lat = position.latitude_i / 1e7 if position.latitude_i else None
            lon = position.longitude_i / 1e7 if position.longitude_i else None
            _execute_insert(
                conn,
                TABLE_POSITION,
                (
                    "packet_id",
                    "timestamp",
                    "node_id",
                    "gateway_id",
                    "latitude",
                    "longitude",
                    "altitude",
                    "precision_bits",
                    "sats_in_view",
                    "ground_speed",
                    "ground_track",
                    "source",
                ),
                (
                    int(packet_id),
                    float(timestamp),
                    int(from_node_id),
                    gateway_id,
                    lat,
                    lon,
                    int(position.altitude) if position.altitude else None,
                    int(position.precision_bits) if position.precision_bits else None,
                    int(position.sats_in_view) if position.sats_in_view else None,
                    int(position.ground_speed) if position.ground_speed else None,
                    int(position.ground_track) if position.ground_track else None,
                    "position",
                ),
                float(timestamp),
            )

    if portnum == 73:
        try:
            report = mqtt_pb2.MapReport()
            report.ParseFromString(raw_payload)
        except Exception:  # noqa: BLE001
            report = None
        if report is not None:
            lat = report.latitude_i / 1e7 if report.latitude_i else None
            lon = report.longitude_i / 1e7 if report.longitude_i else None
            if ttl_allows(policies[TABLE_MAP_REPORT], timestamp) and node_allowed(
                conn, policies[TABLE_MAP_REPORT], from_node_id
            ):
                _execute_insert(
                    conn,
                    TABLE_MAP_REPORT,
                    (
                        "packet_id",
                        "timestamp",
                        "node_id",
                        "gateway_id",
                        "long_name",
                        "short_name",
                        "hw_model",
                        "role",
                        "firmware_version",
                        "region",
                        "modem_preset",
                        "has_default_channel",
                        "latitude",
                        "longitude",
                        "altitude",
                        "position_precision",
                        "num_online_local_nodes",
                        "has_opted_report_location",
                    ),
                    (
                        int(packet_id),
                        float(timestamp),
                        int(from_node_id),
                        gateway_id,
                        report.long_name or None,
                        report.short_name or None,
                        int(report.hw_model),
                        int(report.role),
                        report.firmware_version or None,
                        int(report.region),
                        int(report.modem_preset),
                        bool(report.has_default_channel),
                        lat,
                        lon,
                        int(report.altitude) if report.altitude else None,
                        int(report.position_precision)
                        if report.position_precision
                        else None,
                        int(report.num_online_local_nodes),
                        bool(report.has_opted_report_location),
                    ),
                    float(timestamp),
                )
            if (
                report.has_opted_report_location
                and lat is not None
                and lon is not None
                and ttl_allows(policies[TABLE_POSITION], timestamp)
                and node_allowed(conn, policies[TABLE_POSITION], from_node_id)
            ):
                _execute_insert(
                    conn,
                    TABLE_POSITION,
                    (
                        "packet_id",
                        "timestamp",
                        "node_id",
                        "gateway_id",
                        "latitude",
                        "longitude",
                        "altitude",
                        "precision_bits",
                        "sats_in_view",
                        "ground_speed",
                        "ground_track",
                        "source",
                    ),
                    (
                        int(packet_id),
                        float(timestamp),
                        int(from_node_id),
                        gateway_id,
                        lat,
                        lon,
                        int(report.altitude) if report.altitude else None,
                        int(report.position_precision)
                        if report.position_precision
                        else None,
                        None,
                        None,
                        None,
                        "map_report",
                    ),
                    float(timestamp),
                )

    if (
        portnum == 70
        and ttl_allows(policies[TABLE_TRACEROUTE], timestamp)
        and node_allowed(conn, policies[TABLE_TRACEROUTE], from_node_id)
    ):
        try:
            route = parse_traceroute_payload(raw_payload)
        except Exception:  # noqa: BLE001
            return
        hops: list[tuple[str, int, int | None, float | None]] = []
        towards_nodes = [int(from_node_id), *route["route_nodes"], int(to_node_id or 0)]
        for idx, node in enumerate(towards_nodes):
            snr = None
            if idx > 0 and idx - 1 < len(route["snr_towards"]):
                snr = route["snr_towards"][idx - 1]
            hops.append(("towards", idx, node or None, snr))
        back_nodes = [int(to_node_id or 0), *route["route_back"], int(from_node_id)]
        for idx, node in enumerate(back_nodes):
            snr = None
            if idx > 0 and idx - 1 < len(route["snr_back"]):
                snr = route["snr_back"][idx - 1]
            hops.append(("back", idx, node or None, snr))
        for direction, hop_index, node, snr in hops:
            _execute_insert(
                conn,
                TABLE_TRACEROUTE,
                (
                    "packet_id",
                    "timestamp",
                    "from_node_id",
                    "to_node_id",
                    "gateway_id",
                    "direction",
                    "hop_index",
                    "node_id",
                    "snr",
                ),
                (
                    int(packet_id),
                    float(timestamp),
                    int(from_node_id),
                    int(to_node_id) if to_node_id is not None else None,
                    gateway_id,
                    direction,
                    hop_index,
                    int(node) if node else None,
                    float(snr) if snr is not None else None,
                ),
                float(timestamp),
            )


def _meta_get(conn: Any, key: str) -> str | None:
    row = conn.execute("SELECT value FROM malla_meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    return str(row[0] if not isinstance(row, dict) else row["value"])


def _meta_set(conn: Any, key: str, value: str) -> None:
    now = time.time()
    if using_postgres():
        conn.execute(
            """
            INSERT INTO malla_meta (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now),
        )
        return
    conn.execute(
        """
        INSERT INTO malla_meta (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, now),
    )


def backfill_cursor(conn: Any) -> int:
    return int(_meta_get(conn, _BACKFILL_CURSOR_KEY) or 0)


def packet_history_max_id(conn: Any) -> int:
    row = conn.execute("SELECT MAX(id) FROM packet_history").fetchone()
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def backfill_lag(conn: Any) -> int:
    """Rows still ahead of the worker cursor, including unparsed packets."""
    return max(0, packet_history_max_id(conn) - backfill_cursor(conn))


def backfill_chunk(conn: Any, *, limit: int | None = None) -> int:
    """Decode the next packet_history window into enabled derived tables.

    Returns how far the cursor advanced. ``0`` means the worker has caught up
    to the current ``MAX(id)``. Unparsed rows advance the cursor without a
    derived write.
    """
    if not background_enabled():
        return 0
    fingerprint = filter_fingerprint()
    previous = _meta_get(conn, _FILTER_FINGERPRINT_KEY)
    if previous != fingerprint:
        _meta_set(conn, _FILTER_FINGERPRINT_KEY, fingerprint)
        _meta_set(conn, _BACKFILL_CURSOR_KEY, "0")
    cursor = backfill_cursor(conn)
    snapshot = packet_history_max_id(conn)
    if snapshot <= cursor:
        return 0
    chunk = backfill_batch_size(limit)
    rows = conn.execute(
        """
        SELECT id, timestamp, from_node_id, to_node_id, gateway_id, channel_id,
               mesh_packet_id, portnum, portnum_name, rssi, snr, hop_limit,
               hop_start, relay_node, payload_length, processed_successfully
        FROM packet_history
        WHERE id > ? AND id <= ? AND processed_successfully IS TRUE
        ORDER BY id
        LIMIT ?
        """,
        (cursor, snapshot, chunk),
    ).fetchall()
    payload_ports = ports_needing_payload()
    payloads: dict[int, Any] = {}
    need_ids = [int(row[0]) for row in rows if row[7] in payload_ports]
    if need_ids:
        placeholders = ",".join("?" * len(need_ids))
        for payload_row in conn.execute(
            "SELECT id, raw_payload FROM packet_history"
            f" WHERE id IN ({placeholders}) AND id > ? AND id <= ?",
            [*need_ids, cursor, snapshot],
        ):
            payloads[int(payload_row[0])] = payload_row[1]
    last_id = cursor
    for row in rows:
        last_id = int(row[0])
        payload = payloads.get(int(row[0]))
        if isinstance(payload, memoryview):
            payload = payload.tobytes()
        write_decoded_packet(
            conn,
            packet_id=int(row[0]),
            timestamp=float(row[1]),
            from_node_id=row[2],
            to_node_id=row[3],
            gateway_id=row[4],
            channel_id=row[5],
            mesh_packet_id=row[6],
            portnum=row[7],
            portnum_name=row[8],
            rssi=row[9],
            snr=row[10],
            hop_limit=row[11],
            hop_start=row[12],
            relay_node=row[13],
            payload_length=row[14],
            raw_payload=payload,
            processed_successfully=True,
        )
    if len(rows) < chunk:
        last_id = snapshot
    advanced = last_id - cursor
    _meta_set(conn, _BACKFILL_CURSOR_KEY, str(last_id))
    conn.commit()
    return advanced


def backfill_until_caught_up(
    conn: Any, *, limit: int | None = None, max_chunks: int | None = None
) -> int:
    """Run backfill chunks until the cursor reaches MAX(id) or max_chunks."""
    advanced = 0
    chunks = 0
    while True:
        step = backfill_chunk(conn, limit=limit)
        if step <= 0:
            break
        advanced += step
        chunks += 1
        if max_chunks is not None and chunks >= max_chunks:
            break
    return advanced


def run_derived_worker(stop_event: Any, connect: Any) -> None:
    """Fill derived tables from packet_history until *stop_event* is set."""
    logger.info("Derived history worker started")
    while not stop_event.is_set():
        if not background_enabled():
            stop_event.wait(_WORKER_IDLE_SECONDS)
            continue
        try:
            conn = connect()
            try:
                advanced = backfill_chunk(conn)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - worker must stay up
            logger.warning("Derived history worker failed: %s", exc)
            stop_event.wait(_WORKER_IDLE_SECONDS)
            continue
        if advanced <= 0:
            stop_event.wait(_WORKER_IDLE_SECONDS)
    logger.info("Derived history worker stopped")


def prune_derived(conn: Any, now: float | None = None) -> dict[str, int]:
    """Drop derived rows older than each table's TTL. TTL 0 keeps everything."""
    cutoff_now = time.time() if now is None else now
    deleted: dict[str, int] = {}
    for policy in table_policies().values():
        if policy.ttl_hours <= 0:
            continue
        cutoff = cutoff_now - policy.ttl_hours * 3600
        if using_postgres():
            try:
                conn.execute(
                    "SELECT drop_chunks('"
                    + policy.name
                    + "'::regclass, older_than => to_timestamp(?))",
                    (cutoff,),
                )
                deleted[policy.name] = -1
                continue
            except Exception:  # noqa: BLE001 - plain Postgres or missing hypertable
                conn.rollback()
        cursor = conn.execute(
            f"DELETE FROM {policy.name} WHERE timestamp < ?",
            (cutoff,),
        )
        deleted[policy.name] = int(cursor.rowcount or 0)
    return deleted
