"""
Analytics service for Meshtastic Mesh Health Web UI
"""

import logging
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from .. import activity_rollup
from ..database.repositories import NodeRepository, _pinned_index_hint
from ..utils.signal_quality import rssi_valid_sql, snr_valid_sql
from ..database import dialect

logger = logging.getLogger(__name__)


def _signal_index_hint() -> str:
    """``INDEXED BY`` for the signal index, or nothing while it is missing.

    The BLOCKING migration builds ``idx_packet_history_signal_time`` over the
    full packet_history on first boot; until then the pinned query raises
    ``no such index``. Running unpinned is correct but scans more rows, so
    this is a degradation window, not a behavior change once built. The probe
    is cached, so steady-state adds no per-request catalog reads.
    """
    from ..database.connection import pinned_index_available

    from ..database import dialect

    return dialect.indexed_by(
        "idx_packet_history_signal_time",
        available=pinned_index_available("idx_packet_history_signal_time"),
    )


# NOTE: Lightweight, in-process cache so that repeated calls in a short period
# do not hit the database multiple times. This is intentionally simple to keep
# dependencies minimal; for a multi-process deployment a proper cache (e.g.
# Redis) should be used instead.


def _current_flask_app() -> Any:
    """Capture the active Flask app (if any) so background threads resolve the same DB."""
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            return current_app._get_current_object()  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - Flask absent or outside app context
        pass
    return None


class AnalyticsService:
    """Service for analytics and statistical calculations."""

    # (gateway_id, from_node, hop_count) → (timestamp, data)
    _CACHE: dict[
        tuple[str | None, int | None, int | None], tuple[float, dict[str, Any]]
    ] = {}
    _CACHE_TTL_SEC: int = 60  # one minute cache window
    _CACHE_LOCK = threading.Lock()
    _CACHE_REFRESHING: set[tuple[str | None, int | None, int | None]] = set()

    @staticmethod
    def get_analytics_data(
        gateway_id: str | None = None,
        from_node: int | None = None,
        hop_count: int | None = None,
    ) -> dict[str, Any]:
        """Get comprehensive analytics data for the dashboard.

        Fresh cache hits return immediately. Expired entries are served
        stale-while-revalidate: the caller gets the previous payload while a
        daemon thread recomputes it, so a 30s dashboard auto-refresh never
        blocks a request for the full multi-second aggregation.
        """

        cache_key = (gateway_id, from_node, hop_count)
        now_ts = time.time()

        with AnalyticsService._CACHE_LOCK:
            cached = AnalyticsService._CACHE.get(cache_key)
            if cached and (now_ts - cached[0] < AnalyticsService._CACHE_TTL_SEC):
                return cached[1]
            start_refresh = (
                cached is not None
                and cache_key not in AnalyticsService._CACHE_REFRESHING
            )
            if start_refresh:
                AnalyticsService._CACHE_REFRESHING.add(cache_key)

        if cached is not None:
            if start_refresh:
                app = _current_flask_app()
                try:
                    threading.Thread(
                        target=AnalyticsService._refresh_analytics_cache,
                        args=(cache_key, gateway_id, from_node, hop_count, app),
                        name="malla-analytics-refresh",
                        daemon=True,
                    ).start()
                except Exception:  # noqa: BLE001 - never leave key stuck refreshing
                    with AnalyticsService._CACHE_LOCK:
                        AnalyticsService._CACHE_REFRESHING.discard(cache_key)
            return cached[1]

        logger.info(
            "Computing analytics data (cache miss): gateway_id=%s, from_node=%s, hop_count=%s",
            gateway_id,
            from_node,
            hop_count,
        )

        try:
            result = AnalyticsService._compute_analytics_data(
                gateway_id, from_node, hop_count, now_ts
            )
            with AnalyticsService._CACHE_LOCK:
                AnalyticsService._CACHE[cache_key] = (now_ts, result)
            logger.info("Analytics data computed successfully (cached)")
            return result
        except Exception as e:
            logger.error(f"Error getting analytics data: {e}")
            raise

    @staticmethod
    def _refresh_analytics_cache(
        cache_key: tuple[str | None, int | None, int | None],
        gateway_id: str | None,
        from_node: int | None,
        hop_count: int | None,
        app: Any = None,
    ) -> None:
        """Recompute one stale cache entry off the request path."""
        ctx = app.app_context() if app is not None else nullcontext()
        try:
            with ctx:
                now_ts = time.time()
                result = AnalyticsService._compute_analytics_data(
                    gateway_id, from_node, hop_count, now_ts
                )
            with AnalyticsService._CACHE_LOCK:
                AnalyticsService._CACHE[cache_key] = (now_ts, result)
            logger.info("Analytics data refreshed in background")
        except Exception as e:  # noqa: BLE001 - background must never raise
            logger.error("Background analytics refresh failed: %s", e)
        finally:
            with AnalyticsService._CACHE_LOCK:
                AnalyticsService._CACHE_REFRESHING.discard(cache_key)

    @staticmethod
    def _compute_analytics_data(
        gateway_id: str | None,
        from_node: int | None,
        hop_count: int | None,
        now_ts: float,
    ) -> dict[str, Any]:
        """Build the analytics payload (uncached)."""
        # Build filters object
        filters: dict[str, Any] = {}
        if gateway_id:
            filters["gateway_id"] = gateway_id
        if from_node:
            filters["from_node"] = from_node
        if hop_count is not None:
            filters["hop_count"] = hop_count

        twenty_four_hours_ago = now_ts - 24 * 3600
        seven_days_ago = now_ts - 7 * 24 * 3600

        packet_stats = AnalyticsService._get_packet_statistics(
            filters, twenty_four_hours_ago
        )
        node_stats = AnalyticsService._get_node_activity_statistics(
            filters, twenty_four_hours_ago, seven_days_ago
        )
        signal_stats = AnalyticsService._get_signal_quality_statistics(
            filters, twenty_four_hours_ago
        )
        temporal_stats = AnalyticsService._get_temporal_patterns(
            filters, twenty_four_hours_ago
        )
        top_nodes = AnalyticsService._get_top_active_nodes(filters, seven_days_ago)
        packet_types = AnalyticsService._get_packet_type_distribution(
            filters, twenty_four_hours_ago
        )
        gateway_stats = AnalyticsService._get_gateway_distribution(
            filters, twenty_four_hours_ago
        )
        hop_distribution = AnalyticsService._get_hop_distribution(
            filters, twenty_four_hours_ago
        )

        result = {
            "packet_statistics": packet_stats,
            "node_statistics": node_stats,
            "signal_quality": signal_stats,
            "temporal_patterns": temporal_stats,
            "top_nodes": top_nodes,
            "packet_types": packet_types,
            "gateway_distribution": gateway_stats,
            "hop_distribution": hop_distribution,
        }

        return result

    @staticmethod
    def _get_packet_statistics(filters: dict, since_timestamp: float) -> dict[str, Any]:
        """Get basic packet statistics using optimized SQL query."""
        from ..database.connection import get_db_connection

        # Build WHERE clause
        where_conditions: list[str] = ["timestamp >= ?"]
        params: list[Any] = [since_timestamp]

        if filters.get("gateway_id"):
            where_conditions.append("gateway_id = ?")
            params.append(filters["gateway_id"])

        if filters.get("from_node"):
            where_conditions.append("from_node_id = ?")
            params.append(filters["from_node"])

        if filters.get("hop_count") is not None:
            where_conditions.append("(hop_start - hop_limit) = ?")
            params.append(filters["hop_count"])

        where_clause = " AND ".join(where_conditions)

        query = f"""
            SELECT
                COUNT(*) as total_packets,
                SUM(CASE WHEN processed_successfully IS TRUE THEN 1 ELSE 0 END) as successful_packets,
                AVG(CASE WHEN payload_length IS NOT NULL AND payload_length > 0 THEN payload_length END) as avg_payload_size
            FROM packet_history
            WHERE {where_clause}
        """

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(query, params)
        row = cursor.fetchone()
        conn.close()

        total_packets = row["total_packets"] or 0
        successful_packets = row["successful_packets"] or 0
        success_rate = (
            (successful_packets / total_packets * 100) if total_packets > 0 else 0
        )

        return {
            "total_packets": total_packets,
            "successful_packets": successful_packets,
            "failed_packets": total_packets - successful_packets,
            "success_rate": round(success_rate, 2),
            "average_payload_size": round(row["avg_payload_size"] or 0, 2),
        }

    @staticmethod
    def _get_node_activity_statistics(
        filters: dict, since_timestamp: float, seven_days_ago: float
    ) -> dict[str, Any]:
        """Get node activity statistics using optimized SQL query."""
        from ..database.connection import get_db_connection

        conn = get_db_connection()
        cursor = conn.cursor()

        # Get total node count
        cursor.execute("SELECT COUNT(*) as total_nodes FROM node_info")
        total_nodes = cursor.fetchone()["total_nodes"]

        # Build WHERE clause for packet filtering
        where_conditions: list[str] = ["timestamp >= ?"]
        params: list[Any] = [since_timestamp]

        if filters.get("gateway_id"):
            where_conditions.append("gateway_id = ?")
            params.append(filters["gateway_id"])

        where_clause = " AND ".join(where_conditions)

        # Get node activity distribution using SQL aggregation. The
        # capture-maintained hourly rollup holds (node, packets) rows already
        # summed per hour, so the trailing-24h distribution reads thousands of
        # rows instead of grouping the multi-gigabyte packet table. The live
        # query remains the fallback for a fresh/backfilling database, and is
        # the only path when gateway/node/hop filters narrow the set.
        activity_row = None
        uses_filters = bool(
            filters.get("gateway_id")
            or filters.get("from_node")
            or filters.get("hop_count") is not None
        )
        if not uses_filters:
            hour_floor = int(since_timestamp // 3600)
            activity_row = cursor.execute(
                """
                WITH node_activity AS (
                    SELECT node_id, SUM(packet_count) as packet_count
                    FROM node_hour_rollup
                    WHERE hour_epoch >= ?
                    GROUP BY node_id
                )
                SELECT
                    COUNT(*) as active_nodes,
                    SUM(CASE WHEN packet_count > 100 THEN 1 ELSE 0 END) as very_active,
                    SUM(CASE WHEN packet_count > 10 AND packet_count <= 100 THEN 1 ELSE 0 END) as moderately_active,
                    SUM(CASE WHEN packet_count >= 1 AND packet_count <= 10 THEN 1 ELSE 0 END) as lightly_active
                FROM node_activity
            """,
                (hour_floor,),
            ).fetchone()

        if not activity_row or not activity_row["active_nodes"]:
            cursor.execute(
                f"""
                WITH node_activity AS (
                    SELECT
                        from_node_id,
                        COUNT(*) as packet_count
                    FROM packet_history
                    WHERE from_node_id IS NOT NULL AND {where_clause}
                    GROUP BY from_node_id
                )
                SELECT
                    COUNT(*) as active_nodes,
                    SUM(CASE WHEN packet_count > 100 THEN 1 ELSE 0 END) as very_active,
                    SUM(CASE WHEN packet_count > 10 AND packet_count <= 100 THEN 1 ELSE 0 END) as moderately_active,
                    SUM(CASE WHEN packet_count >= 1 AND packet_count <= 10 THEN 1 ELSE 0 END) as lightly_active
                FROM node_activity
            """,
                params,
            )

            activity_row = cursor.fetchone()

        # Nodes heard from in the trailing 7 days — the reference roster for
        # activity ratios. node_info only ever grows (every node ever seen),
        # so ratios against it decay toward zero as the roster ages; a rolling
        # window measures against nodes that are actually still around.
        seen_params: list[Any] = [seven_days_ago]
        seen_filter = ""
        if filters.get("gateway_id"):
            seen_filter = " AND gateway_id = ?"
            seen_params.append(filters["gateway_id"])
        nodes_seen_7d = 0
        if not seen_filter:
            nodes_seen_7d = (
                cursor.execute(
                    "SELECT COUNT(DISTINCT node_id) FROM node_hour_rollup "
                    "WHERE hour_epoch >= ?",
                    (int(seven_days_ago // 3600),),
                ).fetchone()[0]
                or 0
            )
        if not nodes_seen_7d:
            cursor.execute(
                f"""
                SELECT COUNT(DISTINCT from_node_id) as nodes_seen_7d
                FROM packet_history
                WHERE timestamp >= ? AND from_node_id IS NOT NULL{seen_filter}
            """,
                seen_params,
            )
            nodes_seen_7d = cursor.fetchone()["nodes_seen_7d"] or 0
        conn.close()

        active_nodes = activity_row["active_nodes"] or 0
        # "Inactive" = seen this week but silent in the current window.
        inactive_nodes = max(nodes_seen_7d - active_nodes, 0)

        activity_ranges = {
            "very_active": activity_row["very_active"] or 0,
            "moderately_active": activity_row["moderately_active"] or 0,
            "lightly_active": activity_row["lightly_active"] or 0,
            "inactive": inactive_nodes,
        }

        return {
            "total_nodes": total_nodes,
            "nodes_seen_7d": nodes_seen_7d,
            "active_nodes": active_nodes,
            "inactive_nodes": inactive_nodes,
            "activity_rate": round((active_nodes / nodes_seen_7d * 100), 2)
            if nodes_seen_7d > 0
            else 0,
            "activity_distribution": activity_ranges,
        }

    @staticmethod
    def _get_signal_quality_statistics(
        filters: dict, since_timestamp: float
    ) -> dict[str, Any]:
        """Get signal quality statistics using optimized SQL query."""
        from ..database.connection import get_db_connection

        # Build WHERE clause
        where_conditions: list[str] = ["timestamp >= ?"]
        params: list[Any] = [since_timestamp]

        if filters.get("gateway_id"):
            where_conditions.append("gateway_id = ?")
            params.append(filters["gateway_id"])

        if filters.get("from_node"):
            where_conditions.append("from_node_id = ?")
            params.append(filters["from_node"])

        where_clause = " AND ".join(where_conditions)

        conn = get_db_connection()
        cursor = conn.cursor()
        from ..database.derived_reads import reception_table

        source = reception_table(conn)
        signal_hint = _signal_index_hint() if source == "packet_history" else ""

        # Get signal statistics using SQL aggregation. Every branch restricts
        # itself to plausible values: without the guard a single garbage row
        # (rx_rssi like -1386841926 from a corrupt frame) poisons the average,
        # and the rssi=0 "not provided" sentinel would count as "excellent".
        cursor.execute(
            f"""
            SELECT
                AVG(CASE WHEN {rssi_valid_sql()} THEN rssi END) as avg_rssi,
                AVG(CASE WHEN {snr_valid_sql()} THEN snr END) as avg_snr,
                COUNT(CASE WHEN {rssi_valid_sql()} THEN 1 END) as rssi_count,
                COUNT(CASE WHEN {snr_valid_sql()} THEN 1 END) as snr_count,
                -- RSSI distribution
                SUM(CASE WHEN {rssi_valid_sql()} AND rssi > -70 THEN 1 ELSE 0 END) as rssi_excellent,
                SUM(CASE WHEN {rssi_valid_sql()} AND rssi > -80 AND rssi <= -70 THEN 1 ELSE 0 END) as rssi_good,
                SUM(CASE WHEN {rssi_valid_sql()} AND rssi > -90 AND rssi <= -80 THEN 1 ELSE 0 END) as rssi_fair,
                SUM(CASE WHEN {rssi_valid_sql()} AND rssi <= -90 THEN 1 ELSE 0 END) as rssi_poor,
                -- SNR distribution
                SUM(CASE WHEN {snr_valid_sql()} AND snr > 10 THEN 1 ELSE 0 END) as snr_excellent,
                SUM(CASE WHEN {snr_valid_sql()} AND snr > 5 AND snr <= 10 THEN 1 ELSE 0 END) as snr_good,
                SUM(CASE WHEN {snr_valid_sql()} AND snr > 0 AND snr <= 5 THEN 1 ELSE 0 END) as snr_fair,
                SUM(CASE WHEN {snr_valid_sql()} AND snr <= 0 THEN 1 ELSE 0 END) as snr_poor,
                -- SNR average over RF receptions only (rows with a real RSSI):
                -- gateway self-uplinks store snr=0 "not provided", which would
                -- otherwise pile a fake spike at 0 in the histogram panel.
                AVG(CASE WHEN {snr_valid_sql()} AND {rssi_valid_sql()}
                    THEN snr END) as rf_avg_snr
            FROM {source} {signal_hint}
            WHERE {where_clause}
        """,
            params,
        )

        row = cursor.fetchone()

        # Fine-grained histograms so the dashboard panel shows the real
        # distribution shape instead of four coarse buckets. Bin edges align
        # to clean values via a fixed origin; the SNR histogram counts RF
        # receptions only (rows with a real RSSI) so the snr=0 "not provided"
        # sentinel can't pile a fake spike at 0.
        # Receptions at or above -60 dBm are all "node sitting next to the
        # gateway" — a sparse, meaningless long tail if binned individually —
        # so the last bin accumulates everything above that threshold and the
        # main body keeps its horizontal resolution. Symmetrically, readings
        # below -130 dBm sit at/under the LoRa sensitivity floor (0.03% of
        # traffic, quantization noise like -141): the first bin accumulates
        # them so the axis doesn't jitter with each stray reading.
        rssi_overflow_start = -60
        rssi_underflow_end = -130
        overflow_bin = (rssi_overflow_start - (-150)) // 5
        underflow_bin = (rssi_underflow_end - (-150)) // 5 - 1
        cursor.execute(
            f"""
            SELECT {dialect.least(dialect.greatest(dialect.trunc_int("(rssi + 150) / 5"), "?"), "?")} AS bin,
                   COUNT(*) AS count
            FROM {source} {signal_hint}
            WHERE {where_clause} AND {rssi_valid_sql()}
            GROUP BY bin
            """,
            [underflow_bin, overflow_bin, *params],
        )
        rssi_bins = AnalyticsService._zero_filled_bins(
            cursor.fetchall(), origin=-150, width=5
        )

        cursor.execute(
            f"""
            SELECT {dialect.trunc_int("(snr + 30.0) / 2")} AS bin, COUNT(*) AS count
            FROM {source} {signal_hint}
            WHERE {where_clause} AND {snr_valid_sql()} AND {rssi_valid_sql()}
            GROUP BY bin
            """,
            params,
        )
        snr_bins = AnalyticsService._zero_filled_bins(
            cursor.fetchall(), origin=-30, width=2
        )

        conn.close()

        if not row or (row["rssi_count"] == 0 and row["snr_count"] == 0):
            return {
                "avg_rssi": None,
                "avg_snr": None,
                "rssi_distribution": {},
                "snr_distribution": {},
                "rssi_histogram": {
                    "bin_width": 5,
                    "bins": [],
                    "overflow_start": rssi_overflow_start,
                    "underflow_end": rssi_underflow_end,
                },
                "snr_histogram": {"bin_width": 2, "bins": [], "rf_avg_snr": None},
                "total_measurements": 0,
            }

        rssi_distribution = {
            "excellent": row["rssi_excellent"] or 0,
            "good": row["rssi_good"] or 0,
            "fair": row["rssi_fair"] or 0,
            "poor": row["rssi_poor"] or 0,
        }

        snr_distribution = {
            "excellent": row["snr_excellent"] or 0,
            "good": row["snr_good"] or 0,
            "fair": row["snr_fair"] or 0,
            "poor": row["snr_poor"] or 0,
        }

        return {
            "avg_rssi": round(row["avg_rssi"], 2) if row["avg_rssi"] else None,
            "avg_snr": round(row["avg_snr"], 2) if row["avg_snr"] else None,
            "rssi_distribution": rssi_distribution,
            "snr_distribution": snr_distribution,
            "rssi_histogram": {
                "bin_width": 5,
                "bins": rssi_bins,
                "overflow_start": rssi_overflow_start,
                "underflow_end": rssi_underflow_end,
            },
            "snr_histogram": {
                "bin_width": 2,
                "bins": snr_bins,
                "rf_avg_snr": round(row["rf_avg_snr"], 2)
                if row["rf_avg_snr"] is not None
                else None,
            },
            "total_measurements": max(row["rssi_count"] or 0, row["snr_count"] or 0),
        }

    @staticmethod
    def _zero_filled_bins(
        rows: Any, origin: float, width: float
    ) -> list[dict[str, Any]]:
        """Convert GROUP BY bin rows into a dense [{start, count}] list.

        Bins are indexed from ``origin`` in steps of ``width``; gaps between
        the lowest and highest observed bins are zero-filled so the histogram
        keeps honest holes instead of collapsing them.
        """
        counts = {int(r["bin"]): r["count"] for r in rows}
        if not counts:
            return []
        lo, hi = min(counts), max(counts)
        return [
            {"start": origin + b * width, "count": counts.get(b, 0)}
            for b in range(lo, hi + 1)
        ]

    @staticmethod
    def _get_temporal_patterns(filters: dict, since_timestamp: float) -> dict[str, Any]:
        """Get temporal patterns (hourly breakdown) efficiently using SQL aggregation."""

        from ..database.connection import get_db_connection

        # Build WHERE clause similarly to PacketRepository but simplified (only params we care about)
        where_conditions: list[str] = ["timestamp >= ?"]
        params: list[Any] = [since_timestamp]

        if filters.get("gateway_id"):
            where_conditions.append("gateway_id = ?")
            params.append(filters["gateway_id"])

        if filters.get("from_node"):
            where_conditions.append("from_node_id = ?")
            params.append(filters["from_node"])

        if filters.get("hop_count") is not None:
            where_conditions.append("(hop_start - hop_limit) = ?")
            params.append(filters["hop_count"])

        where_clause = " AND ".join(where_conditions)

        query = f"""
            SELECT
                {dialect.unix_hour("timestamp")} AS hour,
                COUNT(*) AS total_packets,
                SUM(CASE WHEN processed_successfully IS TRUE THEN 1 ELSE 0 END) AS successful_packets
            FROM packet_history
            WHERE {where_clause}
            GROUP BY hour
        """

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(query, params)

        rows = cursor.fetchall()

        hourly_counts: dict[int, int] = defaultdict(int)
        hourly_success: dict[int, int] = defaultdict(int)

        for row in rows:
            hour = int(row["hour"])
            hourly_counts[hour] = row["total_packets"]
            hourly_success[hour] = row["successful_packets"]

        hourly_data: list[dict[str, Any]] = []
        for hour in range(24):
            count = hourly_counts.get(hour, 0)
            success = hourly_success.get(hour, 0)
            success_rate = (success / count * 100) if count > 0 else 0

            hourly_data.append(
                {
                    "hour": hour,
                    "total_packets": count,
                    "successful_packets": success,
                    "success_rate": round(success_rate, 2),
                }
            )

        # Determine peak and quiet hours if any packets exist
        peak_hour = (
            max(hourly_counts, key=lambda x: hourly_counts[x])
            if hourly_counts
            else None
        )
        quiet_hour = (
            min(hourly_counts, key=lambda x: hourly_counts[x])
            if hourly_counts
            else None
        )

        return {
            "hourly_breakdown": hourly_data,
            "peak_hour": peak_hour,
            "quiet_hour": quiet_hour,
        }

    # ------------------------------------------------------------------
    # Activity timeline (dashboard trends panels with a range selector)
    # ------------------------------------------------------------------

    TIMELINE_RANGES: frozenset[str] = frozenset({"24h", "7d", "30d", "all"})

    # (range_key, tz_offset_minutes) → (timestamp, data)
    _TIMELINE_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
    _TIMELINE_LOCK = threading.Lock()
    _TIMELINE_REFRESHING: set[tuple[str, int]] = set()

    @staticmethod
    def get_activity_timeline(
        range_key: str = "7d", tz_offset_minutes: int = 0
    ) -> dict[str, Any]:
        """Get the activity timeline for one of the ranges 24h / 7d / 30d / all.

        Buckets are hourly for 24h and per local calendar day otherwise
        (tz_offset_minutes = viewer's minutes east of UTC, rounded to a quarter
        hour so that day boundaries fall on bucket boundaries). Each bucket
        carries packet volume, distinct sending nodes, distinct reporting
        gateways and newly discovered nodes.

        Completed days come from the quarter-hour activity buckets, which the
        capture daemon maintains; only the current day (or hour) is aggregated
        live. Nothing is computed or written on this path, so a request never
        exceeds a couple of queries.
        """
        if range_key not in AnalyticsService.TIMELINE_RANGES:
            range_key = "7d"

        # Day boundaries must land on bucket boundaries for the stored buckets
        # to tile a viewer's day exactly; the store floors the offset itself.
        tz_offset_minutes = activity_rollup.snap_offset_minutes(tz_offset_minutes)

        cache_key = (range_key, tz_offset_minutes)
        now_ts = time.time()

        with AnalyticsService._TIMELINE_LOCK:
            cached = AnalyticsService._TIMELINE_CACHE.get(cache_key)
            if cached and (now_ts - cached[0] < AnalyticsService._CACHE_TTL_SEC):
                return cached[1]
            start_refresh = (
                cached is not None
                and cache_key not in AnalyticsService._TIMELINE_REFRESHING
            )
            if start_refresh:
                AnalyticsService._TIMELINE_REFRESHING.add(cache_key)

        if cached is not None:
            if start_refresh:
                app = _current_flask_app()
                try:
                    threading.Thread(
                        target=AnalyticsService._refresh_timeline_cache,
                        args=(range_key, tz_offset_minutes, app),
                        name="malla-timeline-refresh",
                        daemon=True,
                    ).start()
                except Exception:  # noqa: BLE001 - never leave key stuck refreshing
                    with AnalyticsService._TIMELINE_LOCK:
                        AnalyticsService._TIMELINE_REFRESHING.discard(cache_key)
            return cached[1]

        result = AnalyticsService._compute_activity_timeline(
            range_key, tz_offset_minutes
        )
        with AnalyticsService._TIMELINE_LOCK:
            AnalyticsService._TIMELINE_CACHE[cache_key] = (now_ts, result)
        return result

    @staticmethod
    def _refresh_timeline_cache(
        range_key: str, tz_offset_minutes: int, app: Any = None
    ) -> None:
        """Recompute one stale timeline entry off the request path."""
        cache_key = (range_key, tz_offset_minutes)
        ctx = app.app_context() if app is not None else nullcontext()
        try:
            with ctx:
                result = AnalyticsService._compute_activity_timeline(
                    range_key, tz_offset_minutes
                )
            with AnalyticsService._TIMELINE_LOCK:
                AnalyticsService._TIMELINE_CACHE[cache_key] = (time.time(), result)
        except Exception as e:  # noqa: BLE001 - background must never raise
            logger.error("Background timeline refresh failed: %s", e)
        finally:
            with AnalyticsService._TIMELINE_LOCK:
                AnalyticsService._TIMELINE_REFRESHING.discard(cache_key)

    @staticmethod
    def _compute_activity_timeline(
        range_key: str, tz_offset_minutes: int
    ) -> dict[str, Any]:
        if range_key == "24h":
            buckets = AnalyticsService._get_hourly_buckets(tz_offset_minutes)
            granularity = "hour"
        else:
            buckets = AnalyticsService._get_daily_buckets(range_key, tz_offset_minutes)
            granularity = "day"

        return {
            "range": range_key,
            "granularity": granularity,
            "buckets": buckets,
        }

    @staticmethod
    def _get_hourly_buckets(tz_offset_minutes: int) -> list[dict[str, Any]]:
        """Aggregate the trailing 24 local-clock hours (last bucket = this hour so far).

        Completed hours are summed from the quarter-hour buckets the capture
        maintains (four per hour — the same indexed pattern as the daily view);
        only the still-filling current hour is aggregated live from
        ``packet_history``. The output shape is unchanged.
        """
        from ..database.connection import get_db_connection

        offset_sec = tz_offset_minutes * 60
        current_hour_local = (int(time.time() + offset_sec) // 3600) * 3600
        start_local = current_hour_local - 23 * 3600

        conn = get_db_connection()
        try:
            return AnalyticsService._hourly_buckets_in_window(
                conn.cursor(), offset_sec, start_local, current_hour_local
            )
        finally:
            conn.close()

    @staticmethod
    def _hourly_buckets_in_window(
        cursor: sqlite3.Cursor,
        offset_sec: int,
        start_local: int,
        current_hour_local: int,
    ) -> list[dict[str, Any]]:
        """The 24 hourly rows for the local hours starting at *start_local*.

        Hours before *current_hour_local* are completed: they are tiled exactly
        by four quarter buckets each (real UTC offsets are multiples of the 15
        minutes the store keys on), so they are read from the bucket tables.
        The current hour is aggregated live from ``packet_history`` because its
        last quarter is still filling. Every local hour appears exactly once,
        zeros included; keys and values match the historical live-only layout.
        """
        start_utc = start_local - offset_sec
        current_hour_utc = current_hour_local - offset_sec

        buckets: dict[str, dict[str, Any]] = {}
        for i in range(24):
            key = datetime.fromtimestamp(start_local + i * 3600, tz=UTC).strftime(
                "%Y-%m-%d %H:00"
            )
            buckets[key] = {
                "bucket": key,
                "total_packets": 0,
                "active_nodes": 0,
                "gateway_count": 0,
                "new_nodes": 0,
            }

        # Completed hours: quarter buckets, one labelled row per bucket, the
        # same label expression as the live queries (a 15-minute bucket never
        # straddles a local hour when the offset is a multiple of 15 min).
        cursor.execute(
            f"""
                SELECT
                    {dialect.unix_hour_label("bucket + ?")} AS hour_label,
                    SUM(total_packets) AS total_packets
                FROM {activity_rollup.PACKET_TABLE}
                WHERE bucket >= ? AND bucket < ?
                GROUP BY hour_label
            """,
            (offset_sec, start_utc, current_hour_utc),
        )
        sums: dict[str, int] = {}
        for row in cursor.fetchall():
            sums[row["hour_label"]] = int(row["total_packets"] or 0)

        cursor.execute(
            f"""
                SELECT
                    {dialect.unix_hour_label("bucket + ?")} AS hour_label,
                    COUNT(DISTINCT node_id) AS active_nodes
                FROM {activity_rollup.NODE_TABLE}
                WHERE bucket >= ? AND bucket < ?
                GROUP BY hour_label
            """,
            (offset_sec, start_utc, current_hour_utc),
        )
        actors: dict[str, int] = {}
        for row in cursor.fetchall():
            actors[row["hour_label"]] = int(row["active_nodes"] or 0)

        cursor.execute(
            f"""
                SELECT
                    {dialect.unix_hour_label("bucket + ?")} AS hour_label,
                    COUNT(DISTINCT gateway_id) AS gateway_count
                FROM {activity_rollup.GATEWAY_TABLE}
                WHERE bucket >= ? AND bucket < ?
                GROUP BY hour_label
            """,
            (offset_sec, start_utc, current_hour_utc),
        )
        gateways: dict[str, int] = {}
        for row in cursor.fetchall():
            gateways[row["hour_label"]] = int(row["gateway_count"] or 0)

        for key, entry in buckets.items():
            if key in sums:
                entry["total_packets"] = sums[key]
            if key in actors:
                entry["active_nodes"] = actors[key]
            if key in gateways:
                entry["gateway_count"] = gateways[key]

        # Current hour: still filling, so straight from packet_history.
        cursor.execute(
            """
                SELECT
                    """ + dialect.unix_hour_label('timestamp + ?') + """ AS bucket,
                    COUNT(*) AS total_packets,
                    COUNT(DISTINCT from_node_id) AS active_nodes
                FROM packet_history
                WHERE timestamp >= ?
                GROUP BY bucket
            """,
            (offset_sec, current_hour_utc),
        )
        for row in cursor.fetchall():
            entry = buckets.get(row["bucket"])
            if entry:
                entry["total_packets"] = row["total_packets"]
                entry["active_nodes"] = row["active_nodes"]

        cursor.execute(
            """
                SELECT
                    """ + dialect.unix_hour_label('timestamp + ?') + """ AS bucket,
                    COUNT(DISTINCT gateway_id) AS gateway_count
                FROM packet_history
                WHERE gateway_id IS NOT NULL AND timestamp >= ?
                GROUP BY bucket
            """,
            (offset_sec, current_hour_utc),
        )
        for row in cursor.fetchall():
            entry = buckets.get(row["bucket"])
            if entry:
                entry["gateway_count"] = row["gateway_count"]

        # New nodes remain a node_info aggregation (the buckets store activity,
        # not first-seen); unchanged from the live-only implementation.
        cursor.execute(
            """
                SELECT
                    """ + dialect.unix_hour_label('first_seen + ?') + """ AS bucket,
                    COUNT(*) AS new_nodes
                FROM node_info
                WHERE first_seen >= ?
                GROUP BY bucket
            """,
            (offset_sec, start_utc),
        )
        for row in cursor.fetchall():
            entry = buckets.get(row["bucket"])
            if entry:
                entry["new_nodes"] = row["new_nodes"]

        return list(buckets.values())

    @staticmethod
    def _get_daily_buckets(
        range_key: str, tz_offset_minutes: int
    ) -> list[dict[str, Any]]:
        """Per local calendar day for 7d / 30d / all, from the activity buckets.

        Completed days are read from the quarter-hour buckets the capture daemon
        maintains (see :mod:`malla.activity_rollup`), which is what keeps even
        the "all" range to a couple of indexed queries. Only today is aggregated
        live, because its buckets are still filling up.
        """
        from ..database.connection import get_db_connection

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if range_key == "all":
                # From the local day of the first recorded packet.
                cursor.execute("SELECT MIN(timestamp) AS mn FROM packet_history")
                row = cursor.fetchone()
                window = activity_rollup.viewer_window(
                    tz_offset_minutes, since=row["mn"] if row else None
                )
            else:
                window = activity_rollup.viewer_window(
                    tz_offset_minutes, days=7 if range_key == "7d" else 30
                )

            stats = activity_rollup.daily_buckets(conn, window)
            for day, count in activity_rollup.new_nodes_by_day(conn, window).items():
                stats.setdefault(day, {})["new_nodes"] = count

            today_stats = AnalyticsService._compute_daily_span(
                cursor,
                window.offset_sec,
                window.today_local,
                window.today_local + activity_rollup.DAY_SECONDS,
            )
        finally:
            conn.close()

        buckets: list[dict[str, Any]] = []
        for day_epoch in window.day_epochs:
            key = activity_rollup.day_key(day_epoch)
            source = today_stats if day_epoch >= window.today_local else stats
            day_stats = source.get(key, {})
            buckets.append(
                {
                    "bucket": key,
                    "total_packets": day_stats.get("total_packets", 0),
                    "active_nodes": day_stats.get("active_nodes", 0),
                    "gateway_count": day_stats.get("gateway_count", 0),
                    "new_nodes": day_stats.get("new_nodes", 0),
                }
            )
        return buckets

    @staticmethod
    def _compute_daily_span(
        cursor: Any, offset_sec: int, span_start_local: int, span_end_local: int
    ) -> dict[str, dict[str, Any]]:
        """Aggregate packet/node/gateway metrics per local day over one span.

        The packet queries are answered entirely from the (timestamp,
        from_node_id) and (timestamp, gateway_id) covering indexes.
        """
        start_utc = span_start_local - offset_sec
        end_utc = span_end_local - offset_sec

        stats: dict[str, dict[str, Any]] = {}

        def entry(day: str) -> dict[str, Any]:
            return stats.setdefault(day, {})

        cursor.execute(
            f"""
            SELECT
                {dialect.unix_date("timestamp + ?")} AS day,
                COUNT(*) AS total_packets,
                COUNT(DISTINCT from_node_id) AS active_nodes
            FROM packet_history
            WHERE timestamp >= ? AND timestamp < ?
            GROUP BY day
        """,
            (offset_sec, start_utc, end_utc),
        )
        for row in cursor.fetchall():
            entry(row["day"]).update(
                total_packets=row["total_packets"], active_nodes=row["active_nodes"]
            )

        cursor.execute(
            f"""
            SELECT
                {dialect.unix_date("timestamp + ?")} AS day,
                COUNT(DISTINCT gateway_id) AS gateway_count
            FROM packet_history
            WHERE gateway_id IS NOT NULL AND timestamp >= ? AND timestamp < ?
            GROUP BY day
        """,
            (offset_sec, start_utc, end_utc),
        )
        for row in cursor.fetchall():
            entry(row["day"]).update(gateway_count=row["gateway_count"])

        cursor.execute(
            f"""
            SELECT
                {dialect.unix_date("first_seen + ?")} AS day,
                COUNT(*) AS new_nodes
            FROM node_info
            WHERE first_seen >= ? AND first_seen < ?
            GROUP BY day
        """,
            (offset_sec, start_utc, end_utc),
        )
        for row in cursor.fetchall():
            entry(row["day"]).update(new_nodes=row["new_nodes"])

        return stats

    @staticmethod
    def _get_hop_distribution(
        filters: dict, since_timestamp: float
    ) -> list[dict[str, Any]]:
        """Get the real hop-count distribution (hop_start - hop_limit) for the window."""
        from ..database.connection import get_db_connection

        where_conditions: list[str] = [
            "timestamp >= ?",
            # Meshtastic hop fields are 3-bit (0..7); corrupt frames report
            # values like 173, and negative diffs are malformed too.
            "hop_start BETWEEN 0 AND 7",
            "hop_limit BETWEEN 0 AND 7",
            "hop_start >= hop_limit",
        ]
        params: list[Any] = [since_timestamp]

        if filters.get("gateway_id"):
            where_conditions.append("gateway_id = ?")
            params.append(filters["gateway_id"])

        if filters.get("from_node"):
            where_conditions.append("from_node_id = ?")
            params.append(filters["from_node"])

        where_clause = " AND ".join(where_conditions)

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT
                (hop_start - hop_limit) AS hops,
                COUNT(*) AS count
            FROM packet_history {_pinned_index_hint("idx_packet_history_stats")}
            WHERE {where_clause}
            GROUP BY hops
            ORDER BY hops
        """,
            params,
        )
        distribution = [dict(row) for row in cursor.fetchall()]
        conn.close()

        return distribution

    @staticmethod
    def _get_top_active_nodes(
        filters: dict, since_timestamp: float
    ) -> list[dict[str, Any]]:
        """Get top active nodes by packet count."""
        # Get node data sorted by activity
        node_data = NodeRepository.get_nodes(
            limit=20, order_by="packet_count_24h", order_dir="desc"
        )

        # Format for display
        top_nodes = []
        for node in node_data["nodes"]:
            if node.get("packet_count_24h", 0) > 0:
                top_nodes.append(
                    {
                        "node_id": node["node_id"],
                        "display_name": node.get("long_name")
                        or node.get("short_name")
                        or f"!{node['node_id']:08x}",
                        "packet_count": node.get("packet_count_24h", 0),
                        "avg_rssi": node.get("avg_rssi"),
                        "avg_snr": node.get("avg_snr"),
                        "last_seen": node.get("last_packet_time"),
                        "hw_model": node.get("hw_model"),
                    }
                )

        return top_nodes[:10]  # Return top 10

    @staticmethod
    def _get_packet_type_distribution(
        filters: dict, since_timestamp: float
    ) -> list[dict[str, Any]]:
        """Get distribution of packet types using optimized SQL query."""
        from ..database.connection import get_db_connection

        # Build WHERE clause
        where_conditions: list[str] = ["timestamp >= ?", "portnum_name IS NOT NULL"]
        params: list[Any] = [since_timestamp]

        if filters.get("gateway_id"):
            where_conditions.append("gateway_id = ?")
            params.append(filters["gateway_id"])

        if filters.get("from_node"):
            where_conditions.append("from_node_id = ?")
            params.append(filters["from_node"])

        where_clause = " AND ".join(where_conditions)

        conn = get_db_connection()
        cursor = conn.cursor()

        # Get packet type distribution with percentages. Keep the aggregation
        # to one table scan: materialising a second CTE for the total made
        # SQLite re-read the range on this table size.
        cursor.execute(
            f"""
            SELECT
                portnum_name,
                COUNT(*) as count
            FROM packet_history {_pinned_index_hint("idx_packet_history_portnum_time")}
            WHERE {where_clause}
            GROUP BY portnum_name
            ORDER BY count DESC
        """,
            params,
        )

        rows = cursor.fetchall()
        conn.close()

        total = sum(row["count"] for row in rows)
        return [
            {
                "portnum_name": row["portnum_name"],
                "count": row["count"],
                "percentage": round(row["count"] * 100.0 / total, 2) if total else 0,
            }
            for row in rows[:15]
        ]

    @staticmethod
    def _get_gateway_distribution(
        filters: dict, since_timestamp: float
    ) -> list[dict[str, Any]]:
        """Get distribution of packets by gateway using optimized SQL query."""
        from ..database.connection import get_db_connection

        # Build WHERE clause (excluding gateway_id filter since we're analyzing gateways)
        where_conditions: list[str] = ["timestamp >= ?"]
        params: list[Any] = [since_timestamp]

        if filters.get("from_node"):
            where_conditions.append("from_node_id = ?")
            params.append(filters["from_node"])

        where_clause = " AND ".join(where_conditions)

        conn = get_db_connection()
        cursor = conn.cursor()

        # Get gateway distribution with success rates and percentages
        cursor.execute(
            f"""
            WITH gateway_stats AS (
                SELECT
                    COALESCE(gateway_id, 'Unknown') as gateway_id,
                    COUNT(*) as total_packets,
                    SUM(CASE WHEN processed_successfully IS TRUE THEN 1 ELSE 0 END) as successful_packets
                FROM packet_history
                WHERE {where_clause}
                GROUP BY gateway_id
            ),
            total_count AS (
                SELECT SUM(total_packets) as total FROM gateway_stats
            )
            SELECT
                gs.gateway_id,
                gs.total_packets,
                gs.successful_packets,
                ROUND(gs.successful_packets * 100.0 / gs.total_packets, 2) as success_rate,
                ROUND(gs.total_packets * 100.0 / t.total, 2) as percentage_of_total
            FROM gateway_stats gs, total_count t
            ORDER BY gs.total_packets DESC
            LIMIT 20
        """,
            params,
        )

        gateway_stats = [dict(row) for row in cursor.fetchall()]
        conn.close()

        return gateway_stats
