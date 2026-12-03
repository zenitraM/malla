"""
Integration tests for packet routes
"""

import pytest


def _insert_weather_telemetry() -> int:
    """Seed a WS85 environment packet (#96) and return its packet id."""
    from meshtastic.protobuf import telemetry_pb2

    from src.malla.database.connection import get_db_connection

    t = telemetry_pb2.Telemetry()
    env = t.environment_metrics
    env.temperature = 24.2
    env.wind_direction = 167
    env.wind_speed = 2.2055554
    env.wind_gust = 4.0
    env.rainfall_1h = 37.2
    env.one_wire_temperature_ch0 = 21.1
    raw = t.SerializeToString()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO packet_history
                (timestamp, topic, from_node_id, to_node_id, portnum,
                 portnum_name, gateway_id, channel_id, mesh_packet_id,
                 payload_length, raw_payload, processed_successfully)
            VALUES (?, 'molla/test', 1, 4294967295, 67, 'TELEMETRY_APP',
                    '!aabbccdd', 'LongFast', 515151, ?, ?, 1)
            """,
            (1_700_100_100, len(raw), raw),
        )
        packet_id = cursor.lastrowid
        conn.commit()
        assert packet_id is not None
        return packet_id
    finally:
        conn.close()


class TestPacketRoutes:
    """Test packet-related routes."""

    def test_packets_page_renders(self, client):
        """Test that the packets page renders successfully."""
        response = client.get("/packets")
        assert response.status_code == 200
        assert b"Packets" in response.data
        assert b"packetsTable" in response.data  # Table container ID

    def test_packet_detail_page_renders(self, client):
        """Test that a packet detail page renders successfully."""
        # First, get a packet ID from the database
        from src.malla.database.repositories import PacketRepository

        # Get the first packet
        result = PacketRepository.get_packets(limit=1, offset=0)
        if result["packets"]:
            packet_id = result["packets"][0]["id"]

            # Test the packet detail page
            response = client.get(f"/packet/{packet_id}")
            assert response.status_code == 200
            assert b"Packet #" in response.data
            assert str(packet_id).encode() in response.data
        else:
            pytest.skip("No packets available for testing")

    def test_packet_detail_not_found(self, client):
        """Test that non-existent packet returns 404."""
        response = client.get("/packet/999999")
        assert response.status_code == 404
        assert b"Packet not found" in response.data

    def test_packet_detail_graph_payload_has_mesh_ids_and_locations(self, client):
        """The packet-page graph payload keeps mesh_packet_id on its paths and
        attaches node locations for hop-distance badges.

        Regression guard for the combined traceroute graph: paths are keyed
        by mesh packet id in the receptions sidebar, and the front-end
        computes hop distances from the locations payload.
        """
        from src.malla.database.connection import get_db_connection
        from src.malla.routes.packet_routes import get_packet_details

        # Tomate Base (1819569748) traceroute: its route nodes all have
        # fixture positions (NYC coordinates).
        conn = get_db_connection()
        row = conn.execute(
            "SELECT id, mesh_packet_id FROM packet_history "
            "WHERE from_node_id = ? AND portnum_name = 'TRACEROUTE_APP' "
            "ORDER BY timestamp DESC LIMIT 1",
            (1819569748,),
        ).fetchone()
        conn.close()

        if row is None:
            pytest.skip("No Tomate Base traceroute in fixture data")

        details = get_packet_details(row["id"])
        assert details is not None

        graph = details["packet_graph_data"]
        node_ids = {node["id"] for node in graph["nodes"]}

        # The route (source -> Epsilon -> destination) is in the graph…
        assert {1819569748, 555666777, 2147483647} <= node_ids

        # …every path keeps the mesh packet id it was correlated under…
        assert graph["paths"]
        assert all(
            path["mesh_packet_id"] == row["mesh_packet_id"] for path in graph["paths"]
        )

        # …and located nodes are exposed for hop-distance badges.
        locations = graph["locations"]
        assert locations[1819569748]["lat"] == pytest.approx(40.7128)
        assert locations[1819569748]["lon"] == pytest.approx(-74.006)
        assert locations[555666777]["lat"] == pytest.approx(40.7831)

    def test_packet_detail_mesh_packet_id_zero_not_correlated(self, client):
        """mesh_packet_id=0 is the "unset" sentinel, not a real packet id.

        Correlating receptions on it would merge every zero-id row into one
        giant reception list (issue #146 reported 100 MiB packet pages for
        databases with tens of thousands of mesh_packet_id=0 rows).
        """
        from src.malla.database.connection import get_db_connection
        from src.malla.routes.packet_routes import get_packet_details

        base_id = 9146000
        rows = [
            # (id, timestamp, from_node_id, portnum, mesh_packet_id)
            (base_id + 1, 1_700_000_000, 111111, 1, 0),  # packet under test
            (
                base_id + 2,
                1_700_000_001,
                111111,
                1,
                0,
            ),  # same sender, +1s: real reception
            (
                base_id + 3,
                1_700_000_500,
                111111,
                1,
                0,
            ),  # same sender, far later: unrelated
            (base_id + 4, 1_700_000_000, 222222, 1, 0),  # different sender: unrelated
            (base_id + 5, 1_700_000_000, 111111, 6, 0),  # different portnum: unrelated
        ]
        conn = get_db_connection()
        try:
            conn.executemany(
                """
                INSERT INTO packet_history
                    (id, timestamp, topic, from_node_id, portnum, portnum_name,
                     gateway_id, mesh_packet_id, payload_length,
                     processed_successfully)
                VALUES (?, ?, 'molla/test', ?, ?, 'TEXT_MESSAGE_APP',
                        '!aabbccdd', ?, 0, 1)
                """,
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        details = get_packet_details(base_id + 1)
        assert details is not None

        # The zero id is treated as missing: time-based correlation is used.
        assert details["packet"]["mesh_packet_id"] is None
        assert details["correlation_method"] == "time_based"

        # Only the genuinely-matching reception is correlated — never every
        # mesh_packet_id=0 row in the database.
        assert [r["id"] for r in details["other_receptions"]] == [base_id + 2]

    def test_packet_detail_renders_28_header_fields_and_status_payload(self, client):
        """A 2.8.x-era packet exposes transport, signature and status payload."""
        import json

        from meshtastic import mesh_pb2, mqtt_pb2

        from src.malla.database.connection import get_db_connection

        status = mesh_pb2.StatusMessage(status="seaside node").SerializeToString()
        mesh_packet = mesh_pb2.MeshPacket(
            transport_mechanism=mesh_pb2.MeshPacket.TransportMechanism.TRANSPORT_LORA,
            xeddsa_signed=True,
            ack_proof_status=mesh_pb2.MeshPacket.AckProofStatus.ACK_PROOF_VALID,
        )
        envelope = mqtt_pb2.ServiceEnvelope()
        envelope.packet.CopyFrom(mesh_packet)
        raw_envelope = envelope.SerializeToString()
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO packet_history
                    (timestamp, topic, from_node_id, to_node_id, portnum,
                     portnum_name, gateway_id, channel_id, mesh_packet_id,
                     payload_length, raw_payload, processed_successfully,
                     channel_index, raw_service_envelope)
                VALUES (?, 'molla/test', 1, 4294967295, 36, 'NODE_STATUS_APP',
                        '!aabbccdd', 'LongFast', 424242, ?, ?, 1, 2, ?)
                """,
                (
                    1_700_100_000,
                    len(status),
                    status,
                    raw_envelope,
                ),
            )
            packet_id = cursor.lastrowid
            conn.commit()
        finally:
            conn.close()

        response = client.get(f"/api/v1/packets/{packet_id}")
        assert response.status_code == 200
        payload = json.loads(response.data)["data"]
        packet = payload["packet"]

        assert packet["channel_index"] == 2
        assert packet["transport_mechanism_name"] == "TRANSPORT_LORA"
        assert packet["xeddsa_signed"] == 1
        assert packet["ack_proof_status_name"] == "ACK_PROOF_VALID"
        assert payload["payload_info"]["data"]["status"] == "seaside node"

        page = client.get(f"/packet/{packet_id}")
        assert page.status_code == 200
        assert b"TRANSPORT_LORA" in page.data
        assert b"XEdDSA signed" in page.data
        assert b"seaside node" in page.data

    def test_packet_detail_renders_every_weather_sensor(self, client):
        """Regression for #96: the packet page shows every environment field the
        node reported, not just temperature."""
        packet_id = _insert_weather_telemetry()

        page = client.get(f"/packet/{packet_id}")
        assert page.status_code == 200
        body = page.data.decode()
        for expected in (
            "Environment Metrics",
            "Temperature:",
            "24.2 °C",
            "Wind Speed:",
            "2.206 m/s",
            "Wind Gust:",
            "Rainfall 1h:",
            "37.2 mm",
            "One Wire Temperature Ch0:",
            "21.1 °C",
        ):
            assert expected in body

        # The v1 JSON detail endpoint keeps raw numeric fields alongside sections.
        api_resp = client.get(f"/api/v1/packets/{packet_id}")
        assert api_resp.status_code == 200
        payload_data = api_resp.get_json()["data"]["payload_info"]["data"]
        assert payload_data["environment_metrics"]["wind_speed"] == pytest.approx(
            2.2055554, abs=1e-5
        )
        assert payload_data["environment_metrics"]["rainfall_1h"] == pytest.approx(37.2)
        assert payload_data["sections"][0]["sub_message"] == "environment_metrics"
