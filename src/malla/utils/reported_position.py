"""Decode a map-usable position from POSITION_APP or an opted-in MapReport."""

from __future__ import annotations

from typing import Any

from meshtastic import mesh_pb2, mqtt_pb2

POSITION_PORTNUM = 3
MAP_REPORT_PORTNUM = 73


def payload_bytes(payload: Any) -> bytes | None:
    if payload is None:
        return None
    if isinstance(payload, memoryview):
        return payload.tobytes()
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    return None


def decode_reported_position(
    portnum: int | None, payload: Any
) -> dict[str, Any] | None:
    """Return lat/lon fields, or None when the packet has no usable fix."""
    raw = payload_bytes(payload)
    if raw is None or portnum is None:
        return None
    try:
        if int(portnum) == POSITION_PORTNUM:
            position = mesh_pb2.Position()
            position.ParseFromString(raw)
            latitude = position.latitude_i / 1e7 if position.latitude_i else None
            longitude = position.longitude_i / 1e7 if position.longitude_i else None
            if not latitude or not longitude:
                return None
            return {
                "latitude": latitude,
                "longitude": longitude,
                "altitude": position.altitude or None,
                "precision_bits": getattr(position, "precision_bits", None),
                "sats_in_view": getattr(position, "sats_in_view", None),
            }
        if int(portnum) == MAP_REPORT_PORTNUM:
            report = mqtt_pb2.MapReport()
            report.ParseFromString(raw)
            if not report.has_opted_report_location:
                return None
            latitude = report.latitude_i / 1e7 if report.latitude_i else None
            longitude = report.longitude_i / 1e7 if report.longitude_i else None
            if not latitude or not longitude:
                return None
            return {
                "latitude": latitude,
                "longitude": longitude,
                "altitude": report.altitude or None,
                "precision_bits": report.position_precision or None,
                "sats_in_view": None,
            }
    except Exception:  # noqa: BLE001 - undecodable payloads stay unused
        return None
    return None
