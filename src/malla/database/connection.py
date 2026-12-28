"""Database connection management for Meshtastic Mesh Health Web UI."""

import logging
import os
import sqlite3
import time
from typing import Any

from malla.config import get_config

# Prefer configuration loader over environment variables
from malla.migrations.structural import missing_indexes

logger = logging.getLogger(__name__)

# A larger page cache keeps query latency flat as the database grows into the
# multi-gigabyte range. ``cache_size`` is negative so SQLite interprets it as
# KiB (here 64 MiB) instead of a page count. ``analysis_limit`` bounds ANALYZE /
# ``PRAGMA optimize`` so refreshing planner statistics stays cheap even on a
# huge ``packet_history``.
#
# NOTE: mmap (PRAGMA mmap_size) is deliberately NOT used. With the capture
# daemon writing continuously, memory-mapped readers can observe an incoherent
# view during WAL checkpoints and report "database disk image is malformed",
# so it is left at SQLite's default (off).
_CACHE_SIZE_KIB = 65536  # 64 MiB page cache (negative value => KiB, not pages)
_ANALYSIS_LIMIT = 1000  # cap ANALYZE work per index (see PRAGMA analysis_limit)


def _apply_connection_pragmas(cursor: sqlite3.Cursor) -> None:
    """Apply the shared SQLite tuning pragmas to *cursor*'s connection."""

    # WAL is persistent database state: it is set once at initialization
    # (capture's init_database / the migration runner / the first web boot)
    # and stays set for the life of the database. Re-issuing it on *every*
    # connection forces a read of the WAL-index (shm) while the capture
    # daemon may be mid-checkpoint; under checkpoint pressure that read can
    # observe a transiently inconsistent index and the connection fails with
    # "database disk image is malformed" even though the database is fine
    # (long-lived writer connections never hit this). Asking for the mode
    # when it is already WAL is also pure overhead on the hot path.
    # synchronous=NORMAL is per-connection and cheap; keep it here.

    # Set synchronous to NORMAL for better performance while maintaining safety
    cursor.execute("PRAGMA synchronous=NORMAL")

    # Set busy timeout to handle concurrent access
    cursor.execute("PRAGMA busy_timeout=30000")  # 30 seconds

    # Enable foreign key constraints
    cursor.execute("PRAGMA foreign_keys=ON")

    # Optimize for read performance on a large, long-lived database
    cursor.execute(f"PRAGMA cache_size=-{_CACHE_SIZE_KIB}")  # 64 MiB (negative => KiB)
    cursor.execute("PRAGMA temp_store=MEMORY")

    # Keep any ANALYZE / PRAGMA optimize triggered on this connection bounded.
    cursor.execute(f"PRAGMA analysis_limit={_ANALYSIS_LIMIT}")


def ensure_wal_mode(db_path: str) -> None:
    """Enable WAL mode once, at process startup, on a dedicated connection."""
    from malla.database.backend import using_postgres

    if using_postgres():
        return
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
    finally:
        conn.close()


def _resolve_db_path() -> str:
    """Resolve the SQLite database path for the current context.

    Order: the Flask app being served (request/template contexts must always
    hit the DB that app was configured with, even if another fixture in the
    same process re-pointed the env var), then the env override, then config,
    then the historic default.
    """

    try:
        from flask import current_app, has_app_context

        if has_app_context():
            configured = current_app.config.get("DATABASE_FILE")
            if configured:
                return str(configured)
    except Exception:  # pragma: no cover - Flask not importable is not fatal
        pass

    return (
        os.getenv("MALLA_DATABASE_FILE")
        or get_config().database_file
        or "meshtastic_history.db"
    )


def connect_database(*, timeout: float = 30.0, db_path: str | None = None) -> Any:
    """Open a SQLite or PostgreSQL connection for capture and rollup writers."""
    from malla.database.backend import database_url, using_postgres

    if using_postgres():
        from malla.database.pg import connect_postgres

        conn = connect_postgres(database_url(), timeout=timeout)
        conn.row_factory = sqlite3.Row
        return conn

    conn = sqlite3.connect(db_path or _resolve_db_path(), timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


def get_db_connection() -> Any:
    """
    Get a connection to the SQLite database with proper concurrency configuration.

    Returns:
        sqlite3.Connection: Database connection with row factory set and WAL mode enabled
    """
    from malla.database.backend import database_url, using_postgres

    if using_postgres():
        from malla.database.pg import connect_postgres

        return connect_postgres(database_url())

    db_path = _resolve_db_path()

    # A freshly created connection reads the shared WAL-index (-shm) on its
    # first pragma. Under checkpoint pressure that read can transiently report
    # "database disk image is malformed" even though the database is fine (a
    # fork-inherited stale mapping is the same symptom). The failure surfaces
    # on the very first statements, before any caller state exists, so one
    # fresh retry is always safe: a new connection maps the current -shm.
    last_error: Exception | None = None
    for _attempt in (1, 2):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                db_path, timeout=30.0
            )  # 30 second timeout for busy database
            conn.row_factory = sqlite3.Row  # Enable column access by name

            # Configure SQLite for better concurrency and large-database performance
            _apply_connection_pragmas(conn.cursor())

            return conn
        except sqlite3.DatabaseError as exc:
            last_error = exc
            logger.warning(
                "Connection attempt %d failed on first pragma: %s", _attempt, exc
            )
            if conn is not None:
                conn.close()
        except Exception as e:
            logger.error(f"Failed to connect to database: {e}")
            raise
    raise last_error  # type: ignore[misc]


#: Tables the web UI's read paths hard-depend on. The capture daemon (or
#: ``malla-migrate``) creates everything else; a database from an older
#: release is missing these and every read 500s, so the preflight treats
#: them as required and serves the actionable 503 instead.
REQUIRED_TABLES: tuple[str, ...] = (
    "packet_history",
    "node_info",
    "node_hour_rollup",
    "node_latest_position",
    "node_latest_telemetry",
    "traceroute_endpoint",
    "link_day_rollup",
    "route_day_rollup",
    "activity_node_quarter",
    "activity_packet_quarter",
    "activity_gateway_quarter",
)


def _present_required_tables(cursor: sqlite3.Cursor) -> set[str]:
    from malla.database.dialect import tables_in_sql

    placeholders = ",".join("?" * len(REQUIRED_TABLES))
    cursor.execute(tables_in_sql(placeholders), REQUIRED_TABLES)
    return {row[0] for row in cursor.fetchall()}


def required_tables_missing(db_path: str | None = None) -> list[str] | None:
    """Return the required tables absent from *db_path*.

    Reads the catalog on a throwaway connection (no pragmas, no WAL switch —
    this must stay cheap enough for a request handler). Returns ``None`` when
    the answer cannot be determined (missing file, locked catalog, ...): the
    caller should keep its default handling instead of trusting the check.
    An empty list means the database is initialized.
    """
    from malla.database.backend import using_postgres

    if using_postgres():
        try:
            conn = get_db_connection()
        except Exception:  # noqa: BLE001 - same contract as the SQLite probe
            return None
        try:
            present = _present_required_tables(conn.cursor())
        except Exception:  # noqa: BLE001
            return None
        finally:
            conn.close()
        return [table for table in REQUIRED_TABLES if table not in present]

    path = db_path or _resolve_db_path()
    try:
        conn = sqlite3.connect(path, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        present = _present_required_tables(conn.cursor())
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return [table for table in REQUIRED_TABLES if table not in present]


#: Whether the indexes queries pin with ``INDEXED BY`` exist, with the time
#: it was last checked. The capture daemon's BLOCKING migration builds these
#: over millions of rows — minutes of window during which every pinned query
#: would raise ``no such index``. Callers use the probe to run the same query
#: unpinned instead (correct results, worse plan), or to hide a panel, rather
#: than erroring. TTL'd because the catalog is consulted per request otherwise
#: and the state only flips when the migration finishes.
_PINNED_INDEX_CACHE_TTL_SECONDS = 30.0
_pinned_index_state: dict[str, tuple[float, bool]] = {}


def pinned_index_available(name: str) -> bool:
    """Whether index *name* exists, cached briefly.

    Unknown results (missing file, locked catalog) count as unavailable: the
    fallback query path is always safe, the pinned one is not.
    """
    now = time.time()
    cached = _pinned_index_state.get(name)
    if cached and now - cached[0] < _PINNED_INDEX_CACHE_TTL_SECONDS:
        return cached[1]
    from malla.database.backend import using_postgres

    if using_postgres():
        try:
            conn = get_db_connection()
            try:
                from malla.database.dialect import index_exists_sql

                row = conn.execute(index_exists_sql(), (name,)).fetchone()
            finally:
                conn.close()
            available = row is not None
        except Exception:  # noqa: BLE001
            available = False
        _pinned_index_state[name] = (now, available)
        return available
    try:
        conn = sqlite3.connect(_resolve_db_path(), timeout=5.0)
        try:
            from malla.database.dialect import index_exists_sql

            row = conn.execute(index_exists_sql(), (name,)).fetchone()
        finally:
            conn.close()
        available = row is not None
    except sqlite3.Error:
        available = False
    _pinned_index_state[name] = (now, available)
    return available


def reset_pinned_index_cache() -> None:
    """Drop the availability cache (tests, and callers that just built an index)."""
    _pinned_index_state.clear()


def init_database() -> None:
    """Verify the database is reachable and already migrated.

    Schema creation and migrations belong to ``malla-capture`` (or the
    ``malla-migrate`` CLI). The web never runs them, so the daemon can never be
    blocked by a web process building an index; its only write is the DERIVED
    planner-stats bootstrap (``malla_meta`` / ``sqlite_stat1``) described in
    ``malla.database.statistics``. An uninitialized database is reported
    clearly here instead of failing one request at a time.
    """
    from malla.database.backend import backend_name, database_url, using_postgres

    if using_postgres():
        logger.info("Initializing database connection to PostgreSQL")
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            present = _present_required_tables(cursor)
            from malla.database.dialect import table_count_sql

            cursor.execute(table_count_sql())
            table_count = cursor.fetchone()[0]
            conn.close()
            logger.info(
                "Database connection successful - backend=%s tables=%s url_set=%s",
                backend_name(),
                table_count,
                bool(database_url()),
            )
            missing = [table for table in REQUIRED_TABLES if table not in present]
            if missing:
                logger.error(
                    "Database is not initialized (missing %s). Start malla-capture once "
                    "to create the PostgreSQL schema; requests will fail until then.",
                    ", ".join(missing),
                )
        except Exception as e:
            logger.error(f"Database initialization failed: {e}")
        return

    db_path = _resolve_db_path()

    logger.info(f"Initializing database connection to: {db_path}")

    try:
        # WAL is persistent database state; set it once here rather than on
        # every request connection (see _apply_connection_pragmas).
        ensure_wal_mode(db_path)

        # Test the connection
        conn = get_db_connection()

        # Test a simple query to verify the database is accessible
        cursor = conn.cursor()
        present = _present_required_tables(cursor)
        missing_idx = missing_indexes(conn)
        from malla.database.dialect import table_count_sql

        cursor.execute(table_count_sql())
        table_count = cursor.fetchone()[0]

        # Check and log the journal mode
        cursor.execute("PRAGMA journal_mode")
        journal_mode = cursor.fetchone()[0]

        conn.close()

        logger.info(
            f"Database connection successful - found {table_count} tables, journal_mode: {journal_mode}"
        )

        missing = [table for table in REQUIRED_TABLES if table not in present]
        if missing:
            logger.error(
                "Database is not initialized (missing %s). Start malla-capture once "
                "(or run 'malla-migrate') to create and migrate the schema; requests "
                "will fail until then.",
                ", ".join(missing),
            )
        elif missing_idx:
            logger.error(
                "Database is missing %s index(es) (%s). Start malla-capture once (or "
                "run 'malla-migrate') to finish the migrations; some queries use "
                "INDEXED BY and will fail until then.",
                len(missing_idx),
                ", ".join(missing_idx[:3]),
            )

    except Exception as e:
        # Don't raise the exception - let the app start anyway
        logger.error(f"Database initialization failed: {e}")


def check_database_tables() -> dict[str, Any]:
    """
    Check the health of database tables.

    Returns:
        Dictionary with table health information
    """
    tables_status = {}
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Get all tables
        from malla.database.dialect import list_tables_sql

        cursor.execute(list_tables_sql())
        all_tables = [row[0] for row in cursor.fetchall()]

        # Check each expected table
        expected_tables = [
            "packet_history",
            "node_info",
            "traceroute_table",
            "node_receptions",
        ]

        for table in expected_tables:
            if table in all_tables:
                cursor.execute(f"SELECT COUNT(*) FROM {table}")
                count = cursor.fetchone()[0]
                tables_status[table] = {"exists": True, "count": count}
            else:
                tables_status[table] = {"exists": False, "count": 0}

        conn.close()
    except Exception as e:
        logger.error(f"Error checking database tables: {e}")
        tables_status["error"] = str(e)

    return tables_status
