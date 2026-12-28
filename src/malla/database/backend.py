"""Select SQLite (default) or PostgreSQL/TimescaleDB from configuration."""

from __future__ import annotations

import os
from urllib.parse import urlparse

from malla.config import get_config

_POSTGRES_SCHEMES = frozenset({"postgres", "postgresql", "postgresql+psycopg"})
_POSTGRES_NAMES = frozenset({"postgres", "postgresql", "timescale", "timescaledb"})
_SQLITE_NAMES = frozenset({"sqlite", "sqlite3"})


def database_url() -> str:
    """Return the configured PostgreSQL URL, or empty when unset.

    ``MALLA_DATABASE_URL`` wins over the YAML ``database_url`` field.
    """
    env = os.getenv("MALLA_DATABASE_URL")
    if env is not None:
        return env.strip()
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            configured = current_app.config.get("DATABASE_URL")
            if configured:
                return str(configured).strip()
    except Exception:  # pragma: no cover - Flask missing is not fatal
        pass
    return (get_config().database_url or "").strip()


def _explicit_backend() -> str:
    env = os.getenv("MALLA_DATABASE_BACKEND")
    if env is not None and env.strip():
        return env.strip().lower()
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            configured = current_app.config.get("DATABASE_BACKEND")
            if configured:
                return str(configured).strip().lower()
    except Exception:  # pragma: no cover
        pass
    return (get_config().database_backend or "").strip().lower()


def _url_looks_postgres(url: str) -> bool:
    if not url:
        return False
    scheme = urlparse(url).scheme.lower()
    return scheme in _POSTGRES_SCHEMES or url.startswith("postgresql")


def selected_backend() -> str:
    """Return ``sqlite`` or ``postgres``.

    Explicit ``database_backend`` wins. If it is empty, a PostgreSQL URL
    selects postgres; otherwise SQLite stays the default.
    """
    explicit = _explicit_backend()
    url = database_url()
    if explicit:
        if explicit in _SQLITE_NAMES:
            return "sqlite"
        if explicit in _POSTGRES_NAMES:
            if not url:
                raise RuntimeError(
                    "database_backend is postgres but MALLA_DATABASE_URL is empty"
                )
            return "postgres"
        raise RuntimeError(
            f"Unknown database_backend {explicit!r}; use sqlite or postgres"
        )
    if _url_looks_postgres(url):
        return "postgres"
    return "sqlite"


def using_postgres(url: str | None = None) -> bool:
    """Whether the active backend is PostgreSQL.

    *url* is accepted for call-site compatibility: a non-empty postgres URL
    still counts as postgres when no explicit backend is set.
    """
    if url is not None:
        return _url_looks_postgres(url.strip())
    return selected_backend() == "postgres"


def backend_name() -> str:
    """``postgres`` or ``sqlite`` for logs and health checks."""
    return selected_backend()
