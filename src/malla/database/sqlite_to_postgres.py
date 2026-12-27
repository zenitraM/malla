"""Copy a Malla SQLite database into PostgreSQL/TimescaleDB.

The destination schema is created by :func:`bootstrap_postgres`. Rows keep
their original packet ids so rollup ``last_packet_id`` values stay valid.
``packet_history.observed_at`` is written from the unix ``timestamp`` during
COPY, because Timescale routes the row before BEFORE INSERT triggers run.

Stop capture and the web UI before running this against a live SQLite file.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

DEFAULT_BATCH = 2000

# Copy order: parents first. Rollups reference packet ids, not FKs, but
# keeping history last-but-one makes a failed run easier to resume after
# --replace.
TABLES: tuple[str, ...] = (
    "node_info",
    "malla_meta",
    "activity_packet_quarter",
    "activity_node_quarter",
    "activity_gateway_quarter",
    "_rollup_cursor",
    "node_hour_rollup",
    "node_latest_position",
    "node_latest_telemetry",
    "traceroute_endpoint",
    "link_day_rollup",
    "route_day_rollup",
    "packet_history",
    "packet_reception",
    "telemetry_reading",
    "position_fix",
    "traceroute_hop",
    "map_report",
)

HYPERTABLE_TABLES = frozenset(
    {
        "packet_history",
        "packet_reception",
        "telemetry_reading",
        "position_fix",
        "traceroute_hop",
        "map_report",
    }
)

BOOL_COLUMNS: dict[str, frozenset[str]] = {
    "packet_history": frozenset(
        {"processed_successfully", "via_mqtt", "want_ack", "pki_encrypted"}
    ),
    "node_info": frozenset({"is_licensed"}),
    "map_report": frozenset({"has_default_channel", "has_opted_report_location"}),
}

BLOB_COLUMNS: dict[str, frozenset[str]] = {
    "packet_history": frozenset({"raw_payload", "raw_service_envelope"}),
}

INT_COLUMNS: dict[str, frozenset[str]] = {
    "packet_history": frozenset(
        {
            "id",
            "from_node_id",
            "to_node_id",
            "portnum",
            "mesh_packet_id",
            "rssi",
            "hop_limit",
            "hop_start",
            "payload_length",
            "priority",
            "delayed",
            "channel_index",
            "rx_time",
            "next_hop",
            "relay_node",
            "tx_after",
        }
    ),
    "node_info": frozenset({"node_id"}),
    "activity_packet_quarter": frozenset({"bucket", "total_packets"}),
    "activity_node_quarter": frozenset({"bucket", "node_id"}),
    "activity_gateway_quarter": frozenset({"bucket"}),
    "_rollup_cursor": frozenset({"last_packet_id"}),
    "node_hour_rollup": frozenset(
        {"hour_epoch", "node_id", "packet_count", "direct_snr_count"}
    ),
    "node_latest_position": frozenset(
        {"node_id", "packet_id", "altitude", "precision_bits", "sats_in_view"}
    ),
    "node_latest_telemetry": frozenset({"node_id", "packet_id"}),
    "traceroute_endpoint": frozenset({"node_id"}),
    "link_day_rollup": frozenset(
        {"node_a", "node_b", "packet_count", "snr_count", "last_packet_id"}
    ),
    "route_day_rollup": frozenset(
        {"end_a", "end_b", "path_count", "hop_count_sum", "last_packet_id"}
    ),
}

FLOAT_COLUMNS: dict[str, frozenset[str]] = {
    "packet_history": frozenset({"timestamp", "snr"}),
    "node_info": frozenset({"first_seen", "last_updated"}),
    "malla_meta": frozenset({"updated_at"}),
    "_rollup_cursor": frozenset({"updated_at"}),
    "node_hour_rollup": frozenset({"direct_snr_sum", "last_seen"}),
    "node_latest_position": frozenset({"last_seen", "latitude", "longitude"}),
    "node_latest_telemetry": frozenset(
        {"last_seen", "battery_level", "voltage", "channel_utilization", "air_util_tx"}
    ),
    "traceroute_endpoint": frozenset({"first_seen", "last_seen"}),
    "link_day_rollup": frozenset(
        {"snr_sum", "snr_min", "snr_max", "last_seen"}
    ),
    "route_day_rollup": frozenset({"snr_avg_sum", "last_seen"}),
    "packet_reception": frozenset({"timestamp", "snr"}),
    "telemetry_reading": frozenset({"timestamp", "value"}),
    "position_fix": frozenset({"timestamp", "latitude", "longitude"}),
    "traceroute_hop": frozenset({"timestamp", "snr"}),
    "map_report": frozenset({"timestamp", "latitude", "longitude"}),
}

_HASHED_IDS: set[str] = set()

# Written from unix timestamp during COPY; never copied from SQLite.
SKIP_DEST_COLUMNS = frozenset({"observed_at"})


@dataclass
class TablePlan:
    name: str
    source_rows: int
    columns: list[str]
    missing_on_source: bool = False


@dataclass
class MigrationReport:
    tables: list[TablePlan] = field(default_factory=list)
    copied: dict[str, int] = field(default_factory=dict)
    dest_counts: dict[str, int] = field(default_factory=dict)
    elapsed_s: float = 0.0


def sqlite_uri(path: str) -> str:
    """Read-only URI that works with Windows drive letters."""
    return Path(path).resolve().as_uri() + "?mode=ro"


def open_sqlite_readonly(path: str) -> sqlite3.Connection:
    if not Path(path).is_file():
        raise FileNotFoundError(f"SQLite database not found: {path}")
    conn = sqlite3.connect(sqlite_uri(path), uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _sqlite_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IS NOT NULL"
    )
    return {str(row[0]) for row in rows}


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")]


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"", "0", "false", "f", "no"}:
            return False
        if lowered in {"1", "true", "t", "yes"}:
            return True
    return bool(value)


def _as_bytes(value: Any) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return bytes(value)


def _as_int(value: Any, *, column: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return None
        try:
            return int(text, 10)
        except ValueError:
            # SQLite accepts text in INTEGER columns. Keep grouping stable by
            # hashing non-numeric ids such as fixture mesh_packet_id values.
            digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
            hashed = int.from_bytes(digest, "big") & 0x7FFFFFFFFFFFFFFF
            key = f"{column}:{text}"
            if key not in _HASHED_IDS:
                _HASHED_IDS.add(key)
                logger.warning(
                    "hashed non-numeric %s value %r to %s", column, text, hashed
                )
            return hashed
    return int(value)


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        return float(value)
    return float(value)


def convert_value(table: str, column: str, value: Any) -> Any:
    """Map a SQLite cell onto the PostgreSQL column type."""
    if column in BOOL_COLUMNS.get(table, ()):
        return _as_bool(value)
    if column in BLOB_COLUMNS.get(table, ()):
        return _as_bytes(value)
    if column in INT_COLUMNS.get(table, ()):
        return _as_int(value, column=column)
    if column in FLOAT_COLUMNS.get(table, ()):
        return _as_float(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    return value


def convert_row(
    table: str, columns: list[str], row: sqlite3.Row | tuple[Any, ...]
) -> tuple[Any, ...]:
    values = []
    for i, column in enumerate(columns):
        raw = row[column] if isinstance(row, sqlite3.Row) else row[i]
        values.append(convert_value(table, column, raw))
    return tuple(values)


def plan_tables(sqlite_conn: sqlite3.Connection) -> list[TablePlan]:
    present = _sqlite_tables(sqlite_conn)
    plans: list[TablePlan] = []
    for table in TABLES:
        if table not in present:
            plans.append(TablePlan(table, 0, [], missing_on_source=True))
            continue
        columns = [
            column
            for column in _sqlite_columns(sqlite_conn, table)
            if column not in SKIP_DEST_COLUMNS
        ]
        count = int(sqlite_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        plans.append(TablePlan(table, count, columns))
    return plans


def _pg_columns(pg: Any, table: str) -> list[str]:
    rows = pg.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = ?
        ORDER BY ordinal_position
        """,
        (table,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _intersect_columns(source: list[str], dest: list[str]) -> list[str]:
    dest_set = set(dest) - SKIP_DEST_COLUMNS
    return [column for column in source if column in dest_set]


def _dest_count(pg: Any, table: str) -> int:
    row = pg.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0]) if row else 0


def _truncate_dest(pg: Any) -> None:
    # packet_history first so a hypertable truncate does not trip over
    # leftover rollup packet ids; CASCADE covers Timescale chunks.
    names = ", ".join(TABLES)
    pg.execute(f"TRUNCATE {names} RESTART IDENTITY CASCADE")
    pg.commit()


def _copy_batch(pg: Any, table: str, columns: list[str], rows: Iterable[tuple[Any, ...]]) -> int:
    copied = 0
    col_sql = ", ".join(columns)
    with pg.raw.cursor() as cursor:
        with cursor.copy(f"COPY {table} ({col_sql}) FROM STDIN") as copy:
            for row in rows:
                copy.write_row(row)
                copied += 1
    return copied


def _copy_table(
    sqlite_conn: sqlite3.Connection,
    pg: Any,
    plan: TablePlan,
    dest_columns: list[str],
    *,
    batch_size: int,
) -> int:
    columns = _intersect_columns(plan.columns, dest_columns)
    if not columns:
        return 0
    select_sql = f"SELECT {', '.join(columns)} FROM {plan.name}"
    cursor = sqlite_conn.execute(select_sql)
    copied = 0
    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            break
        converted = [convert_row(plan.name, columns, row) for row in batch]
        copy_columns = columns
        if plan.name in HYPERTABLE_TABLES:
            # Timescale routes on observed_at before triggers run, so COPY
            # must carry the partition key instead of relying on the trigger.
            ts_index = columns.index("timestamp")
            converted = [
                row + (datetime.fromtimestamp(float(row[ts_index]), tz=UTC),)
                for row in converted
            ]
            copy_columns = [*columns, "observed_at"]
        copied += _copy_batch(pg, plan.name, copy_columns, converted)
        pg.commit()
        logger.info("%s: copied %s / %s", plan.name, copied, plan.source_rows)
    return copied


def _reset_packet_identity(pg: Any) -> None:
    row = pg.execute("SELECT MAX(id) FROM packet_history").fetchone()
    max_id = row[0] if row else None
    if max_id is None:
        pg.execute(
            "SELECT setval(pg_get_serial_sequence('packet_history', 'id'), 1, false)"
        )
    else:
        pg.execute(
            "SELECT setval(pg_get_serial_sequence('packet_history', 'id'), ?, true)",
            (int(max_id),),
        )
    pg.commit()


def migrate_sqlite_to_postgres(
    sqlite_path: str,
    postgres_url: str,
    *,
    replace: bool = False,
    dry_run: bool = False,
    batch_size: int = DEFAULT_BATCH,
) -> MigrationReport:
    """Copy *sqlite_path* into *postgres_url*. Returns a row-count report."""
    from .pg import connect_postgres
    from .pg_schema import bootstrap_postgres

    started = time.monotonic()
    sqlite_conn = open_sqlite_readonly(sqlite_path)
    try:
        plans = plan_tables(sqlite_conn)
        report = MigrationReport(tables=plans)
        if dry_run:
            report.elapsed_s = time.monotonic() - started
            return report

        bootstrap_postgres(postgres_url)
        pg = connect_postgres(postgres_url)
        try:
            existing = _dest_count(pg, "packet_history")
            if existing and not replace:
                raise RuntimeError(
                    f"destination packet_history already has {existing} rows; "
                    "pass --replace to truncate Malla tables first"
                )
            if replace:
                logger.info("Truncating destination Malla tables")
                _truncate_dest(pg)

            for plan in plans:
                if plan.missing_on_source:
                    logger.info("%s: absent in SQLite, left empty", plan.name)
                    continue
                dest_columns = _pg_columns(pg, plan.name)
                copied = _copy_table(
                    sqlite_conn,
                    pg,
                    plan,
                    dest_columns,
                    batch_size=batch_size,
                )
                report.copied[plan.name] = copied
                dest_n = _dest_count(pg, plan.name)
                report.dest_counts[plan.name] = dest_n
                if dest_n != plan.source_rows:
                    raise RuntimeError(
                        f"{plan.name}: SQLite has {plan.source_rows} rows, "
                        f"PostgreSQL has {dest_n} after copy"
                    )

            _reset_packet_identity(pg)
            pg.execute("ANALYZE")
            pg.commit()
        finally:
            pg.close()
        report.elapsed_s = time.monotonic() - started
        return report
    finally:
        sqlite_conn.close()


def _print_plan(plans: list[TablePlan]) -> None:
    for plan in plans:
        if plan.missing_on_source:
            print(f"{plan.name}: absent in SQLite")
        else:
            print(f"{plan.name}: {plan.source_rows} rows, {len(plan.columns)} columns")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="malla-migrate-to-postgres",
        description=(
            "Copy a Malla SQLite database into PostgreSQL/TimescaleDB. "
            "Stop capture and web first."
        ),
    )
    parser.add_argument(
        "--sqlite",
        required=True,
        help="path to the source SQLite file",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="destination PostgreSQL URL (default: MALLA_DATABASE_URL)",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="truncate destination Malla tables before copying",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="inspect the SQLite file and print row counts, copy nothing",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH,
        help=f"rows per COPY batch (default {DEFAULT_BATCH})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    url = (args.url or "").strip()
    if not url and not args.dry_run:
        from .backend import database_url

        url = database_url()
    if not args.dry_run and not url:
        print("destination URL missing: pass --url or set MALLA_DATABASE_URL", file=sys.stderr)
        return 2
    try:
        report = migrate_sqlite_to_postgres(
            args.sqlite,
            url,
            replace=args.replace,
            dry_run=args.dry_run,
            batch_size=max(1, args.batch_size),
        )
    except Exception as exc:  # noqa: BLE001 - CLI surfaces the failure
        print(f"error: {exc}", file=sys.stderr)
        return 1

    _print_plan(report.tables)
    if args.dry_run:
        print("dry run: nothing copied")
        return 0
    total = sum(report.copied.values())
    print(f"copied {total} rows in {report.elapsed_s:.2f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
