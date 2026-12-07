"""
Main routes for the Meshtastic Mesh Health Web UI
"""

import logging

from flask import Blueprint, render_template, request

# Import from the new modular architecture
from ..services.dashboard_summary_service import DashboardSummaryService

logger = logging.getLogger(__name__)
main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def dashboard():
    """Dashboard route with network statistics.

    The page renders ``DashboardSummaryService.build`` — the exact payload
    ``GET /api/v1/stats/summary`` returns — so the first paint and every
    auto-refresh read the same numbers (#154: the tiles used to mix a 24h
    server render with an all-time API refresh).
    """
    # No local fallback: an uninitialized database raises
    # ``sqlite3.OperationalError`` and the app-wide handler answers with the
    # bootstrap guidance page (503), which is what the preflight contract
    # expects. Swallowing it here would hide that guidance behind a 500.
    summary = DashboardSummaryService.build()
    return render_template(
        "dashboard.html",
        **DashboardSummaryService.template_context(summary),
    )


@main_bp.route("/map")
def map_view():
    """Node location map view."""
    try:
        return render_template("map.html")
    except Exception as e:
        logger.error(f"Error in map route: {e}")
        return f"Map error: {e}", 500


@main_bp.route("/longest-links")
def longest_links():
    """Longest links analysis page."""
    logger.info("Longest links route accessed")
    try:
        return render_template("longest_links.html")
    except Exception as e:
        logger.error(f"Error in longest links route: {e}")
        return f"Longest links error: {e}", 500


@main_bp.route("/line-of-sight")
def line_of_sight():
    """Line of sight analysis tool page."""
    logger.info("Line of sight tool route accessed")
    try:
        # Get optional query parameters for pre-loading analysis
        from_node_id = request.args.get("from")
        to_node_id = request.args.get("to")

        return render_template(
            "line_of_sight.html", from_node_id=from_node_id, to_node_id=to_node_id
        )
    except Exception as e:
        logger.error(f"Error in line of sight route: {e}")
        return f"Line of sight error: {e}", 500
