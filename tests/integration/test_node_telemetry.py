"""Tests for the node telemetry history feature (repository, service, API)."""

import os
import sqlite3
import tempfile
import time

import pytest
from meshtastic import telemetry_pb2

from malla.config import AppConfig, _clear_config_cache
from malla.database.repositories import NodeRepository
from malla.services.node_service import NodeService
from malla.web_ui import create_app
from tests.fixtures.database_fixtures import DatabaseFixtures
from tests.sqlite_cleanup import unlink_sqlite

NODE_ID = 0x11223344


def _env_payload(temperature=None, humidity=None, pressure=None):
    t = telemetry_pb2.Telemetry()
    if temperature is not None:
        t.environment_metrics.temperature = temperature
    if humidity is not None:
        t.environment_metrics.relative_humidity = humidity
    if pressure is not None:
        t.environment_metrics.barometric_pressure = pressure
    return t.SerializeToString()


def _device_payload(battery=None, voltage=None):
    t = telemetry_pb2.Telemetry()
    if battery is not None:
        t.device_metrics.battery_level = battery
    if voltage is not None:
        t.device_metrics.voltage = voltage
    return t.SerializeToString()


def _insert_telemetry(db_path, node_id, offset_seconds, raw):
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO packet_history
            (timestamp, topic, from_node_id, portnum, portnum_name,
             payload_length, raw_payload, processed_successfully)
        VALUES (?, ?, ?, 67, 'TELEMETRY_APP', ?, ?, 1)
        """,
        (time.time() - offset_seconds, "msh/test", node_id, len(raw), raw),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def telemetry_client():
    """Flask test client backed by a fixture DB seeded with telemetry packets."""
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp.close()
    DatabaseFixtures().create_test_database(tmp.name)

    # Recent environment + device telemetry (within 1 day)
    for i in range(4):
        _insert_telemetry(tmp.name, NODE_ID, i * 3600, _env_payload(20 + i, 55 + i))
        _insert_telemetry(tmp.name, NODE_ID, i * 3600, _device_payload(90 - i, 4.1))
    # An old environment sample (~10 days ago) — excluded by 1d/7d ranges
    _insert_telemetry(tmp.name, NODE_ID, 10 * 86400, _env_payload(temperature=5))

    _clear_config_cache()
    app = create_app(AppConfig(database_file=tmp.name))
    app.config["TESTING"] = True
    try:
        yield app.test_client()
    finally:
        _clear_config_cache()
        try:
            unlink_sqlite(tmp.name)
        except FileNotFoundError:
            pass


def test_repository_extracts_metrics(telemetry_client):
    db = os.environ["MALLA_DATABASE_FILE"]
    result = NodeRepository.get_node_telemetry_history(NODE_ID)
    series = result["series"]

    assert set(series) >= {
        "temperature",
        "relative_humidity",
        "battery_level",
        "voltage",
    }
    assert series["temperature"]["unit"] == "°C"
    assert series["temperature"]["group"] == "environment"
    assert series["voltage"]["unit"] == "V"
    assert series["voltage"]["group"] == "power"
    # points are [timestamp, value] and ascending in time
    pts = series["temperature"]["points"]
    assert all(len(p) == 2 for p in pts)
    assert pts == sorted(pts, key=lambda p: p[0])
    assert db  # sanity: env override wired by create_app


def test_service_range_filters_old_samples(telemetry_client):
    # The -5°C sample is ~10 days old: present in "all"/30d, absent from 1d/7d.
    all_temps = NodeService.get_node_telemetry_history(NODE_ID, "all")["series"][
        "temperature"
    ]["points"]
    week_temps = NodeService.get_node_telemetry_history(NODE_ID, "7d")["series"][
        "temperature"
    ]["points"]

    assert any(p[1] == 5.0 for p in all_temps)
    assert not any(p[1] == 5.0 for p in week_temps)
    assert len(week_temps) < len(all_temps)


def test_repository_aggregates_with_band(telemetry_client):
    full = NodeRepository.get_node_telemetry_history(NODE_ID)["series"]["temperature"][
        "points"
    ]
    temp = NodeRepository.get_node_telemetry_history(NODE_ID, max_points=3)["series"][
        "temperature"
    ]
    pts = temp["points"]
    band = temp["band"]
    assert "band" in temp and len(band) == len(pts)
    # Aggregated into an averaged line of ~max_points real buckets (break markers
    # excluded), each with a mean ± σ band entry.
    real = [p for p in pts if p[1] is not None]
    assert 0 < len(real) <= 3
    # The ~10-day-old sample is isolated by a gap, so the series is split into two
    # runs joined by a break marker (a None entry) — no line drawn across the gap.
    assert any(p[1] is None for p in pts)
    # The band is mean ± k·σ (clamped to observed values), so the line always
    # stays inside it and never claims a value outside the raw data's range.
    raw_lo = min(p[1] for p in full)
    raw_hi = max(p[1] for p in full)
    for p, b in zip(pts, band, strict=True):
        if p[1] is not None:
            assert b[1] <= p[1] <= b[2]
            assert raw_lo <= b[1] and b[2] <= raw_hi


def test_api_endpoint_returns_series(telemetry_client):
    resp = telemetry_client.get(f"/api/node/{NODE_ID}/telemetry?range=7d")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["range"] == "7d"
    assert data["count"] > 0
    assert "temperature" in data["series"]
    assert data["series"]["battery_level"]["group"] == "power"


def test_api_defaults_and_validates_range(telemetry_client):
    # Unknown range falls back to the 7d default rather than erroring.
    resp = telemetry_client.get(f"/api/node/{NODE_ID}/telemetry?range=bogus")
    assert resp.status_code == 200
    assert resp.get_json()["range"] == "7d"


def test_api_start_end_window(telemetry_client):
    # An explicit start/end window (last day) overrides range and excludes the
    # ~10-day-old sample — this backs the charts' zoom-to-detail refetch.
    now = time.time()
    resp = telemetry_client.get(
        f"/api/node/{NODE_ID}/telemetry?start={now - 86400}&end={now}"
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["start"] and data["end"]
    assert "decimated" in data
    temps = data["series"].get("temperature", {}).get("points", [])
    assert temps and not any(p[1] == 5.0 for p in temps)


def test_api_empty_for_node_without_telemetry(telemetry_client):
    resp = telemetry_client.get("/api/node/0x99999999/telemetry?range=all")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["series"] == {}
    assert data["count"] == 0


def test_weather_station_series_reach_the_api(telemetry_client):
    """Regression for #96: a WS85 reports wind, rain and one-wire probes in the
    same environment_metrics block as temperature. Every reported field must
    become its own series, at the values the node sent (no scaling)."""
    db = os.environ["MALLA_DATABASE_FILE"]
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
    _insert_telemetry(db, NODE_ID, 0, t.SerializeToString())

    resp = telemetry_client.get(f"/api/node/{NODE_ID}/telemetry?range=1d")
    assert resp.status_code == 200
    series = resp.get_json()["series"]

    # The fixture already seeds other recent packets; this test only cares that
    # every WS85 field is present alongside them.
    assert {
        "wind_speed",
        "wind_gust",
        "wind_lull",
        "wind_direction",
        "rainfall_1h",
        "rainfall_24h",
        "one_wire_temperature_ch0",
        "environment_voltage",
    } <= set(series)
    assert series["wind_speed"]["unit"] == "m/s"
    assert series["wind_speed"]["group"] == "weather"
    assert series["rainfall_1h"]["unit"] == "mm"
    assert series["one_wire_temperature_ch0"]["unit"] == "°C"
    # Environment voltage stays distinct from the node's device battery voltage.
    assert series["environment_voltage"]["label"] == "Environment Voltage"
    assert series["environment_voltage"]["points"][-1][1] == pytest.approx(4.8)
    assert all(p[1] == pytest.approx(4.1) for p in series["voltage"]["points"])
    # Latest point of the seeded packet carries the sent value (no scaling).
    assert series["wind_speed"]["points"][-1][1] == pytest.approx(2.206, abs=1e-3)
    assert series["rainfall_1h"]["points"][-1][1] == pytest.approx(37.2)


def test_v1_telemetry_handles_host_user_string_and_indexed_metric_filter(
    telemetry_client,
):
    """HostMetrics.user_string must not crash telemetry history, host uptime
    must not mix with device uptime, and the v1 metric filter accepts indexed
    series reported by the node."""
    db = os.environ["MALLA_DATABASE_FILE"]
    conn = sqlite3.connect(db)
    conn.execute(
        """
        INSERT OR IGNORE INTO node_info (node_id, hex_id, long_name, short_name)
        VALUES (?, ?, 'Telemetry Test Node', 'TTN')
        """,
        (NODE_ID, f"!{NODE_ID:08x}"),
    )
    conn.commit()
    conn.close()

    host = telemetry_pb2.Telemetry()
    host.host_metrics.uptime_seconds = 90000
    host.host_metrics.freemem_bytes = 2_147_483_648
    host.host_metrics.user_string = "gateway-alpha"
    _insert_telemetry(db, NODE_ID, 60, host.SerializeToString())

    dev = telemetry_pb2.Telemetry()
    dev.device_metrics.uptime_seconds = 3600
    _insert_telemetry(db, NODE_ID, 30, dev.SerializeToString())

    env = telemetry_pb2.Telemetry()
    env.environment_metrics.one_wire_temperature.extend([21.1, 22.5])
    _insert_telemetry(db, NODE_ID, 10, env.SerializeToString())

    resp = telemetry_client.get(f"/api/v1/nodes/{NODE_ID}/telemetry?range=1d")
    assert resp.status_code == 200
    series = resp.get_json()["data"]["series"]
    assert "user_string" not in series
    assert series["host_uptime_seconds"]["group"] == "host"
    assert series["host_uptime_seconds"]["points"][-1][1] == 90000
    assert series["uptime_seconds"]["group"] == "system"
    assert series["uptime_seconds"]["points"][-1][1] == 3600
    assert series["one_wire_temperature_0"]["unit"] == "°C"
    assert series["one_wire_temperature_1"]["points"][-1][1] == pytest.approx(22.5)

    filtered = telemetry_client.get(
        f"/api/v1/nodes/{NODE_ID}/telemetry?range=1d&metric=host_uptime_seconds,one_wire_temperature_0"
    )
    assert filtered.status_code == 200
    assert set(filtered.get_json()["data"]["series"]) == {
        "host_uptime_seconds",
        "one_wire_temperature_0",
    }
