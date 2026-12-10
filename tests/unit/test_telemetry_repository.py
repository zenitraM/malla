"""Unit tests for the telemetry decode/serve chain.

Covers the real surfaces:
- ``malla.routes.packet_routes.decode_packet_payload`` (the production
  decoder; the TELEMETRY_APP branch -> one section per reported variant,
  raw units)
- ``malla.database.repositories.NodeRepository.get_node_telemetry_history``
  (every reported field becomes a series; the API shape is pinned in
  ``tests/integration/test_node_telemetry.py``)
"""

import pytest
from meshtastic import mesh_pb2
from meshtastic.protobuf import telemetry_pb2

from malla.database.repositories import _telemetry_values
from malla.routes.packet_routes import decode_packet_payload
from malla.utils.telemetry_fields import telemetry_rows

pytestmark = pytest.mark.unit


def _device_packet(**overrides):
    t = telemetry_pb2.Telemetry()
    t.time = 1234567890
    t.device_metrics.battery_level = 85
    t.device_metrics.voltage = 4.2  # volts, as the firmware reports it
    t.device_metrics.channel_utilization = 15.5
    t.device_metrics.air_util_tx = 2.3
    t.device_metrics.uptime_seconds = 86400
    packet = {
        "id": 1,
        "portnum_name": "TELEMETRY_APP",
        "payload_length": len(t.SerializeToString()),
        "raw_payload": t.SerializeToString(),
    }
    packet.update(overrides)
    return packet


def _sections(payload):
    return {s["sub_message"]: s for s in payload["data"]["sections"]}


def _rows(section):
    return {f["field"]: f["text"] for f in section["fields"]}


class TestDecodeTelemetryPayload:
    def test_device_metrics_decoded_raw(self):
        payload = decode_packet_payload(_device_packet())

        assert payload is not None
        assert payload["decoded"] is True
        assert payload["data"]["time"] == 1234567890
        assert payload["data"]["device_metrics"]["battery_level"] == 85
        assert payload["data"]["device_metrics"]["voltage"] == pytest.approx(
            4.2, abs=1e-6
        )
        rows = _rows(_sections(payload)["device_metrics"])
        assert rows["battery_level"] == "85 %"
        assert rows["voltage"] == "4.2 V"
        assert rows["channel_utilization"] == "15.5 %"
        assert rows["air_util_tx"] == "2.3 %"
        assert rows["uptime_seconds"] == "86400 s"

    def test_environment_metrics_decoded(self):
        t = telemetry_pb2.Telemetry()
        t.time = 42
        t.environment_metrics.temperature = 21.5
        t.environment_metrics.relative_humidity = 55
        t.environment_metrics.barometric_pressure = 1013.25
        payload = decode_packet_payload(
            {
                "id": 2,
                "portnum_name": "TELEMETRY_APP",
                "payload_length": len(t.SerializeToString()),
                "raw_payload": t.SerializeToString(),
            }
        )

        assert payload is not None and payload["decoded"] is True
        sections = _sections(payload)
        assert set(sections) == {"environment_metrics"}
        env = _rows(sections["environment_metrics"])
        assert env["temperature"] == "21.5 °C"
        assert env["relative_humidity"] == "55 %"
        assert env["barometric_pressure"] == "1013.25 hPa"
        assert payload["data"]["environment_metrics"]["barometric_pressure"] == 1013.25
        assert "device_metrics" not in payload["data"]

    def test_weather_station_reports_every_sensor(self):
        """Regression for #96: a WS85 reports wind/rain alongside temperature
        and the packet page must show them all, not just temperature."""
        t = telemetry_pb2.Telemetry()
        env = t.environment_metrics
        env.temperature = 24.2
        env.voltage = 4.8
        env.wind_direction = 167
        env.wind_speed = 2.2055554
        env.wind_gust = 4.0
        env.wind_lull = 0.9
        env.rainfall_1h = 37.2
        env.rainfall_24h = 456727.0
        env.one_wire_temperature_ch0 = 21.1
        env.one_wire_temperature_ch1 = 19.4
        raw = t.SerializeToString()

        rows = _rows(
            _sections(
                decode_packet_payload(
                    {
                        "id": 8,
                        "portnum_name": "TELEMETRY_APP",
                        "payload_length": len(raw),
                        "raw_payload": raw,
                    }
                )
            )["environment_metrics"]
        )

        assert rows["temperature"] == "24.2 °C"
        assert rows["voltage"] == "4.8 V"
        assert rows["wind_direction"] == "167 °"
        assert rows["wind_speed"] == "2.206 m/s"
        assert rows["wind_gust"] == "4 m/s"
        assert rows["wind_lull"] == "0.9 m/s"
        assert rows["rainfall_1h"] == "37.2 mm"
        assert rows["rainfall_24h"] == "456727 mm"
        assert rows["one_wire_temperature_ch0"] == "21.1 °C"
        assert rows["one_wire_temperature_ch1"] == "19.4 °C"

    def test_unmapped_variant_and_field_still_render(self, monkeypatch):
        # An unknown variant or field with no catalog/title entry must still
        # render using name-derived labels and unit-less values.
        from malla.utils import telemetry_fields

        monkeypatch.delitem(telemetry_fields.VARIANT_TITLES, "air_quality_metrics")
        monkeypatch.delitem(
            telemetry_fields.FIELD_META, ("air_quality_metrics", "pm25_environmental")
        )

        t = telemetry_pb2.Telemetry()
        t.air_quality_metrics.co2 = 812
        t.air_quality_metrics.pm25_environmental = 4
        payload = decode_packet_payload(
            {
                "id": 9,
                "portnum_name": "TELEMETRY_APP",
                "payload_length": len(t.SerializeToString()),
                "raw_payload": t.SerializeToString(),
            }
        )

        sections = _sections(payload)
        assert set(sections) == {"air_quality_metrics"}
        assert sections["air_quality_metrics"]["title"] == "Air Quality Metrics"
        rows = _rows(sections["air_quality_metrics"])
        assert rows["co2"] == "812 ppm"
        assert rows["pm25_environmental"] == "4"

    def test_host_metrics_string_and_large_integers_format_cleanly(self):
        t = telemetry_pb2.Telemetry()
        t.host_metrics.uptime_seconds = 1_500_000
        t.host_metrics.freemem_bytes = 2_147_483_648
        t.host_metrics.user_string = "gateway-north"
        raw = t.SerializeToString()

        payload = decode_packet_payload(
            {
                "id": 10,
                "portnum_name": "TELEMETRY_APP",
                "payload_length": len(raw),
                "raw_payload": raw,
            }
        )
        assert payload is not None and payload["decoded"] is True
        rows = _rows(_sections(payload)["host_metrics"])
        assert rows["uptime_seconds"] == "1500000 s"
        assert rows["freemem_bytes"] == "2147483648 B"
        assert rows["user_string"] == "gateway-north"

    def test_repeated_one_wire_temperature_renders_indexed_rows(self):
        t = telemetry_pb2.Telemetry()
        t.environment_metrics.one_wire_temperature.extend([21.1, 22.5])

        section = telemetry_rows(t)[0]
        assert [(f["field"], f["label"], f["text"]) for f in section["fields"]] == [
            ("one_wire_temperature_0", "One Wire Temperature #0", "21.1 °C"),
            ("one_wire_temperature_1", "One Wire Temperature #1", "22.5 °C"),
        ]

    def test_payload_variant_oneof_last_wins(self):
        # Telemetry.payload_variant is a oneof: setting environment after
        # device replaces it (proto oneof semantics), it does not merge.
        t = telemetry_pb2.Telemetry()
        t.device_metrics.battery_level = 50
        t.environment_metrics.temperature = -3
        payload = decode_packet_payload(
            {
                "id": 3,
                "portnum_name": "TELEMETRY_APP",
                "payload_length": len(t.SerializeToString()),
                "raw_payload": t.SerializeToString(),
            }
        )

        assert payload is not None and payload["decoded"] is True
        sections = _sections(payload)
        assert set(sections) == {"environment_metrics"}
        assert _rows(sections["environment_metrics"])["temperature"] == "-3 °C"

    def test_position_app_uses_generic_protobuf_path(self):
        position = mesh_pb2.Position()
        position.latitude_i = 525000000
        position.longitude_i = 134000000
        raw = position.SerializeToString()
        payload = decode_packet_payload(
            {
                "id": 4,
                "portnum_name": "POSITION_APP",
                "payload_length": len(raw),
                "raw_payload": raw,
            }
        )
        assert payload is not None and payload["decoded"] is True
        assert payload["portnum"] == "POSITION_APP"
        assert payload["data"]["latitude"] == pytest.approx(52.5)
        assert payload["data"]["longitude"] == pytest.approx(13.4)

    def test_empty_payload_returns_none(self):
        assert (
            decode_packet_payload(
                {
                    "id": 5,
                    "portnum_name": "TELEMETRY_APP",
                    "payload_length": 0,
                    "raw_payload": b"",
                }
            )
            is None
        )

    def test_garbage_payload_decode_failure_envelope(self):
        payload = decode_packet_payload(
            {
                "id": 6,
                "portnum_name": "TELEMETRY_APP",
                "payload_length": 3,
                "raw_payload": b"\xff\xfe\xfd",
            }
        )
        assert payload is not None and not payload["decoded"]
        assert payload["error"]

    def test_missing_payload_returns_none(self):
        assert decode_packet_payload({"id": 7, "portnum_name": "TELEMETRY_APP"}) is None


class TestTelemetrySeriesContract:
    """The service wraps repository history; the API route shape is pinned in
    tests/integration/test_node_telemetry.py (series/range/start-end). Here we
    pin the decode->series handoff boundary: every reported field lands in a
    per-metric series with its catalog unit and group."""

    def test_catalog_covers_weather_and_device_fields(self):
        from malla.utils.telemetry_fields import FIELD_META, catalog_series_keys

        assert FIELD_META[("device_metrics", "battery_level")] == ("%", "power")
        assert FIELD_META[("device_metrics", "voltage")] == ("V", "power")
        assert FIELD_META[("device_metrics", "channel_utilization")] == ("%", "radio")
        assert FIELD_META[("environment_metrics", "temperature")] == (
            "°C",
            "environment",
        )
        assert FIELD_META[("environment_metrics", "current")] == ("mA", "power")
        assert FIELD_META[("environment_metrics", "one_wire_temperature")] == (
            "°C",
            "environment",
        )
        assert FIELD_META[("environment_metrics", "wind_speed")] == ("m/s", "weather")
        assert FIELD_META[("environment_metrics", "rainfall_1h")] == ("mm", "weather")
        assert FIELD_META[("air_quality_metrics", "co2")] == ("ppm", "air_quality")
        assert FIELD_META[("power_metrics", "ch1_current")] == ("mA", "power")
        # Text-only host_metrics.user_string is not a numeric series key.
        assert "user_string" not in catalog_series_keys()

    def test_colliding_variant_fields_keep_distinct_keys_or_consistent_groups(self):
        from malla.utils.telemetry_fields import series_meta

        assert series_meta("device_metrics", "voltage") == ("voltage", "V", "power")
        assert series_meta("environment_metrics", "voltage") == (
            "environment_voltage",
            "V",
            "power",
        )
        assert series_meta("environment_metrics", "temperature") == (
            "temperature",
            "°C",
            "environment",
        )
        assert series_meta("health_metrics", "temperature") == (
            "health_temperature",
            "°C",
            "health",
        )
        assert series_meta("device_metrics", "uptime_seconds") == (
            "uptime_seconds",
            "s",
            "system",
        )
        assert series_meta("local_stats", "uptime_seconds") == (
            "uptime_seconds",
            "s",
            "system",
        )
        assert series_meta("host_metrics", "uptime_seconds") == (
            "host_uptime_seconds",
            "s",
            "host",
        )
        assert series_meta("device_metrics", "channel_utilization") == series_meta(
            "local_stats", "channel_utilization"
        )
        assert series_meta("environment_metrics", "one_wire_temperature_0") == (
            "one_wire_temperature_0",
            "°C",
            "environment",
        )

    def test_values_skip_non_numeric_and_non_finite_and_index_repeated(self):
        host = telemetry_pb2.Telemetry()
        host.host_metrics.uptime_seconds = 120
        host.host_metrics.user_string = "linux-gw"
        assert [(sub, field) for _, sub, field in _telemetry_values(host)] == [
            ("host_metrics", "uptime_seconds"),
        ]

        env = telemetry_pb2.Telemetry()
        env.environment_metrics.temperature = float("nan")
        env.environment_metrics.relative_humidity = 50.0
        env.environment_metrics.one_wire_temperature.extend([21.1, 22.5])
        got = {(sub, field): val for val, sub, field in _telemetry_values(env)}
        assert ("environment_metrics", "temperature") not in got
        assert got[("environment_metrics", "relative_humidity")] == pytest.approx(50.0)
        assert got[("environment_metrics", "one_wire_temperature_0")] == pytest.approx(
            21.1
        )
        assert got[("environment_metrics", "one_wire_temperature_1")] == pytest.approx(
            22.5
        )

    def test_series_values_cover_every_reported_field(self):
        """The repository's extraction is schema-driven: a WS85 packet yields
        one series per reading, including ones with no catalog entry."""
        t = telemetry_pb2.Telemetry()
        env = t.environment_metrics
        env.temperature = 24.2
        env.wind_speed = 2.2055554
        env.rainfall_1h = 37.2
        env.one_wire_temperature_ch0 = 21.1

        got = {(sub, field): value for value, sub, field in _telemetry_values(t)}
        assert got[("environment_metrics", "temperature")] == pytest.approx(24.2)
        assert got[("environment_metrics", "wind_speed")] == pytest.approx(2.2055554)
        assert got[("environment_metrics", "rainfall_1h")] == pytest.approx(37.2)
        assert got[
            ("environment_metrics", "one_wire_temperature_ch0")
        ] == pytest.approx(21.1)

    def test_rows_and_values_skip_absent_fields_but_keep_zero(self):
        t = telemetry_pb2.Telemetry()
        t.device_metrics.battery_level = 0
        t.device_metrics.voltage = 4.1

        assert [f["field"] for f in telemetry_rows(t)[0]["fields"]] == [
            "battery_level",
            "voltage",
        ]
        assert [(sub, field) for _, sub, field in _telemetry_values(t)] == [
            ("device_metrics", "battery_level"),
            ("device_metrics", "voltage"),
        ]

    def test_service_history_envelope(self, tmp_path):
        """Service returns the series envelope via the app's configured DB."""
        from malla.config import AppConfig
        from malla.services.node_service import NodeService
        from malla.web_ui import create_app
        from tests.fixtures.database_fixtures import DatabaseFixtures

        db_path = str(tmp_path / "telemetry.db")
        DatabaseFixtures().create_test_database(db_path)
        app = create_app(AppConfig(database_file=db_path))
        app.config["TESTING"] = True
        with app.app_context():
            result = NodeService.get_node_telemetry_history(999999999, range_key="24h")

        assert "series" in result and isinstance(result["series"], dict)
        assert result.get("count", 0) == 0
