"""
Packet-related routes for the Meshtastic Mesh Health Web UI
"""

import logging
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, render_template, request
from meshtastic import mesh_pb2
from meshtastic.protobuf import mesh_beacon_pb2, telemetry_pb2

from ..database.connection import get_db_connection

# Import from the new modular architecture
from ..database.repositories import LocationRepository, NodeRepository, PacketRepository
from ..models.traceroute import TraceroutePacket
from ..utils.node_utils import convert_node_id, get_bulk_node_names
from ..utils.telemetry_fields import telemetry_rows
from ..utils.traceroute_graph import build_combined_traceroute_graph

logger = logging.getLogger(__name__)

packet_bp = Blueprint("packet", __name__)

# Portnums whose payload is UTF-8 text rather than a protobuf message.
_TEXT_PORTNUMS = frozenset({"TEXT_MESSAGE_APP", "ALERT_APP", "REPLY_APP"})


def _packet_enum_name(enum_wrapper: Any, value: Any) -> str | None:
    """Name a MeshPacket enum value, or None when absent/unknown."""
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    try:
        return enum_wrapper.Name(value)
    except ValueError:
        return None


def sort_receptions_for_display(
    receptions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Sort receptions for display on the packet detail page.

    Ordering:
    - First by hop_count (ascending), with unknown hop_count at the end
    - Then by receiving gateway_id (alphabetically, with None/unknown last)
    - Then by relay_node value (ascending), with unknown relay_node at the end
    - Finally by timestamp (ascending), with unknown timestamp at the end
    """

    def _sort_key(
        reception: dict[str, Any],
    ) -> tuple[bool, int, bool, str, bool, int, bool, float]:
        hop_count = reception.get("hop_count")
        hop_is_unknown = not isinstance(hop_count, int)
        hop_sort = hop_count if isinstance(hop_count, int) else 0

        gateway_id = reception.get("gateway_id")
        gateway_is_unknown = not (isinstance(gateway_id, str) and gateway_id)
        gateway_sort = gateway_id if isinstance(gateway_id, str) and gateway_id else ""

        relay_node = reception.get("relay_node")
        relay_is_unknown = not isinstance(relay_node, int)
        relay_sort = relay_node if isinstance(relay_node, int) else 0

        timestamp = reception.get("timestamp")
        timestamp_is_unknown = not isinstance(timestamp, (int, float))
        timestamp_sort = (
            float(timestamp) if isinstance(timestamp, (int, float)) else 0.0
        )

        return (
            hop_is_unknown,
            hop_sort,
            gateway_is_unknown,
            gateway_sort,
            relay_is_unknown,
            relay_sort,
            timestamp_is_unknown,
            timestamp_sort,
        )

    return sorted(receptions, key=_sort_key)


def _reception_clauses(filters: dict[str, Any], params: list[Any]) -> list[str]:
    """SQL fragments matching the packets-list membership filters.

    The grouped badge counts rows after every list filter; the expansion must
    apply the same clauses or the badge and the expanded receptions disagree.
    """
    clauses: list[str] = []

    def add(clause: str, value: Any) -> None:
        clauses.append(clause)
        params.append(value)

    if filters.get("since") is not None:
        add("timestamp >= ?", filters["since"])
    if filters.get("until") is not None:
        add("timestamp <= ?", filters["until"])
    if filters.get("gateway_id"):
        add("gateway_id = ?", filters["gateway_id"])
    if filters.get("portnum_name"):
        add("portnum_name = ?", filters["portnum_name"])
    if filters.get("primary_channel"):
        add("channel_id = ?", filters["primary_channel"])
    if filters.get("min_rssi") is not None:
        add("rssi >= ?", filters["min_rssi"])
    if filters.get("max_rssi") is not None:
        add("rssi <= ?", filters["max_rssi"])
    if filters.get("hop_count") is not None:
        add("(hop_start - hop_limit) = ?", filters["hop_count"])
    if filters.get("from_node") is not None:
        add("from_node_id = ?", filters["from_node"])
    if filters.get("to_node") is not None:
        add("to_node_id = ?", filters["to_node"])
    if filters.get("exclude_from") is not None:
        add("from_node_id != ?", filters["exclude_from"])
    if filters.get("exclude_to") is not None:
        add("to_node_id != ?", filters["exclude_to"])
    search = filters.get("search")
    if search:
        clauses.append(
            "(portnum_name LIKE ? OR gateway_id LIKE ? OR channel_id LIKE ?"
            " OR CAST(from_node_id AS TEXT) LIKE ?"
            " OR CAST(to_node_id AS TEXT) LIKE ?)"
        )
        params.extend([f"%{search}%"] * 5)
    return clauses


def get_packet_details(
    packet_id: int,
    reception_filters: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Get comprehensive details for a specific packet including all receptions.

    ``reception_filters`` (``since``/``until`` epoch seconds, ``gateway_id``,
    ``portnum_name``) narrows the correlated receptions to the page's active
    grouped query: the grouped badge counts only rows matching those, so the
    expansion must ask with the same membership or the counts disagree.
    """
    logger.info(f"Getting packet details for packet {packet_id}")

    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        has_envelope_col = PacketRepository.has_raw_service_envelope_column(cursor)

        # Get the main packet information
        env_col = ", raw_service_envelope" if has_envelope_col else ""
        cursor.execute(
            f"""
            SELECT
                id, timestamp, from_node_id, to_node_id, portnum, portnum_name,
                gateway_id, channel_id, mesh_packet_id, rssi, snr, hop_limit, hop_start,
                payload_length, processed_successfully, raw_payload,
                via_mqtt, want_ack, priority, delayed, channel_index, rx_time,
                pki_encrypted, next_hop, relay_node, tx_after{env_col}
            FROM packet_history
            WHERE id = ?
        """,
            (packet_id,),
        )

        packet_row = cursor.fetchone()
        if not packet_row:
            logger.warning(f"Packet {packet_id} not found")
            conn.close()
            return None

        packet = dict(packet_row)
        PacketRepository.hydrate_packet_envelope(packet)

        # Add derived fields
        packet["timestamp_str"] = datetime.fromtimestamp(
            packet["timestamp"], UTC
        ).strftime("%Y-%m-%d %H:%M:%S UTC")
        packet["hop_count"] = (
            (packet["hop_start"] - packet["hop_limit"])
            if packet["hop_start"] is not None and packet["hop_limit"] is not None
            else None
        )
        packet["has_payload"] = packet["payload_length"] > 0
        packet["success"] = packet["processed_successfully"]
        packet["transport_mechanism_name"] = _packet_enum_name(
            mesh_pb2.MeshPacket.TransportMechanism,
            packet.get("transport_mechanism"),
        )
        packet["ack_proof_status_name"] = _packet_enum_name(
            mesh_pb2.MeshPacket.AckProofStatus,
            packet.get("ack_proof_status"),
        )

        # Ensure mesh_packet_id is an integer for template formatting
        if packet["mesh_packet_id"] is not None:
            try:
                packet["mesh_packet_id"] = int(packet["mesh_packet_id"])
            except (ValueError, TypeError):
                packet["mesh_packet_id"] = None

        # mesh_packet_id 0 is the "unset" sentinel: no real mesh packet
        # carries it, but databases accumulate many such rows. Correlating
        # receptions on it would merge every zero-id row into one giant
        # reception list (issue #146), so treat it as missing and fall back
        # to time-based correlation below.
        if packet["mesh_packet_id"] == 0:
            packet["mesh_packet_id"] = None

        # Get node names
        node_ids = [packet["from_node_id"], packet["to_node_id"]]
        node_ids = [nid for nid in node_ids if nid]

        # Also collect gateway IDs that look like node IDs (start with !)
        gateway_ids = set()
        if packet["gateway_id"] and packet["gateway_id"].startswith("!"):
            gateway_ids.add(packet["gateway_id"])

        node_names = get_bulk_node_names(node_ids)
        packet["from_node_name"] = node_names.get(packet["from_node_id"], "Unknown")
        packet["to_node_name"] = node_names.get(packet["to_node_id"], "Unknown")

        # Collect all relay candidate requests for batching
        # Format: list of (gateway_node_id, relay_last_byte, target_dict, is_main_packet)
        relay_requests = []

        # Add main packet relay request
        packet_relay_node = packet.get("relay_node")
        if packet_relay_node and packet_relay_node != 0:
            packet["relay_hex"] = f"{packet_relay_node & 0xFF:02x}"
            if packet.get("gateway_id") and packet["gateway_id"].startswith("!"):
                try:
                    gateway_node_id = convert_node_id(packet["gateway_id"])
                    relay_requests.append(
                        (gateway_node_id, packet_relay_node & 0xFF, packet, True)
                    )
                except ValueError as e:
                    logger.warning(
                        f"Failed to convert gateway_id for packet: {packet.get('gateway_id')}: {e}"
                    )
                    packet["relay_candidates"] = []
            else:
                packet["relay_candidates"] = []
        else:
            packet["relay_hex"] = None
            packet["relay_candidates"] = []

        # Find all receptions of the same packet using mesh_packet_id (preferred) or fallback to time-based
        receptions: list[dict[str, Any]] = []
        if packet["mesh_packet_id"] is not None:
            # Use mesh_packet_id for accurate correlation
            receipt_where = "WHERE mesh_packet_id = ? AND id != ?"
            receipt_params: list[Any] = [packet["mesh_packet_id"], packet_id]
            filters = reception_filters or {}
            clauses = _reception_clauses(filters, receipt_params)
            if clauses:
                receipt_where += " AND " + " AND ".join(clauses)
            cursor.execute(
                f"""
                SELECT
                    id, timestamp, gateway_id, channel_id, rssi, snr, hop_limit, hop_start,
                    payload_length, processed_successfully,
                    raw_payload, from_node_id, to_node_id, portnum, portnum_name, relay_node,
                    mesh_packet_id
                FROM packet_history
                {receipt_where}
                ORDER BY timestamp ASC
            """,
                receipt_params,
            )

            logger.info(
                f"Correlating packets using mesh_packet_id: {packet['mesh_packet_id']}"
            )
        else:
            # Fallback to time-based correlation for older packets without
            # (integer) mesh_packet_id: honour the same reception filters so
            # both correlation paths stay in parity with the grouped counts.
            time_window = 2
            receipt_where = (
                "WHERE from_node_id = ? AND timestamp BETWEEN ? AND ?"
                " AND portnum = ? AND id != ?"
            )
            receipt_params = [
                packet["from_node_id"],
                packet["timestamp"] - time_window,
                packet["timestamp"] + time_window,
                packet["portnum"],
                packet_id,
            ]
            filters = dict(reception_filters or {})
            clauses = _reception_clauses(filters, receipt_params)
            if clauses:
                receipt_where += " AND " + " AND ".join(clauses)
            cursor.execute(
                f"""
                SELECT
                    id, timestamp, gateway_id, channel_id, rssi, snr, hop_limit, hop_start,
                    payload_length, processed_successfully,
                    raw_payload, from_node_id, to_node_id, portnum, portnum_name, relay_node,
                    mesh_packet_id
                FROM packet_history
                {receipt_where}
                ORDER BY timestamp ASC
            """,
                receipt_params,
            )

            logger.info(
                f"Correlating packets using time-based fallback (±{time_window}s)"
            )

        for row in cursor.fetchall():
            reception = dict(row)
            reception["timestamp_str"] = datetime.fromtimestamp(
                reception["timestamp"], UTC
            ).strftime("%Y-%m-%d %H:%M:%S UTC")
            reception["hop_count"] = (
                (reception["hop_start"] - reception["hop_limit"])
                if reception["hop_start"] is not None
                and reception["hop_limit"] is not None
                else None
            )
            reception["time_diff"] = reception["timestamp"] - packet["timestamp"]
            receptions.append(reception)

            # Collect gateway IDs for name resolution
            if reception["gateway_id"] and reception["gateway_id"].startswith("!"):
                gateway_ids.add(reception["gateway_id"])

            # Add reception relay request to batch
            relay_node = reception.get("relay_node")
            if relay_node and relay_node != 0:
                reception["relay_hex"] = f"{relay_node & 0xFF:02x}"
                if reception.get("gateway_id") and reception["gateway_id"].startswith(
                    "!"
                ):
                    try:
                        gateway_node_id = convert_node_id(reception["gateway_id"])
                        relay_requests.append(
                            (gateway_node_id, relay_node & 0xFF, reception, False)
                        )
                    except ValueError as e:
                        logger.warning(
                            f"Failed to convert gateway_id for reception: {reception.get('gateway_id')}: {e}"
                        )
                        reception["relay_candidates"] = []
                else:
                    reception["relay_candidates"] = []
            else:
                reception["relay_hex"] = None
                reception["relay_candidates"] = []

        # Sort receptions for nicer presentation on the packet detail page
        if receptions:
            receptions = sort_receptions_for_display(receptions)

        # Execute batched relay candidate query
        if relay_requests:
            # Extract unique gateways and last_bytes
            gateway_ids_list = list({req[0] for req in relay_requests})
            last_bytes_list = list({req[1] for req in relay_requests})

            try:
                # Single batched query for ALL gateways and last_bytes
                all_candidates = NodeRepository.get_relay_node_candidates(
                    gateway_ids_list, last_bytes_list
                )

                # Distribute results to packet and receptions
                for gateway_id, last_byte, target, _ in relay_requests:
                    target["relay_candidates"] = all_candidates.get(gateway_id, {}).get(
                        last_byte, []
                    )
            except Exception as e:
                logger.exception(f"Failed to get batched relay candidates: {e}")
                # Set empty candidates for all requests on error
                for _, _, target, _ in relay_requests:
                    target["relay_candidates"] = []

        # Get recent packets from the same node for context
        cursor.execute(
            """
            SELECT
                id, timestamp, portnum_name, to_node_id, gateway_id, rssi, snr,
                hop_limit, hop_start, payload_length, processed_successfully, mesh_packet_id
            FROM packet_history
            WHERE from_node_id = ?
            AND timestamp BETWEEN ? AND ?
            AND id != ?
            ORDER BY timestamp DESC
            LIMIT 20
        """,
            (
                packet["from_node_id"],
                packet["timestamp"] - (3600 * 2),  # 2 hours before
                packet["timestamp"] + (3600 * 2),  # 2 hours after
                packet_id,
            ),
        )

        context_packets = []
        context_node_ids = set()
        for row in cursor.fetchall():
            ctx_packet = dict(row)
            ctx_packet["timestamp_str"] = datetime.fromtimestamp(
                ctx_packet["timestamp"], UTC
            ).strftime("%Y-%m-%d %H:%M:%S UTC")
            ctx_packet["hop_count"] = (
                (ctx_packet["hop_start"] - ctx_packet["hop_limit"])
                if ctx_packet["hop_start"] is not None
                and ctx_packet["hop_limit"] is not None
                else None
            )
            ctx_packet["time_diff"] = ctx_packet["timestamp"] - packet["timestamp"]
            ctx_packet["time_diff_str"] = f"{ctx_packet['time_diff']:+.0f}s"
            context_packets.append(ctx_packet)
            if ctx_packet["to_node_id"]:
                context_node_ids.add(ctx_packet["to_node_id"])
            # Collect gateway IDs for name resolution
            if ctx_packet["gateway_id"] and ctx_packet["gateway_id"].startswith("!"):
                gateway_ids.add(ctx_packet["gateway_id"])

        # Get names for context packet nodes
        context_node_names = get_bulk_node_names(list(context_node_ids))
        for ctx_packet in context_packets:
            ctx_packet["to_node_name"] = context_node_names.get(
                ctx_packet["to_node_id"], "Unknown"
            )

        # Get names for all gateway IDs that are node IDs
        gateway_names = {}
        gateway_node_ids = []
        if gateway_ids:
            # Convert gateway ID strings to integers for name lookup
            for gw_id in gateway_ids:
                if isinstance(gw_id, str) and gw_id.startswith("!"):
                    try:
                        # Convert hex string to integer
                        node_id = int(gw_id[1:], 16)
                        gateway_node_ids.append(node_id)
                    except ValueError:
                        logger.warning(
                            f"Could not convert gateway ID {gw_id} to integer"
                        )
                elif isinstance(gw_id, int):
                    gateway_node_ids.append(gw_id)

            if gateway_node_ids:
                node_names = get_bulk_node_names(gateway_node_ids)
                # Map back to original gateway ID strings
                for gw_id in gateway_ids:
                    if isinstance(gw_id, str) and gw_id.startswith("!"):
                        try:
                            node_id = int(gw_id[1:], 16)
                            gateway_names[gw_id] = node_names.get(node_id)
                        except ValueError:
                            pass
                    elif isinstance(gw_id, int):
                        gateway_names[str(gw_id)] = node_names.get(gw_id)

        # Get location data for all gateway nodes
        gateway_locations = {}
        if gateway_node_ids:
            try:
                # Fetch only the locations we need for the gateway nodes
                all_locations = LocationRepository.get_node_locations(
                    {"node_ids": gateway_node_ids}
                )

                # Filter for our gateway nodes and convert to the expected format
                for location in all_locations:
                    if location["node_id"] in gateway_node_ids:
                        # Map back to gateway ID format
                        gateway_id = f"!{location['node_id']:08x}"
                        gateway_locations[gateway_id] = {
                            "node_id": location["node_id"],
                            "latitude": location["latitude"],
                            "longitude": location["longitude"],
                            "altitude": location["altitude"],
                            "timestamp": location["timestamp"],
                            "timestamp_str": datetime.fromtimestamp(
                                location["timestamp"]
                            ).strftime("%Y-%m-%d %H:%M:%S"),
                            "display_name": location["display_name"],
                            "long_name": location["long_name"],
                            "short_name": location["short_name"],
                            "hw_model": location["hw_model"],
                        }

                logger.info(
                    f"Found location data for {len(gateway_locations)} gateways"
                )
            except Exception as e:
                logger.warning(f"Error getting gateway locations: {e}")

        # ---------------------------------------------------------------------
        # Build combined traceroute graph across all receptions (including main)
        # ---------------------------------------------------------------------
        try:
            graph_packets = [
                packet
            ] + receptions  # Receptions already include raw_payload
            packet_graph_data = build_combined_traceroute_graph(graph_packets)

            # Attach node locations so the front-end can show hop distances
            try:
                graph_node_ids = [n["id"] for n in packet_graph_data.get("nodes", [])]
                if graph_node_ids:
                    node_locations = LocationRepository.get_node_locations(
                        {"node_ids": graph_node_ids}
                    )
                    packet_graph_data["locations"] = {
                        loc["node_id"]: {
                            "lat": loc["latitude"],
                            "lon": loc["longitude"],
                        }
                        for loc in node_locations
                        if loc.get("latitude") is not None
                        and loc.get("longitude") is not None
                    }
                else:
                    packet_graph_data["locations"] = {}
                logger.info(
                    f"Attached {len(packet_graph_data.get('locations', {}))} "
                    f"node locations for graph distances"
                )
            except Exception as e:
                logger.warning(f"Error getting graph node locations: {e}")
                packet_graph_data["locations"] = {}

            # Convert any bytes objects to base64 for JSON serialization
            from ..utils.serialization_utils import convert_bytes_to_base64

            packet_graph_data = convert_bytes_to_base64(packet_graph_data)
        except Exception as e:
            logger.warning(
                f"Failed to build combined traceroute graph for packet {packet_id}: {e}"
            )
            packet_graph_data = {
                "nodes": [],
                "edges": [],
                "paths": [],
                "locations": {},
            }

        # Add gateway names and locations to packet and receptions
        packet["gateway_name"] = gateway_names.get(packet["gateway_id"], None)
        packet["gateway_location"] = gateway_locations.get(packet["gateway_id"], None)

        for reception in receptions:
            reception["gateway_name"] = gateway_names.get(reception["gateway_id"], None)
            reception["gateway_location"] = gateway_locations.get(
                reception["gateway_id"], None
            )

        for ctx_packet in context_packets:
            ctx_packet["gateway_name"] = gateway_names.get(
                ctx_packet["gateway_id"], None
            )

        # Try to decode payload if available and protobuf is available
        payload_info = None
        if packet["raw_payload"] and packet["payload_length"] > 0:
            payload_info = decode_packet_payload(packet)

        # Always generate raw analysis to show packet structure, even without payload
        raw_analysis = get_raw_packet_analysis(packet)

        conn.close()

        # Convert any remaining bytes objects to base64 for JSON serialization
        from ..utils.serialization_utils import convert_bytes_to_base64

        result = {
            "packet": convert_bytes_to_base64(packet),
            "other_receptions": convert_bytes_to_base64(receptions),
            "context_packets": convert_bytes_to_base64(context_packets),
            "payload_info": convert_bytes_to_base64(payload_info),
            "raw_analysis": convert_bytes_to_base64(raw_analysis),
            "reception_count": len(receptions) + 1,  # +1 for the main packet
            "gateway_count": len(
                set([r["gateway_id"] for r in receptions] + [packet["gateway_id"]])
            ),
            "correlation_method": "mesh_packet_id"
            if packet["mesh_packet_id"] is not None
            else "time_based",
            "gateway_locations": gateway_locations,  # Add location data for template
            "packet_graph_data": packet_graph_data,
        }

        correlation_info = (
            f"mesh_packet_id={packet['mesh_packet_id']}"
            if packet["mesh_packet_id"] is not None
            else "time-based fallback"
        )
        logger.info(
            f"Packet details retrieved: {len(receptions)} other receptions, {len(context_packets)} context packets, {len(gateway_locations)} gateway locations, correlation: {correlation_info}"
        )
        return result

    except Exception as e:
        logger.error(f"Error getting packet details for packet {packet_id}: {e}")
        raise


def decode_packet_payload(packet: dict[str, Any]) -> dict[str, Any] | None:
    """Attempt to decode packet payload based on portnum using the new dynamic discovery system."""
    if not packet.get("raw_payload"):
        return None

    try:
        payload_info = {
            "portnum": packet["portnum_name"],
            "size": packet["payload_length"],
            "decoded": False,
            "data": None,
            "text": None,
            "error": None,
        }

        # Use the new generic protobuf decoding system
        decoded_payload = decode_protobuf_payload(packet)

        if decoded_payload is None:
            payload_info["error"] = "No protobuf decoder available"
            payload_info["decoded"] = False
            return payload_info

        # Handle different decode result types
        if decoded_payload.get("type") == "text_message":
            payload_info["text"] = decoded_payload.get("text")
            payload_info["decoded"] = True
            if "decode_error" in decoded_payload:
                payload_info["error"] = decoded_payload["decode_error"]
                payload_info["text"] = decoded_payload.get(
                    "raw_bytes"
                )  # Use hex for invalid UTF-8
                # Keep decoded=True for text messages even with decode errors (backward compatibility)

        elif decoded_payload.get("type") == "protobuf":
            # Convert the generic protobuf decode to the expected format for the template
            payload_info["decoded"] = True

            # Create application-specific data structure based on portnum
            if packet["portnum_name"] == "POSITION_APP":
                # Convert raw protobuf fields to user-friendly format
                raw_data = decoded_payload
                payload_info["data"] = {
                    "latitude": raw_data.get("latitude_i", 0) / 1e7
                    if raw_data.get("latitude_i")
                    else None,
                    "longitude": raw_data.get("longitude_i", 0) / 1e7
                    if raw_data.get("longitude_i")
                    else None,
                    "altitude": raw_data.get("altitude"),
                    "sats_in_view": raw_data.get("sats_in_view"),
                    "precision_bits": raw_data.get("precision_bits"),
                }

            elif packet["portnum_name"] == "NODEINFO_APP":
                # Convert User protobuf to expected format
                raw_data = decoded_payload
                payload_info["data"] = {
                    "id": raw_data.get("id"),
                    "long_name": raw_data.get("long_name"),
                    "short_name": raw_data.get("short_name"),
                    "macaddr": raw_data.get(
                        "macaddr"
                    ),  # Already converted to hex by protobuf_message_to_dict
                    "hw_model": raw_data.get("hw_model"),
                }

            elif packet["portnum_name"] == "TELEMETRY_APP":
                # Every variant and field the packet reports, both as raw
                # variant dicts (for /api/v1/packets/<id> and JSON inspection)
                # and as formatted sections for packet_detail.html. Driven by
                # the protobuf schema so a sensor the firmware adds is shown
                # without touching the route.
                telemetry = telemetry_pb2.Telemetry()
                telemetry.ParseFromString(packet["raw_payload"])
                data: dict[str, Any] = {
                    # ``time`` is a plain proto3 field (no presence): 0 = unset.
                    "time": telemetry.time or None,
                    "sections": telemetry_rows(telemetry),
                }
                for sub_field, sub_value in telemetry.ListFields():
                    if sub_field.name == "time" or sub_field.message_type is None:
                        continue
                    data[sub_field.name] = {
                        field.name: (
                            list(value)
                            if field.is_repeated
                            else value.hex()
                            if isinstance(value, bytes)
                            else value
                        )
                        for field, value in sub_value.ListFields()
                    }
                payload_info["data"] = data

            elif packet["portnum_name"] == "NEIGHBORINFO_APP":
                # Convert NeighborInfo protobuf to expected format with node name resolution
                raw_data = decoded_payload

                # Process neighbor list
                neighbors = []
                neighbor_node_ids = []

                if "neighbors" in raw_data:
                    for neighbor in raw_data["neighbors"]:
                        neighbor_data = {
                            "node_id": neighbor.get("node_id"),
                            "snr": neighbor.get(
                                "snr", 0.0
                            ),  # Default to 0.0 instead of None for backward compatibility
                            "last_rx_time": neighbor.get("last_rx_time")
                            if neighbor.get("last_rx_time", 0) != 0
                            else None,
                            "node_broadcast_interval_secs": neighbor.get(
                                "node_broadcast_interval_secs"
                            )
                            if neighbor.get("node_broadcast_interval_secs", 0) != 0
                            else None,
                        }

                        # Format timestamp if available
                        if neighbor_data["last_rx_time"]:
                            try:
                                from datetime import datetime

                                neighbor_data["last_rx_time_str"] = (
                                    datetime.fromtimestamp(
                                        neighbor_data["last_rx_time"], tz=UTC
                                    ).strftime("%Y-%m-%d %H:%M:%S")
                                )
                            except (ValueError, OSError):
                                neighbor_data["last_rx_time_str"] = "Invalid timestamp"
                        else:
                            neighbor_data["last_rx_time_str"] = "Unknown"

                        neighbors.append(neighbor_data)
                        if neighbor_data["node_id"]:
                            neighbor_node_ids.append(neighbor_data["node_id"])

                # Get node names for all neighbors
                neighbor_node_names = {}
                if neighbor_node_ids:
                    neighbor_node_names = get_bulk_node_names(neighbor_node_ids)

                # Add node names to neighbor data
                for neighbor_data in neighbors:
                    neighbor_data["node_name"] = neighbor_node_names.get(
                        neighbor_data["node_id"],
                        f"Unknown Node ({neighbor_data['node_id']})",
                    )

                # Prepare final data structure
                data = {
                    "node_id": raw_data.get("node_id")
                    if raw_data.get("node_id", 0) != 0
                    else None,
                    "last_sent_by_id": raw_data.get("last_sent_by_id")
                    if raw_data.get("last_sent_by_id", 0) != 0
                    else None,
                    "node_broadcast_interval_secs": raw_data.get(
                        "node_broadcast_interval_secs"
                    )
                    if raw_data.get("node_broadcast_interval_secs", 0) != 0
                    else None,
                    "neighbors": neighbors,
                    "neighbor_count": len(neighbors),
                }

                # Get node names for the reporting node and last_sent_by node
                reporting_node_ids = []
                if data["node_id"]:
                    reporting_node_ids.append(data["node_id"])
                if data["last_sent_by_id"]:
                    reporting_node_ids.append(data["last_sent_by_id"])

                if reporting_node_ids:
                    reporting_node_names = get_bulk_node_names(reporting_node_ids)
                    node_id = data.get("node_id")
                    last_sent_by_id = data.get("last_sent_by_id")
                    if isinstance(node_id, int):
                        data["node_name"] = reporting_node_names.get(
                            node_id, f"Unknown Node ({node_id})"
                        )
                    else:
                        data["node_name"] = "Unknown Node"
                    if isinstance(last_sent_by_id, int):
                        data["last_sent_by_name"] = reporting_node_names.get(
                            last_sent_by_id, f"Unknown Node ({last_sent_by_id})"
                        )
                    else:
                        data["last_sent_by_name"] = "Unknown Node"
                else:
                    data["node_name"] = "Unknown Node"
                    data["last_sent_by_name"] = "Unknown Node"

                payload_info["data"] = data

                logger.info(
                    f"NeighborInfo decode complete for packet {packet['id']}: {len(neighbors)} neighbors reported by node {data['node_id']}"
                )

            elif packet["portnum_name"] == "TRACEROUTE_APP":
                # Use the enhanced TraceroutePacket class for comprehensive analysis
                try:
                    tr_packet = TraceroutePacket(packet, resolve_names=True)

                    # Calculate distances for all hops
                    tr_packet.calculate_hop_distances(calculate_for_all_paths=True)

                    # Get enhanced hop data with distances
                    forward_hops_with_distances = (
                        tr_packet.get_display_hops_with_distances()
                    )
                    return_hops_with_distances = (
                        tr_packet.get_return_hops_with_distances()
                    )

                    # Create enhanced payload data including distance information
                    payload_info["data"] = {
                        # Legacy fields for backward compatibility
                        "route_nodes": tr_packet.route_data["route_nodes"],
                        "snr_towards": tr_packet.route_data["snr_towards"],
                        "route_back": tr_packet.route_data["route_back"],
                        "snr_back": tr_packet.route_data["snr_back"],
                        "route_node_names": {},  # Will be populated below
                        # Enhanced TraceroutePacket data
                        "traceroute_packet": tr_packet,
                        "has_return_path": tr_packet.has_return_path(),
                        "is_complete": tr_packet.is_complete(),
                        "forward_path_display": tr_packet.format_path_display(
                            "display"
                        ),
                        "return_path_display": tr_packet.format_path_display("return")
                        if tr_packet.has_return_path()
                        else None,
                        "actual_rf_path_display": tr_packet.format_path_display(
                            "actual_rf"
                        ),
                        # Enhanced hop data with distances
                        "forward_hops": forward_hops_with_distances,
                        "return_hops": return_hops_with_distances,
                        # Distance summary
                        "total_forward_distance": sum(
                            hop.distance_meters
                            for hop in forward_hops_with_distances
                            if hop.distance_meters is not None
                        )
                        if forward_hops_with_distances
                        else None,
                        "total_return_distance": sum(
                            hop.distance_meters
                            for hop in return_hops_with_distances
                            if hop.distance_meters is not None
                        )
                        if return_hops_with_distances
                        else None,
                    }

                    # Add route node names for backward compatibility
                    all_route_nodes = set()
                    if tr_packet.route_data["route_nodes"]:
                        all_route_nodes.update(tr_packet.route_data["route_nodes"])
                    if tr_packet.route_data["route_back"]:
                        all_route_nodes.update(tr_packet.route_data["route_back"])
                    if packet["from_node_id"]:
                        all_route_nodes.add(packet["from_node_id"])
                    if packet["to_node_id"]:
                        all_route_nodes.add(packet["to_node_id"])

                    if all_route_nodes:
                        route_node_names = get_bulk_node_names(list(all_route_nodes))
                        payload_info["data"]["route_node_names"] = route_node_names

                    logger.info(
                        f"Enhanced traceroute decode complete for packet {packet['id']}: "
                        f"{len(forward_hops_with_distances)} forward hops, "
                        f"{len(return_hops_with_distances)} return hops"
                    )

                except Exception as e:
                    logger.error(
                        f"Enhanced traceroute decode error for packet {packet['id']}: {e}"
                    )
                    # Fallback to basic traceroute parsing
                    try:
                        from ..utils.traceroute_utils import parse_traceroute_payload

                        route_data = parse_traceroute_payload(packet["raw_payload"])

                        # Collect all unique node IDs from the route
                        all_route_nodes = set()
                        if route_data["route_nodes"]:
                            all_route_nodes.update(route_data["route_nodes"])
                        if route_data["route_back"]:
                            all_route_nodes.update(route_data["route_back"])

                        # Also include the packet's from and to nodes since they're part of the complete route
                        if packet["from_node_id"]:
                            all_route_nodes.add(packet["from_node_id"])
                        if packet["to_node_id"]:
                            all_route_nodes.add(packet["to_node_id"])

                        # Get node names for all route nodes
                        route_node_names = {}
                        if all_route_nodes:
                            route_node_names = get_bulk_node_names(
                                list(all_route_nodes)
                            )

                        payload_info["data"] = {
                            "route_nodes": route_data[
                                "route_nodes"
                            ],  # Keep as numeric IDs
                            "snr_towards": route_data["snr_towards"],
                            "route_back": route_data[
                                "route_back"
                            ],  # Keep as numeric IDs
                            "snr_back": route_data["snr_back"],
                            "route_node_names": route_node_names,  # Add node names lookup
                        }
                        payload_info["error"] = (
                            f"Enhanced parsing failed, using basic parsing: {e}"
                        )
                        payload_info["decoded"] = False
                    except Exception as fallback_e:
                        payload_info["error"] = (
                            f"Both enhanced and basic traceroute decode failed: {e}, {fallback_e}"
                        )
                        payload_info["decoded"] = False

            else:
                # For other protobuf types, use the raw decoded data
                payload_info["data"] = decoded_payload

        elif decoded_payload.get("type") == "unknown_or_custom":
            payload_info["text"] = decoded_payload.get("raw_bytes")
            payload_info["error"] = decoded_payload.get("note", "Unknown packet type")
            payload_info["decoded"] = False

        elif decoded_payload.get("type") == "decode_error":
            payload_info["error"] = decoded_payload.get(
                "decode_error", "Unknown decode error"
            )
            payload_info["text"] = decoded_payload.get("raw_bytes")
            payload_info["decoded"] = False

        else:
            # Fallback for any other case
            payload_info["error"] = "Unknown decode result type"
            payload_info["text"] = (
                packet["raw_payload"].hex() if packet["raw_payload"] else None
            )
            payload_info["decoded"] = False

        # Only mark as decoded if we have data and no errors
        if payload_info["data"] and not payload_info["error"]:
            payload_info["decoded"] = True
        elif payload_info["text"] and not payload_info["error"]:
            payload_info["decoded"] = True

        return payload_info

    except Exception as e:
        logger.warning(f"Error decoding payload for packet {packet['id']}: {e}")
        return {
            "portnum": packet["portnum_name"],
            "size": packet["payload_length"],
            "decoded": False,
            "error": str(e),
            "text": packet["raw_payload"].hex() if packet["raw_payload"] else None,
        }


def protobuf_message_to_dict(message: Any) -> dict[str, Any] | None:
    """Convert a protobuf message to a dictionary using reflection."""
    from google.protobuf.json_format import MessageToDict
    from google.protobuf.message import Message

    if not isinstance(message, Message):
        return None

    try:
        # Use protobuf's built-in JSON conversion which handles all field types
        result = MessageToDict(
            message,
            preserving_proto_field_name=True,  # Use original field names
            use_integers_for_enums=False,  # Use enum names instead of numbers
        )
        return result
    except Exception as e:
        # Fallback to manual field extraction if JSON conversion fails
        result = {}
        for field, value in message.ListFields():
            try:
                if field.label == field.LABEL_REPEATED:
                    # Handle repeated fields (lists)
                    if field.type == field.TYPE_MESSAGE:
                        result[field.name] = [
                            protobuf_message_to_dict(item) for item in value
                        ]
                    else:
                        result[field.name] = list(value)
                elif field.type == field.TYPE_MESSAGE:
                    # Handle nested messages
                    result[field.name] = protobuf_message_to_dict(value)
                elif field.type == field.TYPE_BYTES:
                    # Convert bytes to hex string
                    result[field.name] = value.hex()
                else:
                    # Handle primitive types
                    result[field.name] = value
            except Exception as field_error:
                result[field.name] = f"<decode_error: {str(field_error)}>"

        if result:
            result["_conversion_method"] = "manual_fallback"
            result["_original_error"] = str(e)

        return result


def get_all_protobuf_message_classes() -> dict[str, Any]:
    """Dynamically discover all available protobuf message classes from the Meshtastic package."""
    try:
        import inspect

        import meshtastic

        # Get all protobuf modules. Most live at the package root, but newer
        # packet payloads (MeshBeacon) ship in a submodule that the package
        # __init__ does not re-export.
        protobuf_modules = {
            attr: getattr(meshtastic, attr)
            for attr in dir(meshtastic)
            if attr.endswith("_pb2")
        }
        protobuf_modules["mesh_beacon_pb2"] = mesh_beacon_pb2

        # Map to store all discovered message classes
        all_message_classes: dict[str, Any] = {}

        for module_name, module in protobuf_modules.items():
            try:
                # Find all protobuf message classes in this module
                for name, obj in inspect.getmembers(module):
                    if inspect.isclass(obj) and hasattr(obj, "DESCRIPTOR"):
                        # Store with module prefix to avoid conflicts
                        full_name = f"{module_name}.{name}"
                        all_message_classes[name] = obj
                        all_message_classes[full_name] = obj

            except Exception as e:
                print(f"Warning: Could not import {module_name}: {e}")
                continue

        return all_message_classes

    except Exception as e:
        print(f"Error discovering protobuf classes: {e}")
        return {}


def get_protobuf_message_class_for_portnum(portnum_name: str) -> Any | None:
    """Get the appropriate protobuf message class for a given portnum using dynamic discovery."""
    try:
        # Get all available message classes
        all_classes = get_all_protobuf_message_classes()

        # Enhanced mapping that uses the dynamically discovered classes
        # This maps portnum names to the most likely message class names
        portnum_to_class_name: dict[str, str | None] = {
            "TEXT_MESSAGE_APP": None,  # Special case - plain text, not protobuf
            "TEXT_MESSAGE_COMPRESSED_APP": "Compressed",  # From mesh_pb2
            "REMOTE_HARDWARE_APP": "HardwareMessage",  # From remote_hardware_pb2
            "POSITION_APP": "Position",  # From mesh_pb2
            "NODEINFO_APP": "User",  # From mesh_pb2
            "ROUTING_APP": "Routing",  # From mesh_pb2
            "ADMIN_APP": "AdminMessage",  # From admin_pb2
            "WAYPOINT_APP": "Waypoint",  # From mesh_pb2
            "AUDIO_APP": None,  # Custom format - no standard protobuf
            "DETECTION_SENSOR_APP": None,  # Custom format
            "REPLY_APP": None,  # ASCII plaintext (handled by _TEXT_PORTNUMS)
            "IP_TUNNEL_APP": None,  # Custom format
            "SERIAL_APP": None,  # Custom format
            "STORE_FORWARD_APP": "StoreAndForward",  # From storeforward_pb2
            "RANGE_TEST_APP": None,  # Custom format
            "TELEMETRY_APP": "Telemetry",  # From telemetry_pb2
            "ZPS_APP": None,  # Custom format
            "SIMULATOR_APP": None,  # Custom format
            "TRACEROUTE_APP": "RouteDiscovery",  # From mesh_pb2
            "NEIGHBORINFO_APP": "NeighborInfo",  # From mesh_pb2
            "ATAK_PLUGIN": None,  # Custom format
            "MAP_REPORT_APP": "MapReport",  # From mesh_pb2 (discovered!)
            "POWERSTRESS_APP": "PowerStressMessage",  # From mesh_pb2 (discovered!)
            "ATAK_FORWARDER": None,  # Custom format
            "PAXCOUNTER_APP": "Paxcount",  # From paxcount_pb2
            "PRIVATE_APP": None,  # Custom format
            "RETICULUM_TUNNEL_APP": None,  # Custom format
            "ALERT_APP": None,  # Text message (same encoding as TEXT_MESSAGE_APP)
            "REMOTE_SHELL_APP": "RemoteShell",  # From mesh_pb2
            "KEY_VERIFICATION_APP": "KeyVerification",  # From mesh_pb2
            "NODE_STATUS_APP": "StatusMessage",  # From mesh_pb2
            "MESH_BEACON_APP": "MeshBeacon",  # From mesh_beacon_pb2
            "PAGING_APP": None,  # Reserved; payload protobuf not shipped yet
            "STORE_FORWARD_PLUSPLUS_APP": None,
            "GROUPALARM_APP": None,
            "UNKNOWN_APP": None,
            "MAX": None,
        }

        # Get the class name for this portnum
        class_name = portnum_to_class_name.get(portnum_name)

        if class_name is None:
            return None

        # Try to find the class in our discovered classes
        message_class = all_classes.get(class_name)

        if message_class is None:
            # Try with module prefixes if direct lookup failed
            for full_name, cls in all_classes.items():
                if full_name.endswith(f".{class_name}"):
                    message_class = cls
                    break

        return message_class

    except ImportError as e:
        # Log the import error for debugging
        print(f"Import error in get_protobuf_message_class_for_portnum: {e}")
        return None


def decode_protobuf_payload(packet: dict[str, Any]) -> dict[str, Any] | None:
    """Decode a protobuf payload from a packet."""
    if not packet.get("raw_payload"):
        return None

    # Initialize variables to avoid "possibly unbound" errors
    raw_payload = packet["raw_payload"]
    portnum_name = packet.get("portnum_name", "unknown")
    message_class = None

    try:
        # Ensure portnum_name is a string
        if not isinstance(portnum_name, str):
            return {
                "raw_bytes": raw_payload.hex() if raw_payload else None,
                "type": "unknown_or_custom",
                "portnum": str(portnum_name) if portnum_name else "unknown",
                "note": "Invalid or missing portnum_name",
            }

        # Special case for text messages - they're UTF-8 strings, not protobuf
        if portnum_name in _TEXT_PORTNUMS:
            try:
                return {
                    "text": raw_payload.decode("utf-8"),
                    "type": "text_message",
                    "portnum": portnum_name,
                }
            except UnicodeDecodeError:
                return {
                    "raw_bytes": raw_payload.hex(),
                    "type": "text_message",
                    "portnum": portnum_name,
                    "decode_error": "Could not decode as UTF-8",
                }

        # Get the appropriate protobuf message class
        message_class = get_protobuf_message_class_for_portnum(portnum_name)

        if message_class is None:
            # Unknown or non-protobuf message type
            return {
                "raw_bytes": raw_payload.hex(),
                "type": "unknown_or_custom",
                "portnum": portnum_name,
                "note": f"No decoder available for {portnum_name}",
            }

        # Create and parse the protobuf message
        message = message_class()
        message.ParseFromString(raw_payload)

        # Convert to dictionary using generic reflection
        result = protobuf_message_to_dict(message)

        if result is None:
            return {
                "raw_bytes": raw_payload.hex(),
                "type": "protobuf_decode_failed",
                "portnum": portnum_name,
                "message_class": message_class.__name__,
            }

        # Add metadata
        result["type"] = "protobuf"
        result["portnum"] = portnum_name
        result["message_class"] = message_class.__name__

        return result

    except Exception as e:
        return {
            "raw_bytes": raw_payload.hex() if raw_payload else None,
            "type": "decode_error",
            "portnum": portnum_name if "portnum_name" in locals() else "unknown",
            "decode_error": f"{message_class.__name__} decode error: {str(e)}"
            if "message_class" in locals() and message_class
            else str(e),
        }


def get_raw_packet_analysis(packet: dict[str, Any]) -> dict[str, Any] | None:
    """Extract all raw packet fields and analyze MQTT privacy/exposure settings."""
    try:
        from meshtastic import mesh_pb2

        env, mesh_packet_message = PacketRepository.hydrate_packet_envelope(packet)

        analysis: dict[str, Any] = {
            "service_envelope": {},
            "mesh_packet": {},
            "mesh_packet_helpers": {},
            "mqtt_privacy": {},
            "topic_analysis": {},
            "raw_hex": packet["raw_payload"].hex() if packet["raw_payload"] else None,
            "size_bytes": len(packet["raw_payload"]) if packet["raw_payload"] else 0,
            "error": "No payload data - showing packet structure only"
            if not packet["raw_payload"]
            else None,
        }

        analysis["service_envelope"] = protobuf_message_to_dict(env) or {
            "description": "Original ServiceEnvelope protobuf unavailable for this packet.",
        }

        # Analyze the topic structure for MQTT privacy implications
        topic = packet.get("topic")
        if topic:
            topic_parts = topic.split("/")
            analysis["topic_analysis"] = {
                "full_topic": topic,
                "parts": topic_parts,
                "privacy_implications": [],
            }

            # Standard Meshtastic MQTT topic structure: msh/region/modem_preset/message_type/channel_id
            if len(topic_parts) >= 5:
                analysis["topic_analysis"]["structure"] = {
                    "prefix": topic_parts[0] if len(topic_parts) > 0 else None,
                    "region": topic_parts[1] if len(topic_parts) > 1 else None,
                    "modem_preset": topic_parts[2] if len(topic_parts) > 2 else None,
                    "message_type": topic_parts[3]
                    if len(topic_parts) > 3
                    else None,  # 'e' for encrypted, 'c' for command
                    "channel_id": topic_parts[4] if len(topic_parts) > 4 else None,
                }

                privacy_implications: list[str] = []
                # Analyze message type
                if topic_parts[3] == "e":
                    privacy_implications.append("Encrypted message - content protected")
                elif topic_parts[3] == "c":
                    privacy_implications.append(
                        "Command message - administrative traffic"
                    )
                elif topic_parts[3] == "p":
                    privacy_implications.append(
                        "Position message - location data exposed"
                    )

                # Analyze channel
                if len(topic_parts) >= 5 and topic_parts[4]:
                    channel_name = topic_parts[4]
                    if channel_name == "LongFast":
                        privacy_implications.append(
                            "Default channel - widely monitored"
                        )
                    else:
                        privacy_implications.append(f"Custom channel: {channel_name}")

                analysis["topic_analysis"]["privacy_implications"] = (
                    privacy_implications
                )
        else:
            # No topic available (likely from test database)
            analysis["topic_analysis"] = {
                "full_topic": None,
                "parts": [],
                "privacy_implications": ["Topic information not available"],
            }

        mesh_packet_fields = protobuf_message_to_dict(mesh_packet_message) or {
            "description": "Original MeshPacket protobuf unavailable for this packet.",
        }
        analysis["mesh_packet"] = mesh_packet_fields
        analysis["mesh_packet_db"] = {
            "id": packet.get("id"),
            "timestamp": packet.get("timestamp"),
            "channel_id": packet.get("channel_id"),
            "gateway_id": packet.get("gateway_id"),
            "from_node_id": packet.get("from_node_id"),
            "to_node_id": packet.get("to_node_id"),
            "hop_start": packet.get("hop_start"),
            "hop_limit": packet.get("hop_limit"),
            "payload_length": packet.get("payload_length"),
            "portnum": packet.get("portnum"),
            "portnum_name": packet.get("portnum_name"),
        }

        mesh_packet_helpers: dict[str, Any] = {
            "description": "Canonical MeshPacket view reconstructed from stored protobuf bytes.",
        }
        if mesh_packet_message is not None:
            hop_start = getattr(mesh_packet_message, "hop_start", None)
            hop_limit = getattr(mesh_packet_message, "hop_limit", None)
            if hop_start is not None:
                mesh_packet_helpers["hop_start"] = hop_start
            if hop_limit is not None:
                mesh_packet_helpers["hop_limit"] = hop_limit
                mesh_packet_helpers["remaining_hops"] = hop_limit
            if hop_start is not None and hop_limit is not None:
                mesh_packet_helpers["hops_taken"] = hop_start - hop_limit

            if mesh_packet_message.HasField("decoded"):
                mesh_packet_helpers["payload_length"] = len(
                    mesh_packet_message.decoded.payload
                )

            mesh_packet_helpers["via_mqtt"] = getattr(
                mesh_packet_message, "via_mqtt", False
            )
            mesh_packet_helpers["want_ack"] = getattr(
                mesh_packet_message, "want_ack", False
            )
            mesh_packet_helpers["pki_encrypted"] = getattr(
                mesh_packet_message, "pki_encrypted", False
            )

        analysis["mesh_packet_helpers"] = mesh_packet_helpers

        # MQTT Privacy and Exposure Analysis
        mqtt_privacy: dict[str, Any] = {
            "exposure_level": "Unknown",
            "privacy_features": [],
            "exposure_risks": [],
            "mqtt_specific_fields": {},
        }

        # Use the via_mqtt field directly
        if mesh_packet_helpers.get("via_mqtt"):
            mqtt_privacy["mqtt_specific_fields"]["via_mqtt"] = True
            mqtt_privacy["exposure_risks"].append(
                "Packet originated from or passed through MQTT"
            )
        else:
            mqtt_privacy["privacy_features"].append(
                "Direct LoRa transmission (not via MQTT)"
            )

        # Use the pki_encrypted field directly
        if mesh_packet_helpers.get("pki_encrypted"):
            mqtt_privacy["mqtt_specific_fields"]["pki_encrypted"] = True
            mqtt_privacy["privacy_features"].append("PKI encrypted packet")

        # Use the want_ack field
        if mesh_packet_helpers.get("want_ack"):
            mqtt_privacy["mqtt_specific_fields"]["want_ack"] = True
            mqtt_privacy["privacy_features"].append("Acknowledgment requested")

        # Determine exposure level based on available information
        to_node_id = None
        if mesh_packet_message is not None:
            to_node_id = getattr(mesh_packet_message, "to", None)
        if to_node_id is not None and to_node_id not in [0, 0xFFFFFFFF]:
            mqtt_privacy["exposure_level"] = "Direct Message"
            mqtt_privacy["privacy_features"].append("Targeted to specific node")
        else:
            mqtt_privacy["exposure_level"] = "Broadcast"
            mqtt_privacy["exposure_risks"].append("Visible to all nodes on channel")

        # Channel-based privacy analysis
        channel_id = packet.get("channel_id")
        if channel_id:
            if channel_id == "0" or channel_id == "LongFast":
                mqtt_privacy["exposure_risks"].append("Default channel - no encryption")
            else:
                mqtt_privacy["privacy_features"].append(f"Custom channel: {channel_id}")

        # Gateway exposure analysis
        gateway_id = packet.get("gateway_id")
        if gateway_id:
            mqtt_privacy["mqtt_specific_fields"]["gateway_id"] = gateway_id
            if isinstance(gateway_id, str) and gateway_id.startswith("!"):
                mqtt_privacy["privacy_features"].append("Gateway node ID tracked")
            mqtt_privacy["exposure_risks"].append("Packet visible to MQTT subscribers")

        # Position privacy analysis for POSITION_APP
        decoded_portnum = mesh_packet_fields.get("decoded", {}).get("portnum")
        if decoded_portnum == "POSITION_APP":
            try:
                position = mesh_pb2.Position()
                position.ParseFromString(packet["raw_payload"])
                if hasattr(position, "precision_bits") and position.precision_bits:
                    # Calculate precision based on Meshtastic documentation
                    # https://meshtastic.org/docs/configuration/radio/channels/#position-precision
                    precision_map = {
                        10: 23300,
                        11: 11700,
                        12: 5800,
                        13: 2900,
                        14: 1500,
                        15: 729,
                        16: 364,
                        17: 182,
                        18: 91,
                        19: 45,
                    }

                    if position.precision_bits >= 32:
                        precision_meters = 1.0
                    elif position.precision_bits in precision_map:
                        precision_meters = float(precision_map[position.precision_bits])
                    elif position.precision_bits < 10:
                        precision_meters = 50000.0
                    elif position.precision_bits > 19:
                        precision_meters = 45.0 / (2 ** (position.precision_bits - 19))
                    else:
                        # Simple interpolation for unknown values
                        precision_meters = 1000.0
                    mqtt_privacy["mqtt_specific_fields"]["position_precision_bits"] = (
                        position.precision_bits
                    )
                    mqtt_privacy["mqtt_specific_fields"][
                        "position_precision_meters"
                    ] = precision_meters
                    if position.precision_bits < 16:
                        mqtt_privacy["privacy_features"].append(
                            f"Reduced position precision: ~{precision_meters}m accuracy"
                        )
                    else:
                        mqtt_privacy["exposure_risks"].append(
                            "Full GPS precision shared"
                        )
            except Exception:
                pass  # Ignore decode errors for this analysis

        # Hop analysis for privacy
        hops_taken = mesh_packet_helpers.get("hops_taken", 0)
        if hops_taken == 0:
            mqtt_privacy["mqtt_specific_fields"]["zero_hop_policy"] = True
            mqtt_privacy["privacy_features"].append(
                "Zero-hop: direct from source to MQTT gateway"
            )
        else:
            mqtt_privacy["exposure_risks"].append(
                f"Multi-hop path visible ({hops_taken} hops)"
            )

        # Signal strength exposure
        rx_rssi = mesh_packet_fields.get("rx_rssi")
        rx_snr = mesh_packet_fields.get("rx_snr")
        if rx_rssi is not None or rx_snr is not None:
            mqtt_privacy["exposure_risks"].append(
                "RF signal metrics exposed (location inference possible)"
            )
            mqtt_privacy["mqtt_specific_fields"]["signal_metrics"] = {
                "rssi": rx_rssi,
                "snr": rx_snr,
            }

        analysis["mqtt_privacy"] = mqtt_privacy

        # Decode the actual protobuf structures for complete protobuf view
        protobuf_decode: dict[str, Any] = {}

        try:
            # Try to decode the actual ServiceEnvelope and MeshPacket from raw payload
            if env and mesh_packet_message:
                protobuf_decode["service_envelope"] = protobuf_message_to_dict(env)

                decoded_dict = mesh_packet_fields.get("decoded")
                if not isinstance(decoded_dict, dict):
                    decoded_dict = {}
                    mesh_packet_fields["decoded"] = decoded_dict

                try:
                    protobuf_decode_packet = dict(packet)
                    protobuf_portnum_name = decoded_dict.get("portnum")
                    if protobuf_portnum_name:
                        protobuf_decode_packet["portnum_name"] = protobuf_portnum_name
                    if mesh_packet_message.HasField("decoded"):
                        protobuf_decode_packet["portnum"] = (
                            mesh_packet_message.decoded.portnum
                        )

                    decoded_payload = decode_protobuf_payload(protobuf_decode_packet)
                    if decoded_payload is not None:
                        decoded_dict["parsed_payload"] = decoded_payload
                except Exception as e:
                    decoded_dict["parse_error"] = str(e)

                protobuf_decode["mesh_packet"] = mesh_packet_fields
            else:
                protobuf_decode = {
                    "unavailable": True,
                    "reason": "Original ServiceEnvelope protobuf is not stored for this packet, so no protobuf structure was reconstructed.",
                }

        except Exception as e:
            logger.warning(
                f"Error creating protobuf decode for packet {packet['id']}: {e}"
            )
            protobuf_decode = {
                "error": f"Failed to decode protobuf: {str(e)}",
                "service_envelope": analysis["service_envelope"],
                "mesh_packet": analysis["mesh_packet"],
            }

        analysis["protobuf_fields"] = protobuf_decode

        return analysis

    except Exception as e:
        logger.warning(f"Error analyzing raw packet for packet {packet['id']}: {e}")
        return {
            "error": str(e),
            "raw_hex": packet["raw_payload"].hex() if packet["raw_payload"] else None,
            "size_bytes": len(packet["raw_payload"]) if packet["raw_payload"] else 0,
        }


@packet_bp.route("/packets")
def packets() -> str | tuple[str, int]:
    """Packet browser page using modern table interface."""
    logger.info(f"Packets route accessed with args: {request.args}")
    try:
        # Create clean filters dict for template (exclude any pagination parameters)
        template_filters = {}
        for key, value in request.args.items():
            if key not in ["page", "limit", "offset"]:  # Exclude pagination params
                template_filters[key] = value

        logger.info("Packets page rendered")

        return render_template(
            "packets.html",
            filters=template_filters,
        )
    except Exception as e:
        logger.error(f"Error in packets route: {e}")
        return f"Packets error: {e}", 500


@packet_bp.route("/packet/<int:packet_id>")
def packet_detail(packet_id: int) -> str | tuple[str, int]:
    """Packet detail page showing comprehensive information about a specific packet."""
    logger.info(f"Packet detail route accessed for packet {packet_id}")
    try:
        packet_details = get_packet_details(packet_id)
        if packet_details is None:
            return "Packet not found", 404

        logger.info("Packet detail page rendered successfully")
        return render_template("packet_detail.html", **packet_details)
    except Exception as e:
        logger.error(f"Error in packet detail route: {e}")
        return f"Packet detail error: {e}", 500
