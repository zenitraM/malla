# This module implements application-wide configuration handling.
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration data model
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AppConfig:
    """Application configuration loaded from YAML and environment variables."""

    # Core UI settings
    name: str = "Malla"
    home_markdown: str = ""

    # Operator page customization (trusted deployment config, not user input).
    # custom_css is inlined in a <style> at the end of every page's <head>;
    # custom_html_head is raw HTML injected right after it (favicon, meta,
    # <link>, <script>, ...). Both let operators restyle or extend the UI
    # without editing templates or rebuilding the image. Because the theme is
    # driven by Bootstrap CSS variables, overriding e.g. --bs-primary in
    # custom_css recolors the whole site (buttons, links, navbar, ...).
    custom_css: str = ""
    custom_html_head: str = ""

    # Flask/server settings
    secret_key: str = "dev-secret-key-change-in-production"
    database_file: str = "meshtastic_history.db"
    # sqlite (default) or postgres. Empty means: postgres if database_url is
    # set, otherwise sqlite. Corresponding env var: MALLA_DATABASE_BACKEND
    database_backend: str = ""
    # PostgreSQL/Timescale URL. Empty keeps SQLite at database_file.
    # Corresponding env var: MALLA_DATABASE_URL
    database_url: str = ""
    host: str = "0.0.0.0"
    port: int = 5008
    debug: bool = False

    # MQTT capture settings
    mqtt_broker_address: str = "127.0.0.1"
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_topic_prefix: str = "msh"
    mqtt_topic_suffix: str = "/+/+/+/#"
    mqtt_client_id: str | None = None

    # Meshtastic channel default key (for optional packet decryption)
    # Supports comma-separated list of base64-encoded keys
    default_channel_key: str = "1PG7OiApB1nwvP+rz05pAQ=="

    # Logging
    log_level: str = "INFO"
    # Optional rotating log file. Empty (default) logs to stdout only.
    # Corresponding env var: MALLA_LOG_FILE
    log_file: str = ""

    # Data cleanup settings
    # Number of hours after which to delete old data (0 = never delete)
    data_retention_hours: int = 0

    # Optional decoded history tables. Off by default so existing instances
    # keep writing only packet_history. Each table has its own node filter
    # and TTL. Empty node_ids and name_regex keep every node.
    store_packet_reception: bool = False
    store_telemetry: bool = False
    store_position: bool = False
    store_traceroute: bool = False
    store_map_report: bool = False
    derived_decode_mode: str = "background"
    packet_reception_ttl_hours: int = 2160
    telemetry_ttl_hours: int = 8760
    position_ttl_hours: int = 4320
    traceroute_ttl_hours: int = 2160
    map_report_ttl_hours: int = 4320
    packet_reception_node_ids: str = ""
    packet_reception_name_regex: str = ""
    telemetry_node_ids: str = ""
    telemetry_name_regex: str = ""
    position_node_ids: str = ""
    position_name_regex: str = ""
    traceroute_node_ids: str = ""
    traceroute_name_regex: str = ""
    map_report_node_ids: str = ""
    map_report_name_regex: str = ""
    # packet_history rows decoded per derived-worker chunk. Smaller batches
    # keep Timescale memory flatter; the worker still catches up over time.
    derived_backfill_batch: int = 2000

    # Reverse proxy settings
    # Comma-separated IPs of trusted reverse proxies. When set, ProxyFix trusts
    # one trusted proto hop, and Gunicorn is configured to accept forwarded
    # headers only from these exact proxy IPs.
    # Corresponding env var: MALLA_TRUSTED_PROXY_IPS
    trusted_proxy_ips: str | None = None

    # Header carrying the original client IP from a trusted reverse proxy.
    # Common values are X-Forwarded-For, X-Real-IP, or CF-Connecting-IP.
    # Corresponding env var: MALLA_TRUSTED_PROXY_CLIENT_IP_HEADER
    trusted_proxy_client_ip_header: str = "X-Forwarded-For"

    # OpenTelemetry settings
    otlp_endpoint: str | None = None

    # Gunicorn settings
    gunicorn_workers: int | None = None
    gunicorn_threads: int = 1

    # Internal attribute to remember the source file used
    _config_path: Path | None = field(default=None, repr=False, compare=False)

    def get_decryption_keys(self) -> list[str]:
        """Parse and return list of decryption keys from the configuration.

        Supports both single keys and comma-separated lists of keys.
        Empty keys are filtered out.

        Returns:
            List of base64-encoded decryption keys
        """
        if not self.default_channel_key:
            return []

        # Split by comma and strip whitespace
        keys = [key.strip() for key in self.default_channel_key.split(",")]

        # Filter out empty keys
        return [key for key in keys if key]


# ---------------------------------------------------------------------------
# Loader helpers
# ---------------------------------------------------------------------------


_YAML_DEFAULT_PATH = "config.yaml"
_ENV_PREFIX = "MALLA_"  # Prefix for environment variable overrides


def _resolve_type(t: Any) -> Any:  # noqa: ANN001
    """Resolve **t** which may be a string forward-reference or Optional into a real type."""

    if isinstance(t, str):
        # Strip Optional[X] / X | None suffix to get the base type
        base = t.replace(" | None", "").strip()
        builtins_map = {"bool": bool, "int": int, "float": float, "str": str}
        return builtins_map.get(base, str)
    return t


def _coerce_value(value: str, target_type):  # noqa: ANN001
    """Coerce *value* (a string from env) to *target_type* (which may be a string)."""

    target_type = _resolve_type(target_type)

    try:
        if target_type is bool:
            return value.lower() in {"1", "true", "yes", "on"}
        if target_type is int:
            return int(value)
        if target_type is float:
            return float(value)
    except ValueError:
        logger.warning(
            "Could not coerce environment variable '%s' to %s – using raw string",
            value,
            target_type,
        )
    return value


def load_config(config_path: str | os.PathLike | None = None) -> AppConfig:  # noqa: C901
    """Load configuration in the following precedence order:

    1. Defaults defined in :class:`AppConfig`.
    2. YAML file (``config.yaml`` or path provided via *config_path* or the
       ``MALLA_CONFIG_FILE`` environment variable).
    3. Environment variables prefixed with ``MALLA_`` (e.g. ``MALLA_NAME``)
       – case-insensitive.  **This is the only supported override mechanism.**
    """

    # Step 1 – start with the defaults from the dataclass converted to dict
    data: dict[str, object] = {}

    # Determine the YAML path to use (step 2)
    yaml_path = (
        Path(config_path)  # explicit argument wins
        if config_path is not None
        else Path(os.getenv("MALLA_CONFIG_FILE", _YAML_DEFAULT_PATH))
    )

    if yaml_path.is_file():
        try:
            with yaml_path.open("r", encoding="utf-8") as fp:
                file_data = yaml.safe_load(fp) or {}
            if not isinstance(file_data, dict):
                logger.warning(
                    "YAML config file %s must contain a mapping at top-level – ignoring",
                    yaml_path,
                )
                file_data = {}
            data.update(file_data)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to read YAML config from %s: %s", yaml_path, exc)

    # Step 3 – look for env vars prefixed with MALLA_
    for field_name, field_obj in AppConfig.__dataclass_fields__.items():  # type: ignore[attr-defined]
        env_key = f"{_ENV_PREFIX}{field_name}".upper()
        if env_key in os.environ:
            data[field_name] = _coerce_value(os.environ[env_key], field_obj.type)

    # Construct the config instance
    config = AppConfig(**data)  # type: ignore[arg-type]
    config._config_path = yaml_path if yaml_path.is_file() else None

    logger.debug("Loaded application configuration: %s", config)
    return config


# Convenience singleton to avoid re-loading throughout the process
_config_singleton: AppConfig | None = None


def get_config() -> AppConfig:
    """Return a singleton :class:`AppConfig` instance loaded with *load_config()*.
    Subsequent calls return the cached object.
    """

    global _config_singleton  # noqa: PLW0603
    if _config_singleton is None:
        _config_singleton = load_config()
    return _config_singleton


# ---------------------------------------------------------------------------
# Helper for unit tests to override the cached singleton
# ---------------------------------------------------------------------------


def _override_config(new_cfg: AppConfig) -> None:  # noqa: D401, ANN001
    """Force the global singleton to *new_cfg* (used internally by tests)."""

    global _config_singleton  # noqa: PLW0603
    _config_singleton = new_cfg


def _clear_config_cache() -> None:
    """Clear the global config singleton cache (used internally by tests)."""

    global _config_singleton  # noqa: PLW0603
    _config_singleton = None
