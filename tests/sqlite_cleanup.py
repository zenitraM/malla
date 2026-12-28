"""Windows-safe removal of temporary SQLite files used by tests."""

from __future__ import annotations

import gc
import os
import time


def unlink_sqlite(path: str, *, attempts: int = 40, delay_s: float = 0.05) -> None:
    """Delete *path*, retrying while a background reader still holds the file.

    Linux unlinks an open SQLite file; Windows raises ``PermissionError``.
    Analytics SWR threads and similar request-side workers can keep a handle
    for a short time after the test client returns.
    """
    last_error: Exception | None = None
    for _ in range(attempts):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            last_error = exc
            gc.collect()
            time.sleep(delay_s)
    if last_error is not None:
        raise last_error
