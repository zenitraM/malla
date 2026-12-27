"""POSITION_APP and opted-in MapReport share one map decode path."""

from __future__ import annotations

import pytest
from meshtastic import mesh_pb2, mqtt_pb2

from malla.utils.reported_position import decode_reported_position

pytestmark = pytest.mark.unit


def test_position_app_decodes():
    position = mesh_pb2.Position()
    position.latitude_i = int(52.5 * 1e7)
    position.longitude_i = int(13.4 * 1e7)
    position.altitude = 40
    decoded = decode_reported_position(3, position.SerializeToString())
    assert decoded is not None
    assert decoded["latitude"] == pytest.approx(52.5)
    assert decoded["altitude"] == 40


def test_map_report_requires_opt_in():
    report = mqtt_pb2.MapReport()
    report.latitude_i = int(48.1 * 1e7)
    report.longitude_i = int(11.5 * 1e7)
    report.has_opted_report_location = False
    assert decode_reported_position(73, report.SerializeToString()) is None

    report.has_opted_report_location = True
    decoded = decode_reported_position(73, report.SerializeToString())
    assert decoded is not None
    assert decoded["longitude"] == pytest.approx(11.5)
