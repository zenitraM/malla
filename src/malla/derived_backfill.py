"""CLI: fill optional derived tables from packet_history.

packet_history is the durable queue. Run this after a SQLite-to-Postgres
migration, or whenever a derived flag is turned on against existing history.
"""

from __future__ import annotations

import argparse
import logging
import sys

from malla.config import get_config
from malla.database.connection import connect_database
from malla.derived_store import (
    any_table_enabled,
    backfill_lag,
    backfill_until_caught_up,
    background_enabled,
)
from malla.logging_setup import configure_logging

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="malla-backfill-derived",
        description=(
            "Decode packet_history into the enabled derived tables. "
            "Safe to re-run: inserts are idempotent."
        ),
    )
    parser.add_argument(
        "--batch",
        type=int,
        default=None,
        help="packet_history rows decoded per chunk (default: derived_backfill_batch)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="process a single chunk and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    args = build_parser().parse_args(argv)
    if not any_table_enabled():
        logger.error("No derived tables are enabled; nothing to backfill")
        return 2
    if not background_enabled():
        logger.error(
            "derived_decode_mode is %r; set background or both to backfill",
            get_config().derived_decode_mode,
        )
        return 2

    conn = connect_database(timeout=60.0)
    try:
        lag_before = backfill_lag(conn)
        if args.once:
            from malla.derived_store import backfill_chunk

            advanced = backfill_chunk(conn, limit=args.batch)
        else:
            advanced = backfill_until_caught_up(conn, limit=args.batch)
        lag_after = backfill_lag(conn)
    finally:
        conn.close()

    print(f"advanced {advanced} packet_history ids; lag {lag_before} -> {lag_after}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
