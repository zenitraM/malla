"""Stale-while-revalidate behaviour of the dashboard analytics caches.

The dashboard polls /api/v1/stats/summary every 30s while the aggregations
take several seconds on a large packet_history. An expired entry is served
immediately and recomputed by a daemon thread, so the poll never blocks for
the full scan; the cold path (no cache at all) still computes synchronously.
"""

import threading
import time

from malla.services.analytics_service import AnalyticsService


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _clear_caches():
    AnalyticsService._CACHE.clear()
    AnalyticsService._CACHE_REFRESHING.clear()
    AnalyticsService._TIMELINE_CACHE.clear()
    AnalyticsService._TIMELINE_REFRESHING.clear()


def test_stale_analytics_is_served_while_a_refresh_runs(monkeypatch):
    _clear_caches()
    payload = {"fresh": True}
    computed = threading.Event()

    def _compute(gateway_id, from_node, hop_count, now_ts):
        computed.set()
        return payload

    monkeypatch.setattr(
        AnalyticsService, "_compute_analytics_data", staticmethod(_compute)
    )
    key = (None, None, None)
    AnalyticsService._CACHE[key] = (
        time.time() - AnalyticsService._CACHE_TTL_SEC - 1,
        {"old": True},
    )

    assert AnalyticsService.get_analytics_data() == {"old": True}
    assert computed.wait(3.0)
    assert _wait_for(lambda: AnalyticsService._CACHE[key][1] == payload)
    # The refreshed payload is then served from cache.
    assert AnalyticsService.get_analytics_data() == payload


def test_cold_analytics_computes_synchronously(monkeypatch):
    _clear_caches()

    def _compute(gateway_id, from_node, hop_count, now_ts):
        return {"fresh": True}

    monkeypatch.setattr(
        AnalyticsService, "_compute_analytics_data", staticmethod(_compute)
    )

    assert AnalyticsService.get_analytics_data() == {"fresh": True}
    assert (None, None, None) in AnalyticsService._CACHE


def test_stale_timeline_is_served_while_a_refresh_runs(monkeypatch):
    _clear_caches()
    payload = {"range": "7d", "granularity": "day", "buckets": ["new"]}
    computed = threading.Event()

    def _compute(range_key, tz_offset_minutes):
        computed.set()
        return payload

    monkeypatch.setattr(
        AnalyticsService, "_compute_activity_timeline", staticmethod(_compute)
    )
    key = ("7d", 0)
    AnalyticsService._TIMELINE_CACHE[key] = (
        time.time() - AnalyticsService._CACHE_TTL_SEC - 1,
        {"range": "7d", "granularity": "day", "buckets": ["old"]},
    )

    assert AnalyticsService.get_activity_timeline("7d", 0)["buckets"] == ["old"]
    assert computed.wait(3.0)
    assert _wait_for(lambda: AnalyticsService._TIMELINE_CACHE[key][1] == payload)
    assert AnalyticsService.get_activity_timeline("7d", 0)["buckets"] == ["new"]


def test_stale_refresh_propagates_flask_app_context(monkeypatch):
    """Background SWR threads must enter the active Flask app context so
    ``_resolve_db_path`` reads ``current_app.config['DATABASE_FILE']``."""
    from flask import Flask, current_app, has_app_context

    _clear_caches()
    seen_db: list[str | None] = []
    done = threading.Event()

    def _compute(gateway_id, from_node, hop_count, now_ts):
        seen_db.append(
            current_app.config.get("DATABASE_FILE") if has_app_context() else None
        )
        done.set()
        return {"fresh": True}

    monkeypatch.setattr(
        AnalyticsService, "_compute_analytics_data", staticmethod(_compute)
    )
    key = (None, None, None)
    AnalyticsService._CACHE[key] = (
        time.time() - AnalyticsService._CACHE_TTL_SEC - 1,
        {"old": True},
    )

    app = Flask(__name__)
    app.config["DATABASE_FILE"] = "/tmp/swr-context-test.db"
    with app.app_context():
        assert AnalyticsService.get_analytics_data() == {"old": True}

    assert done.wait(3.0)
    assert seen_db == ["/tmp/swr-context-test.db"]
