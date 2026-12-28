"""Quarter-hour activity buckets, shifted to any viewer timezone at query time.

The dashboard timeline needs per-local-day packet volume, distinct senders and
distinct gateways. Aggregating that from ``packet_history`` per request costs
seconds on a multi-gigabyte database, and the previous approach (a
``activity_daily_rollup`` table keyed by the *viewer's* UTC offset) forced the web
UI to write, needed a per-request time budget and still only served the offsets
somebody had already requested.

Storing 15-minute UTC buckets instead makes the shift a query-time operation:
every real-world UTC offset is a multiple of 15 minutes, so day boundaries always
land on a bucket boundary and summing whole buckets is *exact* (hourly buckets are
not — at +05:30 half of the boundary hour belongs to the other day).

Measured on a 9.55 M packet / 7.4 GiB database: building seven days of buckets
takes ~8 s and the per-offset query ~0.2 s, against ~5 s for the live
aggregation. ``active_nodes``/``gateway_count`` cannot be derived from counts
alone (a set cannot be re-cut), which is why the node/gateway buckets store
identities rather than totals.

The capture daemon refreshes the store; the web UI only reads it.

Buckets key off the stored ``timestamp`` column. If that column ever mixes
clock sources (rx time versus insert time, backfills from device logs), the
boundaries blur by exactly that skew — the store stays self-consistent, but
neighbouring buckets inherit the difference.
"""

from __future__ import annotations

from malla.database import dialect

import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

#: Bucket width. Anything coarser than 15 minutes mis-assigns the packets around
#: a day boundary for offsets such as +05:30, +05:45 or +12:45.
BUCKET_SECONDS = 900

DAY_SECONDS = 86400


def snap_offset_minutes(tz_offset_minutes: int) -> int:
    """Floor a viewer's UTC offset to a multiple of the bucket width.

    Local day boundaries must land on bucket boundaries for the stored buckets
    to tile a viewer's day exactly. Every real-world UTC offset already is a
    multiple of a quarter hour; anything else (a hand-crafted request) is
    floored to the quarter hour below, east-positive, so the boundary never
    moves backwards into the day being summed.
    """
    minutes = BUCKET_SECONDS // 60
    return int(tz_offset_minutes) // minutes * minutes


@dataclass(frozen=True)
class ViewerWindow:
    """A viewer's local-calendar range, aligned to bucket boundaries.

    Built by :func:`viewer_window`. Readers take one of these rather than an
    offset plus a time range, so the offset a day is bucketed with and the
    boundaries it is summed over can never disagree.
    """

    offset_minutes: int
    offset_sec: int
    start_local: int
    today_local: int

    @property
    def start_utc(self) -> int:
        """Start of the window in UTC (bucket-aligned)."""
        return self.start_local - self.offset_sec

    @property
    def end_utc(self) -> int:
        """Exclusive end: the viewer's current local midnight, in UTC."""
        return self.today_local - self.offset_sec

    @property
    def day_epochs(self) -> list[int]:
        """Local-midnight epochs in the window, oldest first; today is last."""
        return list(
            range(self.start_local, self.today_local + DAY_SECONDS, DAY_SECONDS)
        )


def viewer_window(
    tz_offset_minutes: int,
    *,
    now: float | None = None,
    days: int | None = None,
    since: float | None = None,
) -> ViewerWindow:
    """The local-calendar window a viewer's request covers.

    *days* is a fixed trailing window (7d/30d), *since* a UTC epoch the window
    starts at (the "all" range starts at the first packet), and with neither the
    window is today alone.
    """
    offset_minutes = snap_offset_minutes(tz_offset_minutes)
    offset_sec = offset_minutes * 60
    current = time.time() if now is None else now
    today_local = (int(current + offset_sec) // DAY_SECONDS) * DAY_SECONDS
    if days is not None:
        start_local = today_local - max(0, days) * DAY_SECONDS
    elif since is not None:
        start_local = min(
            (int(since + offset_sec) // DAY_SECONDS) * DAY_SECONDS, today_local
        )
    else:
        start_local = today_local
    return ViewerWindow(offset_minutes, offset_sec, start_local, today_local)


def day_key(local_epoch: int) -> str:
    """ISO date for a local-midnight epoch (local time == shifted UTC)."""
    return datetime.fromtimestamp(local_epoch, tz=UTC).date().isoformat()


PACKET_TABLE = "activity_packet_quarter"
NODE_TABLE = "activity_node_quarter"
GATEWAY_TABLE = "activity_gateway_quarter"

TABLES: tuple[str, ...] = (PACKET_TABLE, NODE_TABLE, GATEWAY_TABLE)

ACTIVITY_QUARTER_TABLES_SQL = f"""
    CREATE TABLE IF NOT EXISTS {PACKET_TABLE} (
        bucket INTEGER PRIMARY KEY,
        total_packets INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS {NODE_TABLE} (
        bucket INTEGER NOT NULL,
        node_id INTEGER NOT NULL,
        PRIMARY KEY (bucket, node_id)
    ) WITHOUT ROWID;

    CREATE TABLE IF NOT EXISTS {GATEWAY_TABLE} (
        bucket INTEGER NOT NULL,
        gateway_id TEXT NOT NULL,
        PRIMARY KEY (bucket, gateway_id)
    ) WITHOUT ROWID;
"""

# No secondary index: the timeline reads the node table by bucket range and
# aggregates ``COUNT(DISTINCT node_id)``, which scans the primary-key order.
# ``idx_activity_node_quarter_node`` was declared but never selected.


def bucket_start(epoch: float) -> int:
    """Start of the bucket containing *epoch*."""
    return int(epoch) // BUCKET_SECONDS * BUCKET_SECONDS


def _bucket_sql(expr: str = "timestamp") -> str:
    """SQL for the 15-minute bucket start of *expr*."""
    width = BUCKET_SECONDS
    return f"({dialect.trunc_int(f'{expr} / {width}')} * {width})"


def latest_bucket(conn: sqlite3.Connection) -> int | None:
    """Newest bucket the store knows about, or ``None`` when it is empty."""
    row = conn.execute(f"SELECT MAX(bucket) FROM {PACKET_TABLE}").fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _first_packet_timestamp(conn: sqlite3.Connection) -> float | None:
    row = conn.execute("SELECT MIN(timestamp) FROM packet_history").fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0])


def pending(conn: sqlite3.Connection, *, until: float | None = None) -> bool:
    """Whether completed packets are still missing from the store.

    Data-aware on purpose: a quiet mesh produces no new packets, so the store is
    complete even though the clock has moved on.

    Gap shapes covered:

    - **Tail** (every call): completed packets newer than the newest stored
      bucket — the steady-state shape; one indexed existence query.
    - **Holes at or below the high-water mark** (throttled, see
      ``_HOLE_CHECK_INTERVAL_S``): a packet bucket with no stored rollup row.
      Covers a rebuilt/pruned table (whole prefix gone, as after restoring
      from corruption) and partial holes in the middle. ``refresh`` resumes
      at ``MAX(bucket)``, so without this check such holes would never fill.
    """
    end = bucket_start(until if until is not None else time.time())

    # Tail gap: anything completed after the newest stored bucket.
    newest = latest_bucket(conn)
    if newest is not None and newest + BUCKET_SECONDS < end:
        row = conn.execute(
            "SELECT 1 FROM packet_history WHERE timestamp >= ? AND timestamp < ? LIMIT 1",
            (newest + BUCKET_SECONDS, end),
        ).fetchone()
        if row is not None:
            return True

    # Holes at or below the high-water mark. Throttled: the full scan costs
    # seconds on a multi-gigabyte packet table, and mid-history holes only
    # appear after external intervention (a table rebuild or manual prune).
    # The tail check above keeps steady-state correctness every cycle. A
    # caller that passes *until* explicitly (backfills, migrations, tests)
    # asks about a specific point in time, so the throttle does not apply.
    global _next_hole_check
    now = time.time()
    if until is None and now < _next_hole_check:
        return False
    if until is None:
        _next_hole_check = now + _HOLE_CHECK_INTERVAL_S

    # Correlated NOT EXISTS: stops at the first packet whose bucket is
    # missing (PK lookup on the rollup), so an actual hole is found fast.
    # NOTE: no EXISTS/EXCEPT mixing — "EXISTS (subq) EXCEPT SELECT ..."
    # parses as "(EXISTS (subq)) EXCEPT ..." and silently always matches.
    row = conn.execute(
        f"SELECT EXISTS (SELECT 1 FROM packet_history ph WHERE ph.timestamp < ?"
        f" AND NOT EXISTS (SELECT 1 FROM {NODE_TABLE} q WHERE q.bucket = {_bucket_sql('ph.timestamp')}))",
        (end,),
    ).fetchone()[0]
    return bool(row)


# Full hole scans on a large database cost seconds; holes appear only after
# external intervention, so hourly is plenty.
_HOLE_CHECK_INTERVAL_S = 3600
_next_hole_check = 0.0


#: Largest span a single refresh transaction covers, in buckets: 96 x 15 min
#: == one day. The capture's writer lock is held per chunk, never for a whole
#: backfill, so packet ingestion waits at most one chunk.
DEFAULT_MAX_BUCKET_SPAN = 96


def _aggregate_range(conn: sqlite3.Connection, start: int, end: int) -> int:
    """Insert the bucket rows for ``[start, end)``. Caller owns the transaction.

    The three statements are the store's whole write path: idempotent
    (``INSERT OR IGNORE`` on the primary keys) and set-based per bucket.
    """
    window = (start, end)
    bucket = _bucket_sql()
    inserted = 0

    cursor = conn.execute(
        f"{dialect.insert_ignore_into()} {PACKET_TABLE} (bucket, total_packets) "
        f"SELECT {bucket} AS bucket, COUNT(*) FROM packet_history "
        "WHERE timestamp >= ? AND timestamp < ? GROUP BY bucket"
        f"{dialect.on_conflict_do_nothing()}",
        window,
    )
    inserted += cursor.rowcount

    cursor = conn.execute(
        f"{dialect.insert_ignore_into()} {NODE_TABLE} (bucket, node_id) "
        f"SELECT DISTINCT {bucket} AS bucket, from_node_id FROM packet_history "
        "WHERE timestamp >= ? AND timestamp < ? AND from_node_id IS NOT NULL"
        f"{dialect.on_conflict_do_nothing()}",
        window,
    )
    inserted += cursor.rowcount

    cursor = conn.execute(
        f"{dialect.insert_ignore_into()} {GATEWAY_TABLE} (bucket, gateway_id) "
        f"SELECT DISTINCT {bucket} AS bucket, gateway_id FROM packet_history "
        "WHERE timestamp >= ? AND timestamp < ? AND gateway_id IS NOT NULL"
        f"{dialect.on_conflict_do_nothing()}",
        window,
    )
    inserted += cursor.rowcount
    return inserted


def refresh_chunk(conn: sqlite3.Connection, start: int, end: int) -> int:
    """Aggregate the buckets in ``[start, end)`` and commit. Returns rows.

    One transaction: this is the unit the capture's writer lock is held for.
    """
    inserted = _aggregate_range(conn, start, end)
    conn.commit()
    return inserted


def resume_bucket(conn: sqlite3.Connection) -> int | None:
    """Bucket a fresh refresh would start from, or ``None`` if there is nothing.

    ``None`` means no packets at all. Otherwise the resume point is:

    - the first packet's bucket when the store is empty (cold backfill);
    - the oldest missing bucket when holes exist below the high-water mark
      (rebuilt/pruned table, or partial holes) — refolding the filled range
      is a no-op thanks to ``INSERT OR IGNORE``;
    - otherwise just after the newest stored bucket (steady state).
    """
    newest = latest_bucket(conn)
    first = _first_packet_timestamp(conn)
    first_bucket = None if first is None else bucket_start(first)
    if newest is None:
        return first_bucket
    resume = newest + BUCKET_SECONDS
    oldest_missing = conn.execute(
        f"SELECT MIN(b) FROM (SELECT {_bucket_sql()} AS b FROM packet_history WHERE timestamp < ? EXCEPT SELECT bucket FROM {NODE_TABLE})",
        (bucket_start(time.time()) + BUCKET_SECONDS,),
    ).fetchone()[0]
    if oldest_missing is not None:
        return min(resume, oldest_missing)
    return resume


def refresh(
    conn: sqlite3.Connection,
    *,
    until: float | None = None,
    since: float | None = None,
    max_bucket_span: int = DEFAULT_MAX_BUCKET_SPAN,
) -> int:
    """Append every completed bucket up to *until*. Returns rows inserted.

    Idempotent (``INSERT OR IGNORE`` on the primary keys) and incremental: with
    no *since* it resumes after the newest bucket already stored, so a first run
    backfills all retained history and later runs only touch the new buckets.

    The range is processed in chunks of at most *max_bucket_span* buckets, each
    committed on its own, so a backfill never holds a write transaction (or the
    capture's writer lock) for more than one chunk.
    """
    end = bucket_start(until if until is not None else time.time())
    if since is not None:
        start = bucket_start(since)
    else:
        resume = resume_bucket(conn)
        if resume is None:
            return 0
        start = resume
    if start >= end:
        return 0

    span = max(1, int(max_bucket_span)) * BUCKET_SECONDS
    inserted = 0
    while start < end:
        chunk_end = min(start + span, end)
        inserted += refresh_chunk(conn, start, chunk_end)
        start = chunk_end
    return inserted


def prune_before(conn: sqlite3.Connection, cutoff: float) -> int:
    """Drop the buckets that are wholly older than the retention *cutoff*.

    Called when data retention deletes old packets, so the store stops growing
    and the timeline stops reporting days whose source rows are gone. The bucket
    containing *cutoff* is kept even though part of it may already be expired:
    that way a bucket is never dropped while any of its packets are still
    retained. Returns rows deleted across the three bucket tables.

    Every bucket at or after the cutoff is then re-folded from the rows that
    are still present (deleted, then repopulated by the normal aggregate
    ``INSERT..SELECT`` in the caller's transaction) — the retention-edge bucket
    never carries counts of already-deleted packets.
    """
    cutoff_bucket = bucket_start(cutoff)
    deleted = 0
    for table in TABLES:
        cursor = conn.execute(f"DELETE FROM {table} WHERE bucket < ?", (cutoff_bucket,))
        deleted += cursor.rowcount

    # Only the retention-edge bucket can be stale: older buckets are gone and
    # newer buckets were folded from packets that are still present. Delete
    # and re-fold just that bucket from the surviving rows; re-folding the
    # whole retained store on every prune rewrites millions of rows under the
    # capture's writer lock.
    for table in TABLES:
        conn.execute(f"DELETE FROM {table} WHERE bucket = ?", (cutoff_bucket,))
    _aggregate_range(conn, cutoff_bucket, cutoff_bucket + BUCKET_SECONDS)
    return deleted


def _shifted_day(offset_sec: int) -> str:
    """SQL expression mapping a UTC bucket to the viewer's local date."""
    return dialect.unix_date(f"bucket + {int(offset_sec)}")


def daily_buckets(
    conn: sqlite3.Connection, window: ViewerWindow
) -> dict[str, dict[str, int]]:
    """Per-local-day totals for *window*: packets, distinct nodes, distinct gateways."""
    day = _shifted_day(window.offset_sec)
    stats: dict[str, dict[str, int]] = {}

    def entry(key: str) -> dict[str, int]:
        return stats.setdefault(key, {})

    for row in conn.execute(
        f"SELECT {day} AS day, SUM(total_packets) FROM {PACKET_TABLE} "
        "WHERE bucket >= ? AND bucket < ? GROUP BY day",
        (window.start_utc, window.end_utc),
    ):
        entry(row[0])["total_packets"] = int(row[1] or 0)

    for row in conn.execute(
        f"SELECT {day} AS day, COUNT(DISTINCT node_id) FROM {NODE_TABLE} "
        "WHERE bucket >= ? AND bucket < ? GROUP BY day",
        (window.start_utc, window.end_utc),
    ):
        entry(row[0])["active_nodes"] = int(row[1] or 0)

    for row in conn.execute(
        f"SELECT {day} AS day, COUNT(DISTINCT gateway_id) FROM {GATEWAY_TABLE} "
        "WHERE bucket >= ? AND bucket < ? GROUP BY day",
        (window.start_utc, window.end_utc),
    ):
        entry(row[0])["gateway_count"] = int(row[1] or 0)

    return stats


def new_nodes_by_day(conn: sqlite3.Connection, window: ViewerWindow) -> dict[str, int]:
    """Nodes first seen in each local day (``node_info`` is small and per-node)."""
    rows = conn.execute(
        f"SELECT {dialect.unix_date('first_seen + ?')} AS day, COUNT(*) "
        "FROM node_info WHERE first_seen >= ? AND first_seen < ? GROUP BY day",
        (window.offset_sec, window.start_utc, window.end_utc),
    ).fetchall()
    return {row[0]: int(row[1] or 0) for row in rows}
