"""
Malla - Meshtastic MQTT to SQLite capture and web monitoring tools.

A comprehensive web UI for browsing and analyzing Meshtastic mesh network health data.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .web_ui import create_app as create_app

__version__ = "0.1.0"
__title__ = "Malla"
__description__ = "A comprehensive web UI for browsing and analyzing Meshtastic mesh network health data"
__author__ = "Malla Contributors"
__license__ = "MIT"

__all__ = [
    "create_app",
    "__version__",
    "__title__",
    "__description__",
    "__author__",
    "__license__",
]


def __getattr__(name: str):
    """Load the Flask factory on first use.

    ``malla-capture`` imports ``malla.mqtt_capture``. An eager
    ``from .web_ui import create_app`` used to run the web UI logging
    setup in the capture process as a side effect of that import.
    """

    if name == "create_app":
        from .web_ui import create_app

        return create_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
