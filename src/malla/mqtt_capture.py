#!/usr/bin/env python3
"""
Meshtastic MQTT to SQLite Capture Tool

This script connects to a Meshtastic MQTT broker and captures all mesh packets
to a SQLite database for analysis and monitoring. It processes protobuf messages
and extracts node information, telemetry, position data, and text messages.

Features:
- Automatic packet capture and storage
- Node information caching
- Packet decryption support for multiple channels
- Automatic data cleanup based on retention settings

Usage:
    python mqtt_to_sqlite.py

Configuration:
    All runtime settings are loaded from ``config.yaml`` (or the file specified
    via ``$MALLA_CONFIG_FILE``).  Keys can also be overridden with
    ``MALLA_*``-prefixed environment variables (e.g. ``MALLA_MQTT_PORT``) but
    the old unprefixed environment variables are no longer supported.

Data Cleanup:
    The tool supports automatic cleanup of old data based on the
    ``data_retention_hours`` configuration parameter. When set to a positive
    value, the tool will automatically delete packet_history records older than
    the specified number of hours, and node_info records for nodes that haven't
    been seen recently and have no packets in the packet_history table.
    The cleanup runs every hour. Set to 0 (default) to disable cleanup.
"""

import logging
import os
import socket
import sqlite3
import threading
import time
from typing import Any

import paho.mqtt.client as mqtt
from meshtastic import (
    config_pb2,
    mesh_pb2,
    mqtt_pb2,
    portnums_pb2,
    telemetry_pb2,
)
from paho.mqtt.enums import CallbackAPIVersion

# ---------------------------------------------------------------------------
# Configuration (centralised via malla.config)
# ---------------------------------------------------------------------------
from malla.config import get_config  # Import here to avoid circular import issues

from . import activity_rollup, capture_rollups, capture_startup
from .ingest_buffer import IngestBuffer
from .logging_setup import configure_logging
from .utils.decryption import (
    try_decrypt_mesh_packet as _try_decrypt_mesh_packet,
)

# Load the singleton configuration once at module import time.  This ensures the
# capture tool honours the same YAML + optional environment override mechanism
# as the web-UI and the rest of the application stack.

_cfg = get_config()

# MQTT Broker details
MQTT_BROKER_ADDRESS: str = _cfg.mqtt_broker_address
MQTT_PORT: int = _cfg.mqtt_port
MQTT_USERNAME: str | None = _cfg.mqtt_username
MQTT_PASSWORD: str | None = _cfg.mqtt_password
MQTT_TOPIC_PREFIX: str = _cfg.mqtt_topic_prefix
MQTT_TOPIC_SUFFIX: str = _cfg.mqtt_topic_suffix
MQTT_CLIENT_ID: str | None = _cfg.mqtt_client_id

# Database file path
DATABASE_FILE: str = _cfg.database_file


def _db_connect(timeout: float = 30.0):
    """Open the configured SQLite file or PostgreSQL database."""
    from .database.connection import connect_database

    return connect_database(timeout=timeout, db_path=DATABASE_FILE)

# Decryption keys for secondary channels (optional)
# Supports multiple comma-separated keys
DECRYPTION_KEYS: list[str] = _cfg.get_decryption_keys()

# Data retention settings
DATA_RETENTION_HOURS: int = _cfg.data_retention_hours

# Logging configuration – stdout by default; optional rotating file via log_file
configure_logging()

# ---------------------------------------------------------------------------
# Abuse / resource-exhaustion guards
# ---------------------------------------------------------------------------
# Reject MQTT payloads larger than this before parsing or persisting them. The
# largest legitimate ServiceEnvelope observed across 15M+ captured packets is
# ~1.25 KB, so 4 KB leaves generous headroom while stopping a publisher on the
# public broker from flooding the DB with oversized blobs (CWE-400/770).
MAX_MQTT_PAYLOAD_BYTES: int = int(
    os.environ.get("MALLA_MAX_MQTT_PAYLOAD_BYTES", "4096")
)

# Cap the in-memory node cache so a stream of attacker-chosen node/gateway IDs
# on the public broker cannot grow process memory without bound. Legitimate
# rosters are a few thousand nodes; once the cache exceeds this size the
# least-recently-updated entries are evicted (they reload from the DB on demand).
MAX_NODE_CACHE_SIZE: int = int(os.environ.get("MALLA_MAX_NODE_CACHE_SIZE", "200000"))
# How many entries to drop when the cache is full, so eviction is amortised
# rather than scanning on every insert.
_NODE_CACHE_EVICT_BATCH: int = max(1, MAX_NODE_CACHE_SIZE // 20)


def _sanitize_for_log(value: object, limit: int = 200) -> str:
    """Make untrusted text safe for a single line-oriented log record.

    MQTT topics and decoded message text are attacker-influenced; strip CR/LF
    and other control characters so a crafted value cannot forge extra log
    lines or inject terminal escape sequences (CWE-117). Printable Unicode
    (including CJK names) is preserved.
    """
    text = str(value)
    if len(text) > limit:
        text = text[:limit] + "…"
    return "".join(ch if ch.isprintable() else "�" for ch in text)


# --- Global Variables ---
db_lock = threading.Lock()  # Thread lock for database access
node_cache: dict[
    int, dict[str, Any]
] = {}  # In-memory cache: {node_id_numeric: {'hex_id': '!abc123', 'long_name': 'Name', 'short_name': 'Short', 'last_updated': timestamp}}
cleanup_thread: threading.Thread | None = None  # Background thread for data cleanup
stop_cleanup = threading.Event()  # Event to signal cleanup thread to stop
derived_thread: threading.Thread | None = None
stop_derived = threading.Event()

# Packets received between the MQTT connect and the end of the write-locking
# migrations queue here instead of being dropped (see on_message).
ingest_buffer = IngestBuffer()


# --- Decryption ---
def try_decrypt_mesh_packet(
    mesh_packet: Any,
    channel_name: str = "",
    keys_base64: list[str] | None = None,
    info: dict[str, Any] | None = None,
) -> bool:
    """Decrypt with the configured keys, falling back to global DECRYPTION_KEYS."""
    return _try_decrypt_mesh_packet(
        mesh_packet,
        channel_name=channel_name,
        keys_base64=DECRYPTION_KEYS if keys_base64 is None else keys_base64,
        info=info,
    )


def load_node_cache() -> None:
    """Load node information from database into memory cache."""
    global node_cache
    with db_lock:
        conn = _db_connect(timeout=30.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute("""
            SELECT node_id, hex_id, long_name, short_name, hw_model, role,
                   is_licensed, mac_address, primary_channel, last_updated
            FROM node_info
        """)

        rows = cursor.fetchall()
        node_cache = {}

        for row in rows:
            (
                node_id,
                hex_id,
                long_name,
                short_name,
                hw_model,
                role,
                is_licensed,
                mac_address,
                primary_channel,
                last_updated,
            ) = row
            node_cache[node_id] = {
                "hex_id": hex_id,
                "long_name": long_name,
                "short_name": short_name,
                "hw_model": hw_model,
                "role": role,
                "is_licensed": bool(is_licensed),
                "mac_address": mac_address,
                "primary_channel": primary_channel,
                "last_updated": last_updated,
            }

        conn.close()
        logging.info(f"Loaded {len(node_cache)} nodes into cache from database")


def _evict_stale_node_cache_entries() -> None:
    """Drop the least-recently-updated node_cache entries when it is full.

    Bounds process memory against a stream of attacker-chosen node/gateway IDs
    on the public broker (CWE-400/770). Entries are only a cache of node_info,
    so an evicted node simply reloads from the DB the next time it is seen.
    """
    global node_cache
    overflow = len(node_cache) - MAX_NODE_CACHE_SIZE
    if overflow < 0:
        return
    drop = overflow + _NODE_CACHE_EVICT_BATCH
    stale = sorted(node_cache.items(), key=lambda kv: kv[1].get("last_updated", 0.0))[
        :drop
    ]
    for nid, _ in stale:
        node_cache.pop(nid, None)
    logging.info(
        f"node_cache full (> {MAX_NODE_CACHE_SIZE}); evicted {len(stale)} "
        f"least-recently-updated entries"
    )


def update_node_cache(
    node_id: int,
    hex_id: str | None = None,
    long_name: str | None = None,
    short_name: str | None = None,
    hw_model: str | None = None,
    role: str | None = None,
    is_licensed: bool | None = None,
    mac_address: str | None = None,
    primary_channel: str | None = None,
) -> None:
    """Update both in-memory cache and database with node information."""
    global node_cache
    current_time = time.time()

    # Check if this is a new node (not in cache)
    is_new_node = node_id not in node_cache

    # Update in-memory cache
    if is_new_node:
        if len(node_cache) >= MAX_NODE_CACHE_SIZE:
            _evict_stale_node_cache_entries()
        node_cache[node_id] = {
            "hex_id": hex_id,
            "long_name": long_name,
            "short_name": short_name,
            "hw_model": hw_model,
            "role": role,
            "is_licensed": is_licensed,
            "mac_address": mac_address,
            "primary_channel": primary_channel,
            "last_updated": current_time,
        }
    else:
        # Update existing entry with new non-None values
        if hex_id is not None:
            node_cache[node_id]["hex_id"] = hex_id
        if long_name is not None:
            node_cache[node_id]["long_name"] = long_name
        if short_name is not None:
            node_cache[node_id]["short_name"] = short_name
        if hw_model is not None:
            node_cache[node_id]["hw_model"] = hw_model
        if role is not None:
            node_cache[node_id]["role"] = role
        if is_licensed is not None:
            node_cache[node_id]["is_licensed"] = is_licensed
        if mac_address is not None:
            node_cache[node_id]["mac_address"] = mac_address
        if primary_channel is not None:
            node_cache[node_id]["primary_channel"] = primary_channel
        node_cache[node_id]["last_updated"] = current_time

    # Update database using INSERT OR REPLACE to handle existing nodes
    with db_lock:
        conn = _db_connect(timeout=30.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        # Get existing values from database if node exists
        cursor.execute(
            "SELECT hex_id, long_name, short_name, hw_model, role, is_licensed, mac_address, primary_channel, first_seen FROM node_info WHERE node_id = ?",
            (node_id,),
        )
        existing = cursor.fetchone()

        if existing:
            # Node exists, merge values (keep existing values if new values are None)
            (
                existing_hex_id,
                existing_long_name,
                existing_short_name,
                existing_hw_model,
                existing_role,
                existing_is_licensed,
                existing_mac_address,
                existing_primary_channel,
                _first_seen,
            ) = existing
            final_hex_id = hex_id if hex_id is not None else existing_hex_id
            final_long_name = long_name if long_name is not None else existing_long_name
            final_short_name = (
                short_name if short_name is not None else existing_short_name
            )
            final_hw_model = hw_model if hw_model is not None else existing_hw_model
            final_role = role if role is not None else existing_role
            final_is_licensed = (
                is_licensed if is_licensed is not None else existing_is_licensed
            )
            final_mac_address = (
                mac_address if mac_address is not None else existing_mac_address
            )
            final_primary_channel = (
                primary_channel
                if primary_channel is not None
                else existing_primary_channel
            )

            cursor.execute(
                """
                UPDATE node_info
                SET hex_id = ?, long_name = ?, short_name = ?, hw_model = ?, role = ?,
                    is_licensed = ?, mac_address = ?, primary_channel = ?, last_updated = ?
                WHERE node_id = ?
            """,
                (
                    final_hex_id,
                    final_long_name,
                    final_short_name,
                    final_hw_model,
                    final_role,
                    final_is_licensed,
                    final_mac_address,
                    final_primary_channel,
                    current_time,
                    node_id,
                ),
            )

            logging.debug(
                f"Updated existing node in database: {node_id} ({_sanitize_for_log(final_hex_id)})"
            )
        else:
            # New node, insert it
            cursor.execute(
                """
                INSERT INTO node_info
                (node_id, hex_id, long_name, short_name, hw_model, role,
                 is_licensed, mac_address, primary_channel, first_seen, last_updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    node_id,
                    hex_id,
                    long_name,
                    short_name,
                    hw_model,
                    role,
                    is_licensed,
                    mac_address,
                    primary_channel,
                    current_time,
                    current_time,
                ),
            )

            logging.debug(
                f"Added new node to database: {node_id} ({_sanitize_for_log(hex_id)})"
            )

        conn.commit()
        conn.close()


def hex_id_to_numeric(hex_id: str) -> int | None:
    """Convert hex node ID (like '!abcdef12') to numeric ID."""
    if not hex_id or not isinstance(hex_id, str):
        return None

    # Remove the '!' prefix if present
    if hex_id.startswith("!"):
        hex_id = hex_id[1:]

    try:
        # Convert hex string to integer
        return int(hex_id, 16)
    except ValueError:
        return None


def get_node_display_name(node_id: int | None) -> str:
    """Get the best display name for a node ID, using cache if available."""
    if node_id is None:
        return "Unknown"

    if node_id in node_cache:
        cache_entry = node_cache[node_id]
        long_name = cache_entry.get("long_name")
        short_name = cache_entry.get("short_name")
        hex_id = cache_entry.get("hex_id")

        if long_name:
            return f"{long_name} ({hex_id or f'Node {node_id:08x}'})"
        elif short_name:
            return f"{short_name} ({hex_id or f'Node {node_id:08x}'})"
        elif hex_id:
            return f"{hex_id} (Node {node_id:08x})"

    # No cache entry
    return f"Node {node_id:08x}"


def get_gateway_display_name(gateway_hex_id: str) -> str:
    """Get the best display name for a gateway hex ID, using cache if available."""
    if not gateway_hex_id:
        return "N/A"

    # Try to convert hex ID to numeric and look up in cache
    numeric_id = hex_id_to_numeric(gateway_hex_id)
    if numeric_id and numeric_id in node_cache:
        cache_entry = node_cache[numeric_id]
        long_name = cache_entry.get("long_name")
        short_name = cache_entry.get("short_name")

        if long_name:
            return f"{long_name} ({gateway_hex_id})"
        elif short_name:
            return f"{short_name} ({gateway_hex_id})"

    # Fall back to just the hex ID
    return gateway_hex_id


def get_enum_name(
    enum_descriptor: Any, enum_value: int, unknown_prefix: str = "UNKNOWN"
) -> str:
    """Return a protobuf enum name for ``enum_value``.

    Args:
        enum_descriptor: Protobuf enum descriptor exposing ``values_by_number``.
        enum_value: Numeric enum value to resolve.
        unknown_prefix: Prefix used when the enum value is not present locally.

    Returns:
        The enum name if it exists locally, otherwise ``{unknown_prefix}_{enum_value}``.
    """
    if descriptor_value := enum_descriptor.values_by_number.get(enum_value):
        return descriptor_value.name
    return f"{unknown_prefix}_{enum_value}"


def log_packet_to_database(
    topic: str,
    service_envelope: Any | None,
    mesh_packet: Any | None,
    processed_successfully: bool = True,
    raw_service_envelope_data: bytes | None = None,
    parsing_error: str | None = None,
) -> None:
    """Log received packet to database for history tracking."""
    current_time = time.time()

    from_node_id = getattr(mesh_packet, "from", None) if mesh_packet else None
    to_node_id = getattr(mesh_packet, "to", None) if mesh_packet else None
    mesh_packet_id = getattr(mesh_packet, "id", None) if mesh_packet else None
    portnum = (
        mesh_packet.decoded.portnum
        if mesh_packet and hasattr(mesh_packet, "decoded")
        else None
    )
    portnum_name = (
        get_enum_name(portnums_pb2.PortNum.DESCRIPTOR, portnum)
        if portnum is not None
        else None
    )
    gateway_id = (
        getattr(service_envelope, "gateway_id", None) if service_envelope else None
    )
    channel_id = (
        getattr(service_envelope, "channel_id", None) if service_envelope else None
    )
    # Store rx_rssi/rx_snr exactly as parsed, even when a corrupt frame yields
    # garbage (e.g. rx_rssi -1386841926): packet_history is the faithful raw
    # record. Read-side aggregates filter with malla.utils.signal_quality.
    rssi = (
        getattr(mesh_packet, "rx_rssi", None)
        if mesh_packet and hasattr(mesh_packet, "rx_rssi")
        else None
    )
    snr = (
        getattr(mesh_packet, "rx_snr", None)
        if mesh_packet and hasattr(mesh_packet, "rx_snr")
        else None
    )
    hop_limit = getattr(mesh_packet, "hop_limit", None) if mesh_packet else None
    hop_start = getattr(mesh_packet, "hop_start", None) if mesh_packet else None
    payload_length = (
        len(mesh_packet.decoded.payload)
        if mesh_packet
        and hasattr(mesh_packet, "decoded")
        and hasattr(mesh_packet.decoded, "payload")
        else 0
    )
    raw_payload = (
        mesh_packet.decoded.payload
        if mesh_packet
        and hasattr(mesh_packet, "decoded")
        and hasattr(mesh_packet.decoded, "payload")
        else b""
    )

    # Extract message type from topic (e.g., 'e' for encrypted, 'c' for command, 'p' for position)
    message_type = None
    try:
        topic_parts = topic.split("/")
        if len(topic_parts) >= 4:
            message_type = topic_parts[3]  # Should be 'e', 'c', 'p', etc.
    except Exception:
        pass

    # Extract new MeshPacket fields
    via_mqtt = getattr(mesh_packet, "via_mqtt", None) if mesh_packet else None
    want_ack = getattr(mesh_packet, "want_ack", None) if mesh_packet else None
    priority = getattr(mesh_packet, "priority", None) if mesh_packet else None
    delayed = getattr(mesh_packet, "delayed", None) if mesh_packet else None
    # MeshPacket.channel is a local channel index only for plaintext packets;
    # encrypted MQTT packets carry a channel hash there, not an index, so we
    # leave the sender-local channel_index unset.
    channel_index = None
    rx_time = getattr(mesh_packet, "rx_time", None) if mesh_packet else None
    pki_encrypted = getattr(mesh_packet, "pki_encrypted", None) if mesh_packet else None
    next_hop = getattr(mesh_packet, "next_hop", None) if mesh_packet else None
    relay_node = getattr(mesh_packet, "relay_node", None) if mesh_packet else None
    tx_after = getattr(mesh_packet, "tx_after", None) if mesh_packet else None

    with db_lock:
        conn = _db_connect(timeout=30.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        from .database.backend import using_postgres

        packet_values = (
            current_time,
            topic,
            from_node_id,
            to_node_id,
            portnum,
            portnum_name,
            gateway_id,
            channel_id,
            mesh_packet_id,
            rssi,
            snr,
            hop_limit,
            hop_start,
            payload_length,
            raw_payload,
            processed_successfully,
            via_mqtt,
            want_ack,
            priority,
            delayed,
            channel_index,
            rx_time,
            pki_encrypted,
            next_hop,
            relay_node,
            tx_after,
            message_type,
            raw_service_envelope_data,
            parsing_error,
        )
        # Timescale routes the hypertable on observed_at before BEFORE INSERT
        # triggers run, so the partition key must be present in the INSERT.
        packet_id = None
        if using_postgres():
            cursor.execute(
                """
                INSERT INTO packet_history
                (timestamp, observed_at, topic, from_node_id, to_node_id, portnum, portnum_name,
                 gateway_id, channel_id, mesh_packet_id, rssi, snr, hop_limit, hop_start, payload_length,
                 raw_payload, processed_successfully, via_mqtt, want_ack, priority, delayed,
                 channel_index, rx_time, pki_encrypted, next_hop, relay_node, tx_after,
                 message_type, raw_service_envelope, parsing_error)
                VALUES (?, to_timestamp(?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (current_time, current_time, *packet_values[1:]),
            )
            inserted = cursor.fetchone()
            packet_id = int(inserted[0]) if inserted is not None else None
        else:
            cursor.execute(
                """
                INSERT INTO packet_history
                (timestamp, topic, from_node_id, to_node_id, portnum, portnum_name,
                 gateway_id, channel_id, mesh_packet_id, rssi, snr, hop_limit, hop_start, payload_length,
                 raw_payload, processed_successfully, via_mqtt, want_ack, priority, delayed,
                 channel_index, rx_time, pki_encrypted, next_hop, relay_node, tx_after,
                 message_type, raw_service_envelope, parsing_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                packet_values,
            )
            packet_id = cursor.lastrowid

        conn.commit()

        # Default path: packet_history is the queue, the worker fills derived
        # tables. Live decode stays optional and runs after the history commit
        # so a derived failure cannot roll back the raw archive.
        if packet_id is not None:
            from .derived_store import live_enabled, write_decoded_packet

            if live_enabled():
                try:
                    write_decoded_packet(
                        conn,
                        packet_id=int(packet_id),
                        timestamp=float(current_time),
                        from_node_id=from_node_id,
                        to_node_id=to_node_id,
                        gateway_id=gateway_id,
                        channel_id=channel_id,
                        mesh_packet_id=mesh_packet_id,
                        portnum=portnum,
                        portnum_name=portnum_name,
                        rssi=rssi,
                        snr=snr,
                        hop_limit=hop_limit,
                        hop_start=hop_start,
                        relay_node=relay_node,
                        payload_length=payload_length,
                        raw_payload=raw_payload,
                        processed_successfully=processed_successfully,
                    )
                    conn.commit()
                except Exception as derived_exc:  # noqa: BLE001
                    logging.warning("Derived history write failed: %s", derived_exc)

        conn.close()


def get_packet_history(
    limit: int = 100, node_id: int | None = None, portnum: int | None = None
) -> list[dict[str, Any]]:
    """Get recent packet history from ..database."""
    with db_lock:
        conn = _db_connect(timeout=30.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        query = "SELECT * FROM packet_history WHERE 1=1"
        params = []

        if node_id is not None:
            query += " AND from_node_id = ?"
            params.append(node_id)

        if portnum is not None:
            query += " AND portnum = ?"
            params.append(portnum)

        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        cursor.execute(query, params)
        rows = cursor.fetchall()
        conn.close()

        return rows


def cleanup_old_data() -> None:
    """Clean up old data from the database based on retention settings."""
    if DATA_RETENTION_HOURS <= 0:
        logging.debug("Data cleanup disabled (retention hours set to 0)")
        return

    logging.info(f"Data cleanup started for retention hours: {DATA_RETENTION_HOURS}")
    current_time = time.time()
    cutoff_time = current_time - (DATA_RETENTION_HOURS * 3600)

    packets_deleted = 0
    nodes_deleted = 0

    with db_lock:
        conn = _db_connect(timeout=30.0)
        # The DELETE over a multi-GB table competes with ingest and both
        # rollup refreshers; without an explicit busy_timeout the cleanup's
        # first BEGIN IMMEDIATE during a refresh chunk fails instantly instead
        # of waiting its turn (the 30 s connect timeout does not cover
        # statements issued later on the connection).
        conn.execute("PRAGMA busy_timeout=30000")
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        try:
            # Lockstep rollup prune: the rollup window shrinks with the packet
            # history in the SAME transaction, so readers never see a rollup
            # row whose source packets are already gone. Buckets containing
            # the cutoff are kept (same rule as the activity rollup prune).
            capture_rollups.prune_before(conn, cutoff_time)

            # Delete old packet history records
            cursor.execute(
                "DELETE FROM packet_history WHERE timestamp < ?", (cutoff_time,)
            )
            packets_deleted = cursor.rowcount

            from .derived_store import prune_derived

            prune_derived(conn)
            conn.commit()

            # Delete node_info records for nodes that haven't been seen recently
            # and have no packets in the packet_history table
            cursor.execute(
                """
                DELETE FROM node_info
                WHERE last_updated < ?
                AND node_id NOT IN (
                    SELECT DISTINCT from_node_id FROM packet_history WHERE from_node_id IS NOT NULL
                    UNION
                    SELECT DISTINCT to_node_id FROM packet_history WHERE to_node_id IS NOT NULL
                )
                """,
                (cutoff_time,),
            )
            nodes_deleted = cursor.rowcount

            # Keep the quarter-hour activity buckets in sync with the packets
            # just deleted, so the timeline never shows days whose source rows
            # are gone.
            buckets_deleted = activity_rollup.prune_before(
                cursor.connection, cutoff_time
            )

            conn.commit()

            if packets_deleted > 0 or nodes_deleted > 0 or buckets_deleted > 0:
                logging.info(
                    f"🧹 Cleaned up {packets_deleted} old packets, {nodes_deleted} unused nodes "
                    f"and {buckets_deleted} activity bucket rows "
                    f"older than {DATA_RETENTION_HOURS} hours"
                )
            else:
                logging.debug(
                    f"No data to clean up (retention: {DATA_RETENTION_HOURS} hours)"
                )

        except Exception as e:
            logging.error(f"Error during data cleanup: {e}")
            conn.rollback()
        finally:
            conn.close()


def cleanup_worker() -> None:
    """Worker function that runs cleanup periodically in a background thread."""
    logging.info("Cleanup worker thread started")

    # Run cleanup immediately on startup
    cleanup_old_data()
    from .derived_store import prune_derived

    try:
        prune_conn = _db_connect(timeout=30.0)
        try:
            prune_derived(prune_conn)
            prune_conn.commit()
        finally:
            prune_conn.close()
    except Exception as prune_exc:  # noqa: BLE001
        logging.warning("Derived retention prune failed: %s", prune_exc)

    # Then run cleanup every hour
    while not stop_cleanup.wait(3600):  # Wait for 1 hour or until stop signal
        cleanup_old_data()
        try:
            prune_conn = _db_connect(timeout=30.0)
            try:
                prune_derived(prune_conn)
                prune_conn.commit()
            finally:
                prune_conn.close()
        except Exception as prune_exc:  # noqa: BLE001
            logging.warning("Derived retention prune failed: %s", prune_exc)

    logging.info("Cleanup worker thread stopped")


def get_node_statistics() -> dict[str, Any]:
    """Get statistics about known nodes."""
    with db_lock:
        conn = _db_connect(timeout=30.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        # Total nodes
        cursor.execute("SELECT COUNT(*) FROM node_info")
        total_nodes = cursor.fetchone()[0]

        # Nodes with names
        cursor.execute("SELECT COUNT(*) FROM node_info WHERE long_name IS NOT NULL")
        nodes_with_long_names = cursor.fetchone()[0]

        # Recent packet senders (last 24 hours). Prefer the hour rollup so
        # this 60s log line does not scan packet_history under db_lock.
        hour_floor = int((time.time() - (24 * 3600)) // 3600)
        active_nodes_24h = None
        try:
            cursor.execute(
                """
                SELECT COUNT(DISTINCT node_id)
                FROM node_hour_rollup
                WHERE hour_epoch >= ?
                """,
                (hour_floor,),
            )
            active_nodes_24h = cursor.fetchone()[0]
        except Exception as rollup_exc:  # noqa: BLE001 - fall back to raw history
            logging.debug("node_hour_rollup 24h count unavailable: %s", rollup_exc)
        if active_nodes_24h is None:
            twenty_four_hours_ago = time.time() - (24 * 3600)
            cursor.execute(
                """
                SELECT COUNT(DISTINCT from_node_id)
                FROM packet_history
                WHERE timestamp > ? AND from_node_id IS NOT NULL
            """,
                (twenty_four_hours_ago,),
            )
            active_nodes_24h = cursor.fetchone()[0]

        # Total packets received. Use the AUTOINCREMENT high-water mark from
        # sqlite_sequence (O(1)) instead of COUNT(*) over the whole table, which
        # would scan all of packet_history while holding db_lock every minute and
        # stall packet ingestion as history grows. This is an upper bound; if row
        # deletion (data retention) is ever enabled it slightly overcounts, which
        # is acceptable for a log line.
        from .database.dialect import packet_history_seq_sql

        cursor.execute(packet_history_seq_sql())
        seq_row = cursor.fetchone()
        total_packets = seq_row[0] if seq_row else 0

        conn.close()

        return {
            "total_nodes": total_nodes,
            "nodes_with_long_names": nodes_with_long_names,
            "active_nodes_24h": active_nodes_24h,
            "total_packets": total_packets,
            "cache_size": len(node_cache),
        }


def format_hop_info(mesh_packet: Any) -> str:
    """Format hop information showing current hop limit and hops traveled."""
    hop_limit = getattr(mesh_packet, "hop_limit", 0)
    hop_start = getattr(mesh_packet, "hop_start", 0)

    if hop_start > 0:
        hops_traveled = hop_start - hop_limit
        if hops_traveled == 0:
            return f"direct (0 hops, TTL: {hop_limit}/{hop_start})"
        else:
            return f"{hops_traveled} hops (TTL: {hop_limit}/{hop_start})"
    else:
        # Fallback if hop_start is not available or is 0
        if hop_limit > 0:
            return f"TTL: {hop_limit} hops remaining"
        else:
            return "direct/unknown hops"


# --- MQTT Functions ---
def on_connect(
    client: mqtt.Client,
    userdata: Any,
    flags: dict[str, Any],
    rc: int,
    properties: Any | None = None,
) -> None:
    """Callback for when the client receives a CONNACK response from the server."""
    if rc == 0:
        logging.info(f"Connected successfully to MQTT Broker: {MQTT_BROKER_ADDRESS}")
        # Subscribe to the Meshtastic topics
        topic_to_subscribe = f"{MQTT_TOPIC_PREFIX}{MQTT_TOPIC_SUFFIX}"
        client.subscribe(topic_to_subscribe)
        logging.info(f"Subscribed to MQTT topic: {topic_to_subscribe}")
    else:
        logging.error(f"Failed to connect to MQTT Broker, return code {rc}")
        if rc == 3:
            logging.error("Connection refused: Server unavailable.")
        elif rc == 4:
            logging.error("Connection refused: Bad username or password.")
        elif rc == 5:
            logging.error("Connection refused: Not authorized.")
        else:
            logging.error("Connection refused: Unknown reason.")


def process_message(topic: str, payload: bytes) -> None:
    """Parse and store one MQTT PUBLISH.

    Kept separate from :func:`on_message` so packets buffered during startup
    migrations are replayed through exactly the same path as live ones.
    """
    # topic is attacker-influenced; sanitise before it ever hits a log line.
    safe_topic = _sanitize_for_log(topic)
    logging.debug(f"Received message on topic {safe_topic}: {len(payload)} bytes")

    # Reject oversized payloads before parsing or storing anything. A publisher
    # on the public broker must not be able to convert one PUBLISH into an
    # arbitrarily large protobuf parse and a durable DB blob (CWE-400/770).
    if len(payload) > MAX_MQTT_PAYLOAD_BYTES:
        logging.warning(
            f"Dropping oversized MQTT payload on topic {safe_topic}: "
            f"{len(payload)} bytes > {MAX_MQTT_PAYLOAD_BYTES} limit"
        )
        return

    # Skip JSON messages - we only want protobuf messages
    if "/json/" in topic:
        logging.debug(f"Skipping JSON message on topic {safe_topic}")
        return

    logging.debug(f"Processing protobuf message on topic {safe_topic}")

    # Always store the raw message data first, regardless of parsing success
    raw_service_envelope_data = payload
    service_envelope = None
    mesh_packet = None
    processed_successfully = False
    parsing_error = None

    # Extract message type from topic for logging
    message_type = None
    topic_parts = []
    try:
        topic_parts = topic.split("/")
        if len(topic_parts) >= 4:
            message_type = topic_parts[3]  # Should be 'e', 'c', 'p', etc.
            logging.debug(f"Message type from topic: {_sanitize_for_log(message_type)}")
    except Exception:
        pass

    try:
        # Attempt to parse the ServiceEnvelope
        service_envelope = mqtt_pb2.ServiceEnvelope()
        service_envelope.ParseFromString(payload)
        mesh_packet = service_envelope.packet

        from_node_id_numeric = getattr(mesh_packet, "from")
        to_node_id_numeric = mesh_packet.to

        # Try to decrypt the packet if it appears to be encrypted
        # Check if this is an UNKNOWN_APP packet that might be encrypted
        is_encrypted_packet = (
            hasattr(mesh_packet, "decoded")
            and mesh_packet.decoded.portnum == portnums_pb2.PortNum.UNKNOWN_APP
            and hasattr(mesh_packet, "encrypted")
            and mesh_packet.encrypted
        )

        if is_encrypted_packet:
            logging.debug(
                f"Attempting to decrypt UNKNOWN_APP packet {mesh_packet.id} from {from_node_id_numeric}"
            )

            # Extract channel name from topic if available (for key derivation)
            # Topic format: msh/region/gateway_id/message_type/channel_name/gateway_hex
            channel_name = ""
            try:
                if len(topic_parts) >= 5:
                    # The 5th part (index 4) might be channel name like "LongFast"
                    potential_channel = topic_parts[4]
                    if not potential_channel.startswith("!"):
                        channel_name = potential_channel
                        logging.debug(
                            f"Using channel name from topic: {_sanitize_for_log(channel_name)}"
                        )
            except Exception:
                pass

            # Try decryption with primary channel keys (most common case)
            decryption_successful = try_decrypt_mesh_packet(
                mesh_packet, channel_name=""
            )

            # If primary channel decryption failed and we have a channel name, try with channel-specific keys
            if not decryption_successful and channel_name:
                logging.debug(
                    f"Primary channel decryption failed, trying channel-specific keys for: {_sanitize_for_log(channel_name)}"
                )
                decryption_successful = try_decrypt_mesh_packet(
                    mesh_packet,
                    channel_name=channel_name,
                )

            if decryption_successful:
                logging.debug(
                    f"🔓 Successfully decrypted packet from {_sanitize_for_log(get_node_display_name(from_node_id_numeric))}"
                )
            else:
                logging.debug(
                    f"🔒 Could not decrypt packet {mesh_packet.id} from {from_node_id_numeric}"
                )

        # Update node cache with gateway hex ID if we can determine the numeric ID
        if service_envelope.gateway_id:
            gateway_numeric_id = hex_id_to_numeric(service_envelope.gateway_id)
            if gateway_numeric_id and gateway_numeric_id not in node_cache:
                # Add minimal entry for the gateway so we can track it
                update_node_cache(
                    node_id=gateway_numeric_id, hex_id=service_envelope.gateway_id
                )

        # Process different packet types
        if mesh_packet.decoded.portnum == portnums_pb2.PortNum.TEXT_MESSAGE_APP:
            text_content = mesh_packet.decoded.payload.decode("utf-8", errors="replace")
            from_node_display = _sanitize_for_log(
                get_node_display_name(from_node_id_numeric)
            )
            to_node_display = (
                _sanitize_for_log(get_node_display_name(to_node_id_numeric))
                if to_node_id_numeric != 0 and to_node_id_numeric != 0xFFFFFFFF
                else "Broadcast"
            )

            # Build flags display
            flags = []
            if getattr(mesh_packet, "via_mqtt", False):
                flags.append("via MQTT")
            if getattr(mesh_packet, "want_ack", False):
                flags.append("want ACK")
            if getattr(mesh_packet, "pki_encrypted", False):
                flags.append("PKI encrypted")

            flags_str = f" ({', '.join(flags)})" if flags else ""

            logging.debug(
                f"💬 Text message from {from_node_display} to {to_node_display}{flags_str}: {_sanitize_for_log(text_content, limit=50)}"
            )
            processed_successfully = True

        elif mesh_packet.decoded.portnum == portnums_pb2.PortNum.POSITION_APP:
            position_data = mesh_pb2.Position()
            position_data.ParseFromString(mesh_packet.decoded.payload)

            lat = position_data.latitude_i / 1e7
            lon = position_data.longitude_i / 1e7
            alt = position_data.altitude

            from_node_display = _sanitize_for_log(
                get_node_display_name(from_node_id_numeric)
            )
            via_mqtt_str = (
                " (via MQTT)" if getattr(mesh_packet, "via_mqtt", False) else ""
            )
            logging.debug(
                f"📍 Position from {from_node_display}{via_mqtt_str}: {lat:.5f}, {lon:.5f} (alt: {alt}m)"
            )
            processed_successfully = True

        elif mesh_packet.decoded.portnum == portnums_pb2.PortNum.NODEINFO_APP:
            user = mesh_pb2.User()
            user.ParseFromString(mesh_packet.decoded.payload)

            node_id_from_payload = user.id
            long_name = user.long_name
            short_name = user.short_name

            hw_model_enum = user.hw_model
            hw_model_str = get_enum_name(
                mesh_pb2.HardwareModel.DESCRIPTOR, hw_model_enum
            ).replace("UNSET", "Unknown")

            role_enum = user.role
            role_str = get_enum_name(
                config_pb2.Config.DeviceConfig.Role.DESCRIPTOR, role_enum
            )

            # Update node cache with received nodeinfo
            mac_address = (
                user.macaddr.hex(":")
                if hasattr(user, "macaddr") and user.macaddr
                else None
            )
            update_node_cache(
                node_id=from_node_id_numeric,
                hex_id=node_id_from_payload,
                long_name=long_name if long_name else None,
                short_name=short_name if short_name else None,
                hw_model=hw_model_str,
                role=role_str,
                is_licensed=user.is_licensed,
                mac_address=mac_address,
                primary_channel=service_envelope.channel_id
                if service_envelope
                else None,
            )

            from_node_display = _sanitize_for_log(
                get_node_display_name(from_node_id_numeric)
            )
            via_mqtt_str = (
                " (via MQTT)" if getattr(mesh_packet, "via_mqtt", False) else ""
            )
            logging.debug(
                f"ℹ️ NodeInfo for {_sanitize_for_log(node_id_from_payload)} from {from_node_display}{via_mqtt_str}: {_sanitize_for_log(long_name or short_name or 'No name')}"
            )
            processed_successfully = True

        elif mesh_packet.decoded.portnum == portnums_pb2.PortNum.TELEMETRY_APP:
            telemetry_data = telemetry_pb2.Telemetry()
            telemetry_data.ParseFromString(mesh_packet.decoded.payload)

            from_node_display = _sanitize_for_log(
                get_node_display_name(from_node_id_numeric)
            )
            via_mqtt_str = (
                " (via MQTT)" if getattr(mesh_packet, "via_mqtt", False) else ""
            )

            if telemetry_data.HasField("device_metrics"):
                metrics = telemetry_data.device_metrics
                battery = (
                    f"{metrics.battery_level}%"
                    if metrics.HasField("battery_level")
                    else "N/A"
                )
                voltage = (
                    f"{metrics.voltage / 1000.0:.2f}V"
                    if metrics.HasField("voltage")
                    else "N/A"
                )
                logging.debug(
                    f"📊 Device telemetry from {from_node_display}{via_mqtt_str}: Battery {battery}, Voltage {voltage}"
                )
            elif telemetry_data.HasField("environment_metrics"):
                metrics = telemetry_data.environment_metrics
                temp = (
                    f"{metrics.temperature:.1f}°C"
                    if metrics.HasField("temperature")
                    else "N/A"
                )
                humidity = (
                    f"{metrics.relative_humidity:.1f}%"
                    if metrics.HasField("relative_humidity")
                    else "N/A"
                )
                logging.debug(
                    f"📊 Environment telemetry from {from_node_display}{via_mqtt_str}: Temp {temp}, Humidity {humidity}"
                )
            else:
                logging.debug(
                    f"📊 Telemetry from {from_node_display}{via_mqtt_str}: Unknown type"
                )

            processed_successfully = True

        elif mesh_packet.decoded.portnum == portnums_pb2.PortNum.MAP_REPORT_APP:
            # Official /2/map/ reports are unencrypted ServiceEnvelopes.
            # Decode MapReport so node_info gets names/hardware even when the
            # node never sent NODEINFO_APP. Firmware stays on the map_report
            # history table when that flag is on.
            from_node_display = _sanitize_for_log(
                get_node_display_name(from_node_id_numeric)
            )
            via_mqtt_str = (
                " (via MQTT)" if getattr(mesh_packet, "via_mqtt", False) else ""
            )
            try:
                report = mqtt_pb2.MapReport()
                report.ParseFromString(mesh_packet.decoded.payload)
                hw_model_str = get_enum_name(
                    mesh_pb2.HardwareModel.DESCRIPTOR, report.hw_model
                ).replace("UNSET", "Unknown")
                role_str = get_enum_name(
                    config_pb2.Config.DeviceConfig.Role.DESCRIPTOR, report.role
                )
                update_node_cache(
                    node_id=from_node_id_numeric,
                    hex_id=f"!{int(from_node_id_numeric):08x}",
                    long_name=report.long_name or None,
                    short_name=report.short_name or None,
                    hw_model=hw_model_str,
                    role=role_str,
                    primary_channel=service_envelope.channel_id
                    if service_envelope
                    else None,
                )
            except Exception as map_exc:  # noqa: BLE001
                logging.debug("MAP_REPORT decode failed: %s", map_exc)

            logging.debug(
                f"🗺️ MAP_REPORT from {from_node_display}{via_mqtt_str}: {len(mesh_packet.decoded.payload)} bytes"
            )

            processed_successfully = True

        else:
            port_name = get_enum_name(
                portnums_pb2.PortNum.DESCRIPTOR, mesh_packet.decoded.portnum
            )
            from_node_display = _sanitize_for_log(
                get_node_display_name(from_node_id_numeric)
            )
            via_mqtt_str = (
                " (via MQTT)" if getattr(mesh_packet, "via_mqtt", False) else ""
            )

            # If this is still UNKNOWN_APP after decryption attempt, note it
            if mesh_packet.decoded.portnum == portnums_pb2.PortNum.UNKNOWN_APP:
                if is_encrypted_packet:
                    logging.debug(
                        f"🔒 Encrypted packet {port_name} from {from_node_display}{via_mqtt_str} (decryption failed)"
                    )
                else:
                    logging.debug(
                        f"📦 Unknown packet type {port_name} from {from_node_display}{via_mqtt_str}"
                    )
            else:
                logging.debug(
                    f"📦 Packet type {port_name} from {from_node_display}{via_mqtt_str}: {len(mesh_packet.decoded.payload) if hasattr(mesh_packet.decoded, 'payload') else 0} bytes"
                )
            processed_successfully = True

    except UnicodeDecodeError as e:
        parsing_error = f"Unicode decode error: {str(e)}"
        logging.warning(
            f"Could not decode payload as UTF-8 on topic {_sanitize_for_log(topic)}: {e}"
        )
    except Exception as e:
        parsing_error = f"Parsing error: {str(e)}"
        logging.error(
            f"Error processing MQTT protobuf message on topic {_sanitize_for_log(topic)}: {e}"
        )
        logging.debug(f"Raw payload length: {len(payload)} bytes")

    # Always log packet to database, regardless of parsing success
    try:
        log_packet_to_database(
            topic,
            service_envelope,
            mesh_packet,
            processed_successfully,
            raw_service_envelope_data,
            parsing_error,
        )
    except Exception as db_error:
        logging.error(f"Failed to log packet to database: {db_error}")

    # Log statistics for different message types
    if message_type and processed_successfully:
        if message_type == "e":
            logging.debug("📧 Processed encrypted message")
        elif message_type == "c":
            logging.debug("⚙️ Processed command message")
        elif message_type == "p":
            logging.debug("📍 Processed position message")
        else:
            logging.debug(
                f"📦 Processed message type: {_sanitize_for_log(message_type)}"
            )


def on_message(client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
    """Callback for when a PUBLISH message is received from the server.

    While the daemon is still bringing the database up to date (write-locking
    migrations), payloads are queued in memory instead of being dropped; the
    main thread replays them once the database is ready.
    """
    # Reject oversized payloads before they enter the startup buffer. The
    # buffer bounds entry count, not bytes, so checking only at drain time
    # would let a publisher fill memory with a few huge PUBLISHes.
    if len(msg.payload) > MAX_MQTT_PAYLOAD_BYTES:
        process_message(msg.topic, msg.payload)
        return
    if ingest_buffer.append(msg.topic, msg.payload):
        return
    process_message(msg.topic, msg.payload)


def on_disconnect(
    client: mqtt.Client,
    userdata: Any,
    flags: dict[str, Any] | None,
    rc: int,
    properties: Any | None = None,
) -> None:
    """Callback for when the client disconnects from the broker."""
    logging.info(f"Disconnected from MQTT Broker with result code {rc}")
    if rc != 0:
        logging.error("Unexpected MQTT disconnection. Will attempt to reconnect.")

        # Implement exponential backoff retry logic
        max_retries = 10
        base_delay = 1  # Start with 1 second
        max_delay = 60  # Cap at 60 seconds

        for attempt in range(max_retries):
            delay = min(base_delay * (2**attempt), max_delay)
            logging.info(
                f"Reconnection attempt {attempt + 1}/{max_retries} in {delay} seconds..."
            )
            time.sleep(delay)

            try:
                logging.info(
                    f"Attempting to reconnect to MQTT broker at {MQTT_BROKER_ADDRESS}:{MQTT_PORT}..."
                )
                client.reconnect()
                logging.info("Successfully reconnected to MQTT broker")
                return
            except ConnectionRefusedError:
                logging.warning(
                    f"Reconnection attempt {attempt + 1} failed: Connection refused"
                )
            except socket.gaierror:
                logging.warning(
                    f"Reconnection attempt {attempt + 1} failed: Cannot resolve hostname"
                )
            except Exception as e:
                logging.warning(f"Reconnection attempt {attempt + 1} failed: {e}")

        logging.error(f"Failed to reconnect after {max_retries} attempts. Giving up.")
    else:
        logging.info("Clean disconnection from MQTT broker")


# --- Main ---
def main() -> None:
    """Main function to start the MQTT client."""
    logging.info("Starting Meshtastic MQTT to SQLite capture tool...")

    # Initialize database and load node cache
    logging.info("Initializing database...")
    startup_step_start = time.time()
    from .database.backend import using_postgres

    while True:
        try:
            capture_startup.init_database(DATABASE_FILE, lock=db_lock)
            break
        except (TimeoutError, sqlite3.OperationalError) as exc:
            if using_postgres():
                logging.error(
                    "Database schema migration failed: %s; retrying in 5s", exc
                )
                time.sleep(5)
                continue
            logging.error("Database schema migration failed: %s", exc)
            logging.error(
                "Another process may be migrating this database. Retry after it "
                "finishes, or run 'malla-migrate' to see the pending work."
            )
            raise SystemExit(2) from exc
        except Exception as exc:  # noqa: BLE001 - postgres recovery must not exit
            if not using_postgres():
                raise
            logging.error("Database schema migration failed: %s; retrying in 5s", exc)
            time.sleep(5)
    logging.info(
        "Database initialization step finished in %.3fs",
        time.time() - startup_step_start,
    )
    startup_step_start = time.time()
    load_node_cache()
    logging.info(
        "Node cache load step finished in %.3fs", time.time() - startup_step_start
    )

    # From here on packets are queued in memory until the database is fully
    # migrated, so the broker never sees a slow consumer and nothing published
    # during the write-locking migrations is lost.
    ingest_buffer.start()

    # Initialize MQTT Client
    mqtt_client = mqtt.Client(
        CallbackAPIVersion.VERSION2, client_id=MQTT_CLIENT_ID or ""
    )

    if MQTT_CLIENT_ID:
        logging.info(f"Using configured MQTT client ID: {MQTT_CLIENT_ID}")
    else:
        logging.info("Using randomly generated MQTT client ID")

    if MQTT_USERNAME:
        mqtt_client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)

    mqtt_client.on_connect = on_connect
    mqtt_client.on_message = on_message
    mqtt_client.on_disconnect = on_disconnect  # type: ignore[assignment]

    # Attempt to connect
    try:
        logging.info(
            f"Connecting to MQTT broker at {MQTT_BROKER_ADDRESS}:{MQTT_PORT}..."
        )
        mqtt_client.connect(MQTT_BROKER_ADDRESS, MQTT_PORT, 60)
    except ConnectionRefusedError:
        logging.error(
            f"Connection to MQTT broker {MQTT_BROKER_ADDRESS}:{MQTT_PORT} refused. Check address/port and broker status."
        )
        return
    except socket.gaierror:
        logging.error(
            f"Cannot resolve hostname for MQTT broker: {MQTT_BROKER_ADDRESS}. Check DNS or network."
        )
        return
    except Exception as e:
        logging.error(f"Failed to connect to MQTT broker: {e}")
        return

    # Start the MQTT client loop
    mqtt_client.loop_start()
    logging.info("MQTT client loop started; packets are buffered while migrations run")

    # Write-locking migrations (index builds) and their siblings need no
    # concurrent writers; packets received meanwhile sit in ingest_buffer.
    migrations_started = time.time()
    while True:
        try:
            capture_startup.run_write_locking_migrations(DATABASE_FILE, lock=db_lock)
            break
        except (TimeoutError, sqlite3.OperationalError) as exc:
            if using_postgres():
                logging.error(
                    "Write-locking database migration failed: %s; retrying in 5s",
                    exc,
                )
                time.sleep(5)
                continue
            logging.error("Write-locking database migration failed: %s", exc)
            logging.error(
                "Another process may be migrating this database. Retry after it "
                "finishes, or run 'malla-migrate' to see the pending work."
            )
            raise SystemExit(2) from exc
        except Exception as exc:  # noqa: BLE001 - postgres recovery must not exit
            if not using_postgres():
                raise
            logging.error(
                "Write-locking database migration failed: %s; retrying in 5s", exc
            )
            time.sleep(5)
    drained = ingest_buffer.drain(process_message)
    logging.info(
        "Startup migrations finished in %.3fs; processed %s buffered packets",
        time.time() - migrations_started,
        drained,
    )
    if ingest_buffer.dropped:
        logging.error(
            "%s packets were dropped: need a larger ingest buffer or faster migrations",
            ingest_buffer.dropped,
        )

    # DERIVED migrations only touch stored rows, so they run in the background
    # while packets are ingested normally from here on.
    capture_startup.start_background_migrations(DATABASE_FILE)

    # Print initial statistics
    try:
        stats = get_node_statistics()
        logging.info(
            f"Database stats: {stats['total_nodes']} nodes, {stats['total_packets']} packets, {stats['active_nodes_24h']} active nodes (24h)"
        )
    except Exception as stats_exc:  # noqa: BLE001 - stay up across DB recovery
        logging.warning("Initial database stats unavailable: %s", stats_exc)

    # Start the cleanup thread
    global cleanup_thread
    stop_cleanup.clear()
    cleanup_thread = threading.Thread(target=cleanup_worker, daemon=True)
    cleanup_thread.start()
    logging.info("Data cleanup thread started.")

    from .derived_store import run_derived_worker

    global derived_thread
    stop_derived.clear()
    derived_thread = threading.Thread(
        target=run_derived_worker,
        args=(stop_derived, lambda: _db_connect(timeout=60.0)),
        daemon=True,
        name="malla-derived-worker",
    )
    derived_thread.start()

    try:
        # Keep the main thread alive
        optimize_interval = 3600  # refresh query-planner stats hourly
        last_optimize = time.time()
        while True:
            time.sleep(60)  # Print stats every minute
            try:
                stats = get_node_statistics()
                logging.info(
                    f"Stats: {stats['total_nodes']} nodes, {stats['total_packets']} packets, {stats['active_nodes_24h']} active (24h)"
                )
            except Exception as stats_exc:  # noqa: BLE001 - DB recovery must not exit
                logging.warning("Database stats unavailable: %s", stats_exc)

            # Buckets complete every 15 minutes; normally this is one MAX() on
            # a small table and returns immediately.
            try:
                built = capture_startup.refresh_activity_buckets(
                    DATABASE_FILE, lock=db_lock
                )
                if built:
                    logging.debug("Built %s activity bucket rows", built)
            except Exception as exc:  # noqa: BLE001 - never break the loop
                logging.warning("Activity bucket refresh failed: %s", exc)

            # A long WAL forces long checkpoints, and a long checkpoint is the
            # window in which a fresh reader in the web workers can observe a
            # transiently inconsistent WAL-index ("malformed" false positive).
            # Checkpointing every minute keeps each pass short. PASSIVE never
            # blocks writers; readers that race it simply see the pre-checkpoint
            # frame layout and retry their shm read on the next connection.
            try:
                from .database.backend import using_postgres

                if not using_postgres():
                    with db_lock:
                        ckpt_conn = sqlite3.connect(DATABASE_FILE, timeout=5.0)
                        try:
                            ckpt_conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                        finally:
                            ckpt_conn.close()
            except sqlite3.Error as exc:
                logging.debug("WAL checkpoint skipped: %s", exc)

            # Retry DERIVED migrations that failed at boot (a killed ANALYZE, a
            # busy database): the pending checks are cheap, and without this
            # slot a boot-time failure would warn once and never re-run.
            capture_startup.retry_derived_migrations(DATABASE_FILE)

            # Periodic rollup refresh, on the same 60s cadence as the stats
            # line. The capture daemon is the primary rollup refresher; the
            # web app additionally runs a budgeted boot chunk plus its own
            # low-priority refresher - dual runners are safe because every
            # rollup write is idempotent on its natural keys.
            if capture_rollups.refresh_enabled():
                try:
                    rollup_conn = _db_connect(timeout=60.0)
                    rollup_conn.execute("PRAGMA busy_timeout=30000")
                    try:
                        rollup_stats = capture_rollups.refresh(rollup_conn)
                        if any(rollup_stats.values()):
                            logging.debug("Rollup refresh: %s", rollup_stats)
                    finally:
                        rollup_conn.close()
                except Exception as rollup_exc:  # noqa: BLE001
                    logging.warning("Rollup refresh failed: %s", rollup_exc)

            # Periodically refresh query-planner statistics so the planner keeps
            # choosing index-based plans as packet_history grows. PRAGMA optimize
            # is bounded by the analysis_limit set on the connection and only
            # re-analyzes indexes that changed enough to matter, so it usually
            # does little. It runs on its own connection WITHOUT db_lock so its
            # sampling never stalls packet ingestion; WAL plus busy_timeout make
            # its brief final stats write safe alongside concurrent inserts.
            now = time.time()
            if now - last_optimize >= optimize_interval:
                try:
                    from .database.backend import using_postgres

                    if not using_postgres():
                        opt_conn = sqlite3.connect(DATABASE_FILE, timeout=60.0)
                        opt_conn.execute("PRAGMA busy_timeout=30000")
                        opt_conn.execute("PRAGMA analysis_limit=1000")
                        opt_conn.execute("PRAGMA optimize")
                        opt_conn.close()
                        logging.debug("Ran PRAGMA optimize to refresh planner stats")
                except Exception as exc:  # noqa: BLE001
                    logging.warning("PRAGMA optimize failed: %s", exc)
                last_optimize = now
    except KeyboardInterrupt:
        logging.info("Script interrupted by user. Shutting down...")
    finally:
        # Signal cleanup thread to stop
        stop_cleanup.set()
        stop_derived.set()

        # Wait for cleanup thread to finish (with timeout)
        if cleanup_thread and cleanup_thread.is_alive():
            logging.info("Waiting for cleanup thread to finish...")
            cleanup_thread.join(timeout=5)
            if cleanup_thread.is_alive():
                logging.warning("Cleanup thread did not finish gracefully")
        if derived_thread and derived_thread.is_alive():
            derived_thread.join(timeout=5)

        logging.info("Stopping MQTT client loop...")
        mqtt_client.loop_stop()
        logging.info("Disconnecting from MQTT broker...")
        mqtt_client.disconnect()
        logging.info("Meshtastic MQTT to SQLite capture tool stopped.")


if __name__ == "__main__":
    main()
