"""PostgreSQL connection wrapper that looks like sqlite3 to Malla callers.

The wrapper converts ``?`` / ``:name`` placeholders and escapes ``%`` for
psycopg. It does not rewrite SQL dialect: queries must already be valid
PostgreSQL, produced by :mod:`malla.database.dialect`.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import Any

logger = logging.getLogger(__name__)

_PRAGMA_ANY = re.compile(r"^\s*PRAGMA\b", re.IGNORECASE)
_NAMED = re.compile(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)")


class CompatRow:
    """sqlite3.Row stand-in: index and name access, ``dict(row)`` works."""

    __slots__ = ("_columns", "_values", "_map")

    def __init__(self, columns: list[str], values: tuple[Any, ...]) -> None:
        coerced = tuple(_coerce_value(v) for v in values)
        self._columns = columns
        self._values = coerced
        self._map = dict(zip(columns, coerced, strict=False))

    def __getitem__(self, key: int | str) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        return list(self._columns)

    def __contains__(self, key: object) -> bool:
        return key in self._map


def _coerce_value(value: Any) -> Any:
    """Map PostgreSQL driver types onto the SQLite-shaped values callers expect."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _split_sql_strings(sql: str) -> list[tuple[str, bool]]:
    parts: list[tuple[str, bool]] = []
    buf: list[str] = []
    i = 0
    in_str = False
    quote = ""
    while i < len(sql):
        ch = sql[i]
        if in_str:
            buf.append(ch)
            if ch == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                parts.append(("".join(buf), True))
                buf = []
                in_str = False
            i += 1
            continue
        if ch in {"'", '"'}:
            if buf:
                parts.append(("".join(buf), False))
                buf = []
            in_str = True
            quote = ch
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        parts.append(("".join(buf), in_str))
    return parts


def prepare_sql(sql: str, params: Any = None) -> str:
    """Convert SQLite-style placeholders to psycopg pyformat and escape ``%``."""
    named = isinstance(params, dict)
    out: list[str] = []
    for chunk, is_str in _split_sql_strings(sql):
        if is_str:
            out.append(chunk.replace("%", "%%"))
            continue
        converted = chunk.replace("%", "%%")
        if named:
            converted = _NAMED.sub(r"%(\1)s", converted)
        else:
            converted = converted.replace("?", "%s")
        out.append(converted)
    return "".join(out)


class PgCursor:
    """Cursor that binds placeholders and returns :class:`CompatRow` rows."""

    def __init__(self, raw_cursor: Any, connection: PgConnection) -> None:
        self._cur = raw_cursor
        self.connection = connection
        self._pragma_rows: list[CompatRow] | None = None
        self._pragma_index = 0

    def execute(self, sql: str, params: Any = None) -> PgCursor:
        self._pragma_rows = None
        if _PRAGMA_ANY.match(sql):
            lowered = sql.lower()
            if "page_count" in lowered or "page_size" in lowered:
                self._pragma_rows = [CompatRow(["value"], (0,))]
            elif "journal_mode" in lowered:
                self._pragma_rows = [CompatRow(["journal_mode"], ("wal",))]
            else:
                self._pragma_rows = []
            self._pragma_index = 0
            return self
        adapted = prepare_sql(sql, params)
        if params is None:
            self._cur.execute(adapted)
        else:
            self._cur.execute(adapted, params)
        return self

    def executemany(self, sql: str, seq_of_params: Any) -> PgCursor:
        sample = seq_of_params[0] if seq_of_params else None
        adapted = prepare_sql(sql, sample)
        self._cur.executemany(adapted, seq_of_params)
        return self

    def fetchone(self) -> CompatRow | None:
        if self._pragma_rows is not None:
            if self._pragma_index >= len(self._pragma_rows):
                return None
            row = self._pragma_rows[self._pragma_index]
            self._pragma_index += 1
            return row
        raw = self._cur.fetchone()
        if raw is None:
            return None
        return self._wrap(raw)

    def fetchall(self) -> list[CompatRow]:
        if self._pragma_rows is not None:
            rows = self._pragma_rows[self._pragma_index :]
            self._pragma_index = len(self._pragma_rows)
            return rows
        return [self._wrap(raw) for raw in self._cur.fetchall()]

    def _wrap(self, raw: Any) -> CompatRow:
        columns = [desc[0] for desc in (self._cur.description or ())]
        if isinstance(raw, dict):
            values = tuple(raw[col] for col in columns)
        else:
            values = tuple(raw)
        return CompatRow(columns, values)

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount)

    @property
    def lastrowid(self) -> int | None:
        return None

    @property
    def description(self) -> Any:
        return self._cur.description

    def close(self) -> None:
        self._cur.close()

    def __iter__(self):
        return iter(self.fetchall())


class PgConnection:
    """sqlite3.Connection stand-in over a psycopg connection."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self.row_factory = None

    @property
    def raw(self) -> Any:
        """Underlying psycopg connection (COPY, server-side cursors)."""
        return self._raw

    def cursor(self) -> PgCursor:
        return PgCursor(self._raw.cursor(), self)

    def execute(self, sql: str, params: Any = None) -> PgCursor:
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def executemany(self, sql: str, seq_of_params: Any) -> PgCursor:
        cur = self.cursor()
        cur.executemany(sql, seq_of_params)
        return cur

    def executescript(self, sql: str) -> None:
        for statement in _split_statements(sql):
            self.execute(statement)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()

    def __enter__(self) -> PgConnection:
        return self

    def __exit__(self, *exc: object) -> None:
        if exc[0] is None:
            self.commit()
        else:
            self.rollback()
        self.close()


def _split_statements(sql: str) -> list[str]:
    """Split on semicolons that are not inside quotes or ``$$`` bodies."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    in_str = False
    quote = ""
    in_dollar = False
    while i < len(sql):
        ch = sql[i]
        if in_dollar:
            buf.append(ch)
            if sql.startswith("$$", i):
                buf.append("$")
                i += 2
                in_dollar = False
                continue
            i += 1
            continue
        if in_str:
            buf.append(ch)
            if ch == quote:
                in_str = False
            i += 1
            continue
        if sql.startswith("$$", i):
            buf.append("$$")
            i += 2
            in_dollar = True
            continue
        if ch in {"'", '"'}:
            in_str = True
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            statement = "".join(buf).strip()
            if statement:
                statements.append(statement)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def connect_postgres(url: str, *, timeout: float = 30.0) -> PgConnection:
    """Open a PostgreSQL connection wrapped for Malla's sqlite3 call sites."""
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - optional extra
        raise RuntimeError(
            "PostgreSQL support needs the psycopg package. "
            "Install malla with its postgres extra or add psycopg[binary]."
        ) from exc

    conn = psycopg.connect(url, connect_timeout=max(1, int(timeout)))
    conn.autocommit = False
    logger.debug("Opened PostgreSQL connection")
    return PgConnection(conn)
