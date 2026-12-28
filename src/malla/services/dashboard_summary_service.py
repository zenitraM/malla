"""The dashboard summary payload, built once and served only by the API.

``GET /api/v1/stats/summary`` is the dashboard's single data source: the page
is a shell whose JS fills every tile from this payload on load and on each
refresh. Issue #154 was the page's server render deriving the gateway count
from a different window than the refresh; with one writer there is nothing to
disagree, and the page no longer touches the database at all.
"""

import logging
from typing import Any

from ..database.repositories import DashboardRepository
from ..utils.formatting import iso_utc
from .analytics_service import AnalyticsService
from .gateway_service import GatewayService

logger = logging.getLogger(__name__)


class DashboardSummaryService:
    """Assemble the payload ``GET /api/v1/stats/summary`` returns."""

    RANGES: frozenset[str] = AnalyticsService.TIMELINE_RANGES

    @staticmethod
    def build(range_key: str = "24h", tz_offset: int = 0) -> dict[str, Any]:
        """Build the dashboard summary for one window.

        ``range_key`` is one of :attr:`RANGES` (unknown values fall back to
        24h); ``tz_offset`` is the viewer's minutes east of UTC, clamped to the
        real-world UTC-12..UTC+14 range. Totals stay on the 24h/all-time
        windows the tiles label; ``range_key`` only drives the activity
        timeline.
        """
        if range_key not in DashboardSummaryService.RANGES:
            range_key = "24h"
        tz_offset = max(-720, min(840, tz_offset))

        dashboard = DashboardRepository.get_stats()
        analytics = AnalyticsService.get_analytics_data()
        timeline = AnalyticsService.get_activity_timeline(
            range_key=range_key, tz_offset_minutes=tz_offset
        )

        top_nodes = analytics.get("top_nodes", [])
        for node in top_nodes:
            if isinstance(node, dict) and isinstance(
                node.get("last_seen"), int | float
            ):
                node["last_seen"] = iso_utc(node["last_seen"])

        totals = {
            key: dashboard[key]
            for key in (
                "total_nodes",
                "active_nodes_24h",
                "nodes_seen_7d",
                "total_packets",
                "recent_packets",
                "success_rate",
            )
        }
        # Both gateway windows, from the same rollup the tiles label: the
        # all-time gateway collection's pagination total is a different
        # metric and must never feed the 24h tile (#154).
        totals["gateway_count_24h"] = GatewayService.get_gateway_count(hours=24)
        totals["gateway_count_all"] = GatewayService.get_gateway_count(hours=None)

        node_stats = analytics.get("node_statistics") or {}
        return {
            "range": range_key,
            "tz_offset": tz_offset,
            "totals": totals,
            "activity": {
                "granularity": timeline.get("granularity"),
                "buckets": timeline.get("buckets", []),
                "pending": timeline.get("pending", False),
            },
            "activity_distribution": node_stats.get("activity_distribution")
            or {
                "very_active": 0,
                "moderately_active": 0,
                "lightly_active": 0,
                "inactive": 0,
            },
            "top_nodes": top_nodes,
            "signal_quality": analytics.get("signal_quality", {}),
            "transport_types": analytics.get("packet_types", []),
        }
