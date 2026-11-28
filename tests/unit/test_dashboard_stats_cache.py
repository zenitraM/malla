"""Tests for the dashboard statistics TTL cache.

DashboardRepository.get_stats runs an all-time COUNT(*) plus 24h aggregates over
packet_history on the most-visited page ("/") and /api/stats. A short TTL cache
keeps repeated views O(1); these tests pin that behaviour.
"""

import malla.database.repositories as repositories
from malla.database.repositories import DashboardRepository


def test_get_stats_cached_within_ttl(temp_database, monkeypatch):
    """A second call within the TTL reuses the cache and skips the DB."""

    monkeypatch.setenv("MALLA_DATABASE_FILE", temp_database)
    repositories._dashboard_stats_cache.clear()

    calls = {"n": 0}
    real_get_conn = repositories.get_db_connection

    def counting_get_conn():
        calls["n"] += 1
        return real_get_conn()

    monkeypatch.setattr(repositories, "get_db_connection", counting_get_conn)

    first = DashboardRepository.get_stats()
    second = DashboardRepository.get_stats()

    assert first == second
    assert "total_packets" in first
    # Only the first call touches the database; the second is served from cache.
    assert calls["n"] == 1


def test_get_stats_recomputes_after_ttl_expiry(temp_database, monkeypatch):
    """Once the cache entry ages past the TTL the stats are recomputed."""

    monkeypatch.setenv("MALLA_DATABASE_FILE", temp_database)
    repositories._dashboard_stats_cache.clear()

    calls = {"n": 0}
    real_get_conn = repositories.get_db_connection

    def counting_get_conn():
        calls["n"] += 1
        return real_get_conn()

    monkeypatch.setattr(repositories, "get_db_connection", counting_get_conn)

    DashboardRepository.get_stats()
    assert calls["n"] == 1

    # Age the cached entry beyond the TTL by rewriting its timestamp.
    cache_key = (None, True)
    cached_at, cached_stats = repositories._dashboard_stats_cache[cache_key]
    repositories._dashboard_stats_cache[cache_key] = (
        cached_at - repositories.DASHBOARD_STATS_CACHE_TTL_SECONDS - 1,
        cached_stats,
    )

    DashboardRepository.get_stats()
    assert calls["n"] == 2


def test_get_stats_cache_keyed_by_gateway(temp_database, monkeypatch):
    """Different gateway filters are cached independently."""

    monkeypatch.setenv("MALLA_DATABASE_FILE", temp_database)
    repositories._dashboard_stats_cache.clear()

    DashboardRepository.get_stats()
    DashboardRepository.get_stats(gateway_id="!deadbeef")

    assert (None, True) in repositories._dashboard_stats_cache
    assert ("!deadbeef", True) in repositories._dashboard_stats_cache


def test_get_stats_skips_packet_types_when_not_requested(temp_database, monkeypatch):
    """The v1 summary only needs KPI scalars, so its stats call skips the 24h
    portnum GROUP BY and caches under its own key."""
    monkeypatch.setenv("MALLA_DATABASE_FILE", temp_database)
    repositories._dashboard_stats_cache.clear()

    slim = DashboardRepository.get_stats(include_packet_types=False)
    full = DashboardRepository.get_stats(include_packet_types=True)

    assert slim["packet_types"] == []
    assert (None, False) in repositories._dashboard_stats_cache
    assert (None, True) in repositories._dashboard_stats_cache
    # The two shapes are cached independently, not overwritten by each other.
    assert isinstance(full["packet_types"], list)
