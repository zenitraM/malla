"""Integration tests for the node reach page (``/node/<id>/reach``)."""

import pytest

# Fixture node with TEXT_MESSAGE_APP packets heard by several gateways.
REACH_NODE = 1128074276  # 0x433d0c24, "Test Gateway Alpha"
# Fixture node whose packets were never forwarded to a gateway.
SILENT_NODE = 2004318071  # "Test Mesh Node Hotel"


class TestNodeReachRoute:
    @pytest.mark.integration
    def test_reach_page_renders_report(self, client):
        response = client.get(f"/node/{REACH_NODE}/reach")

        assert response.status_code == 200
        body = response.data
        assert b"Node reach" in body
        assert b"Test Gateway Alpha" in body
        assert b"Who hears this node" in body
        assert b"Reach over time" in body
        assert b"reachTimeline" in body
        # Gateway rows list the fixture gateways and link back to their packets.
        assert b"!11110001" in body
        assert b"Audience distribution" in body
        assert b"/packets?from_node=" in body

    @pytest.mark.integration
    def test_reach_page_accepts_hex_node_id(self, client):
        response = client.get("/node/!433d0c24/reach")

        assert response.status_code == 200
        assert b"Test Gateway Alpha" in response.data

    @pytest.mark.integration
    def test_reach_page_without_reachable_packets(self, client):
        response = client.get(f"/node/{SILENT_NODE}/reach")

        assert response.status_code == 200
        assert b"No reachable transmissions" in response.data
        assert b"Who hears this node" not in response.data

    @pytest.mark.integration
    @pytest.mark.parametrize("query", ["?days=0", "?days=100000", "?days=nope"])
    def test_reach_page_clamps_window(self, client, query):
        response = client.get(f"/node/{REACH_NODE}/reach{query}")

        assert response.status_code == 200
        assert b"Node reach" in response.data

    @pytest.mark.integration
    def test_reach_page_unknown_node(self, client):
        response = client.get("/node/999999999/reach")

        assert response.status_code == 404
        assert b"Node not found" in response.data

    @pytest.mark.integration
    def test_reach_page_invalid_node_id(self, client):
        response = client.get("/node/not-a-node/reach")

        assert response.status_code == 400
        assert b"Invalid node ID format" in response.data
