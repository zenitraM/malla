"""SQL dialect helpers so one query text can target SQLite or PostgreSQL.

Call sites keep a single statement. SQLite gets the historic wording;
PostgreSQL gets native SQL. Placeholders stay ``?`` / ``:name`` in the
query text — the PostgreSQL driver rewrites only those markers.
"""

from __future__ import annotations

from .backend import using_postgres


def _pg_utc(expr: str) -> str:
    """Unix epoch as a UTC timestamp without time zone.

    ``to_timestamp`` yields timestamptz; ``to_char`` would otherwise format in
    the session TimeZone and drift away from SQLite's UTC unixepoch helpers.
    """
    return f"(to_timestamp({expr}) AT TIME ZONE 'UTC')"


def unix_datetime(expr: str) -> str:
    """Format a unix-epoch expression as ``YYYY-MM-DD HH:MM:SS``."""
    if using_postgres():
        return f"to_char({_pg_utc(expr)}, 'YYYY-MM-DD HH24:MI:SS')"
    return f"datetime({expr}, 'unixepoch')"


def unix_hour(expr: str) -> str:
    """Hour of day ``00``-``23`` from a unix-epoch expression."""
    if using_postgres():
        return f"to_char({_pg_utc(expr)}, 'HH24')"
    return f"strftime('%H', {expr}, 'unixepoch')"


def unix_hour_label(expr: str) -> str:
    """``YYYY-MM-DD HH:00`` label from a unix-epoch expression."""
    if using_postgres():
        return f"to_char({_pg_utc(expr)}, 'YYYY-MM-DD HH24:00')"
    return f"strftime('%Y-%m-%d %H:00', {expr}, 'unixepoch')"


def unix_now() -> str:
    """Current unix epoch seconds."""
    if using_postgres():
        return "EXTRACT(EPOCH FROM NOW())"
    return "strftime('%s', 'now')"


def unix_date(expr: str) -> str:
    """UTC calendar date ``YYYY-MM-DD`` from a unix-epoch expression."""
    if using_postgres():
        return f"to_char({_pg_utc(expr)}, 'YYYY-MM-DD')"
    return f"date({expr}, 'unixepoch')"


def concat(*exprs: str) -> str:
    """Concatenate SQL expressions as text.

    SQLite ``||`` accepts mixed types. PostgreSQL requires text operands.
    """
    if using_postgres():
        return "(" + " || ".join(f"CAST({expr} AS TEXT)" for expr in exprs) + ")"
    return "(" + " || ".join(exprs) + ")"


def as_bigint(expr: str) -> str:
    """Widen a VALUES/CTE column so integer comparisons stay typed."""
    if using_postgres():
        return f"CAST({expr} AS BIGINT)"
    return f"CAST({expr} AS INTEGER)"


def trunc_int(expr: str) -> str:
    """Truncate a numeric expression toward zero as an integer.

    SQLite ``CAST(x AS INTEGER)`` truncates. PostgreSQL ``CAST`` rounds, which
    would shift hour/day buckets and histogram bins.
    """
    if using_postgres():
        return f"TRUNC(({expr}))::integer"
    return f"CAST({expr} AS INTEGER)"


def packet_history_seq_sql() -> str:
    """High-water packet id: SQLite AUTOINCREMENT sequence, else ``MAX(id)``."""
    if using_postgres():
        return "SELECT COALESCE(MAX(id), 0) FROM packet_history"
    return "SELECT seq FROM sqlite_sequence WHERE name = 'packet_history'"


def node_hex(expr: str) -> str:
    """Meshtastic ``!aabbccdd`` form of a node id expression."""
    if using_postgres():
        return f"('!' || lpad(to_hex(({expr})::bigint), 8, '0'))"
    return f"printf('!%08x', {expr})"


def insert_ignore_into() -> str:
    """``INSERT OR IGNORE INTO`` on SQLite, ``INSERT INTO`` on PostgreSQL."""
    if using_postgres():
        return "INSERT INTO"
    return "INSERT OR IGNORE INTO"


def on_conflict_do_nothing() -> str:
    """Suffix that makes a PostgreSQL insert ignore unique conflicts."""
    if using_postgres():
        return " ON CONFLICT DO NOTHING"
    return ""


def indexed_by(name: str, *, available: bool) -> str:
    """``INDEXED BY`` pin. PostgreSQL has no equivalent, so the pin is omitted."""
    if using_postgres() or not available:
        return ""
    return f"INDEXED BY {name}"


def greatest(left: str, right: str) -> str:
    """Scalar maximum of two expressions.

    SQLite spells this ``MAX(a, b)``. PostgreSQL ``MAX`` is aggregate-only;
    the scalar form is ``GREATEST``.
    """
    if using_postgres():
        return f"GREATEST({left}, {right})"
    return f"MAX({left}, {right})"


def least(left: str, right: str) -> str:
    """Scalar minimum of two expressions.

    SQLite spells this ``MIN(a, b)``. PostgreSQL ``MIN`` is aggregate-only;
    the scalar form is ``LEAST``.
    """
    if using_postgres():
        return f"LEAST({left}, {right})"
    return f"MIN({left}, {right})"


def suffix2(expr: str) -> str:
    """Last two characters of *expr* (SQLite ``substr(x, -2)``)."""
    if using_postgres():
        return f"right({expr}, 2)"
    return f"substr({expr}, -2)"


def tables_in_sql(placeholders: str) -> str:
    """Catalog query returning table names matching an IN-list of placeholders."""
    if using_postgres():
        return (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name IN ("
            f"{placeholders})"
        )
    return (
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        f"AND name IN ({placeholders})"
    )


def table_count_sql() -> str:
    if using_postgres():
        return (
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    return "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"


def list_tables_sql() -> str:
    if using_postgres():
        return (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    return "SELECT name FROM sqlite_master WHERE type='table'"


def table_exists_sql() -> str:
    """``SELECT`` that returns a row when the bound table name exists."""
    if using_postgres():
        return (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = ?"
        )
    return "SELECT name FROM sqlite_master WHERE type='table' AND name=?"


def index_exists_sql() -> str:
    if using_postgres():
        return "SELECT 1 FROM pg_indexes WHERE schemaname = 'public' AND indexname = ?"
    return "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?"


def list_indexes_sql() -> str:
    if using_postgres():
        return "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
    return "SELECT name FROM sqlite_master WHERE type = 'index' AND name IS NOT NULL"


def list_table_names_sql() -> str:
    if using_postgres():
        return (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    return "SELECT name FROM sqlite_master WHERE type = 'table' AND name IS NOT NULL"
