"""
Node-related routes for the Meshtastic Mesh Health Web UI
"""

import logging

from flask import Blueprint, render_template

from ..database.reach_repository import get_node_reach

# Import from the new modular architecture
from ..database.repositories import NodeRepository

logger = logging.getLogger(__name__)
node_bp = Blueprint("node", __name__)


@node_bp.route("/nodes")
def nodes():
    """Node browser page using modern table interface."""
    logger.info("Nodes route accessed")
    try:
        logger.info("Nodes page rendered")
        return render_template("nodes.html")
    except Exception as e:
        logger.error(f"Error in nodes route: {e}")
        return f"Nodes error: {e}", 500


@node_bp.route("/node/<node_id>")
def node_detail(node_id):
    """Node detail page showing comprehensive information about a specific node."""
    logger.info(f"Node detail route accessed for node {node_id}")
    try:
        # Handle both hex ID and integer node ID
        if isinstance(node_id, str) and node_id.startswith("!"):
            node_id_int = int(node_id[1:], 16)
        elif isinstance(node_id, str) and not node_id.isdigit():
            try:
                node_id_int = int(node_id, 16)
            except ValueError:
                return "Invalid node ID format", 400
        else:
            node_id_int = int(node_id)

        # Get node details using the repository
        node_details = NodeRepository.get_node_details(node_id_int)
        if not node_details:
            return "Node not found", 404

        logger.info("Node detail page rendered successfully")
        return render_template("node_detail.html", **node_details)
    except Exception as e:
        logger.error(f"Error in node detail route: {e}")
        return f"Node detail error: {e}", 500


def _parse_node_id(node_id: str) -> int | None:
    """Parse a node id given as decimal, hex, or '!hex'."""
    if isinstance(node_id, str) and node_id.startswith("!"):
        try:
            return int(node_id[1:], 16)
        except ValueError:
            return None
    if isinstance(node_id, str) and not node_id.isdigit():
        try:
            return int(node_id, 16)
        except ValueError:
            return None
    try:
        return int(node_id)
    except ValueError:
        return None


@node_bp.route("/node/<node_id>/reach")
def node_reach(node_id):
    """Reach report: how far a node's packets get, over time and by gateway."""
    node_id_int = _parse_node_id(node_id)
    if node_id_int is None:
        return "Invalid node ID format", 400

    node_details = NodeRepository.get_node_details(node_id_int)
    if not node_details:
        return "Node not found", 404

    from flask import request

    try:
        days = min(max(int(request.args.get("days", 14)), 1), 90)
    except ValueError:
        days = 14

    reach = get_node_reach(node_id_int, days=days)
    return render_template(
        "reach.html", node=node_details["node"], reach=reach, days=days
    )
