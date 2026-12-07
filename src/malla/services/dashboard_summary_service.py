"""One dashboard summary, built once and shared by the page and the API.

The dashboard's server render (``GET /``) and ``GET /api/v1/stats/summary``
must agree: issue #154 was the two of them deriving the gateway count from
different windows, so the tiles doubled on the first auto-refresh. This module
is the single place that assembles the payload; the route renders it and the
v1 endpoint serializes it, so a number cannot drift between the two.
"""

import logging
import time
from typing import Any

from ..database.repositories import DashboardRepository
from ..utils.formatting import iso_utc
from .analytics_service import AnalyticsService
from .gateway_service import GatewayService

logger = logging.getLogger(__name__)


class DashboardSummaryService:
    """Assemble the dashboard payload consumed by both the page and v1."""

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

        return {
            "range": range_key,
            "tz_offset": tz_offset,
            "totals": totals,
            "activity": {
                "granularity": timeline.get("granularity"),
                "buckets": timeline.get("buckets", []),
                "pending": timeline.get("pending", False),
            },
            "top_nodes": top_nodes,
            "signal_quality": analytics.get("signal_quality", {}),
            "transport_types": analytics.get("packet_types", []),
        }

    @staticmethod
    def template_context(summary: dict[str, Any]) -> dict[str, Any]:
        """Derive the template's display fields from one summary payload.

        Formatting lives here (not in the template and not in the page's JS)
        so the first paint and every refresh read the same numbers; the
        template renders these strings and the JS recomputes them from the
        identical v1 payload.
        """
        totals = summary["totals"]
        seen_7d = totals.get("nodes_seen_7d") or 0
        active_24h = totals.get("active_nodes_24h") or 0
        coverage_pct = round(active_24h / seen_7d * 100) if seen_7d > 0 else 0
        success_rate = totals.get("success_rate") or 0
        gateways_24h = totals.get("gateway_count_24h") or 0
        gateways_all = totals.get("gateway_count_all") or 0
        return {
            "summary": summary,
            "totals": totals,
            "activity_pct": coverage_pct,
            "coverage_class": (
                "bg-success"
                if coverage_pct >= 70
                else "bg-warning"
                if coverage_pct >= 40
                else "bg-danger"
            ),
            "success_bar_class": (
                "bg-success"
                if success_rate >= 95
                else "bg-warning"
                if success_rate >= 85
                else "bg-danger"
            ),
            "success_accent": (
                "accent-success"
                if success_rate >= 95
                else "accent-warning"
                if success_rate >= 85
                else "accent-danger"
            ),
            "gateway_diversity": (
                min(100, gateways_24h * 10) if gateways_24h <= 10 else 100
            ),
            "gateways_24h": gateways_24h,
            "gateways_all": gateways_all,
            "gateways_hint": f"{gateways_24h} in 24h · {gateways_all} all time",
            "gateways_note": (
                f"{gateways_24h} heard in 24h ({gateways_all} all time)"
                " — more sources, better reliability"
            ),
            "rssi_display": DashboardSummaryService._rssi_display(
                summary.get("signal_quality", {}).get("avg_rssi")
            ),
            "has_packet_types": bool(summary.get("transport_types")),
            "built_at": iso_utc(time.time()),
        }

    @staticmethod
    def _rssi_display(rssi: Any) -> str:
        """Same one-decimal rendering as the template's ``format_rssi``."""
        if rssi is None:
            return "N/A"
        try:
            return f"{float(rssi):.1f}"
        except (TypeError, ValueError):
            return str(rssi)
