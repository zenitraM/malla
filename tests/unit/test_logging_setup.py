"""Logging defaults must stay bounded in long-running Docker deployments."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from malla.config import AppConfig, _clear_config_cache, _override_config
from malla.logging_setup import configure_logging, reset_logging_for_tests
from src.malla import mqtt_capture
from tests.unit.test_mqtt_capture_hardening import build_text_message

pytestmark = pytest.mark.unit

SRC_DIR = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
        if handler not in old_handlers:
            handler.close()
    for handler in old_handlers:
        root.addHandler(handler)
    root.setLevel(old_level)
    reset_logging_for_tests()
    _clear_config_cache()


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC_DIR) + (os.pathsep + existing if existing else "")
    env.pop("MALLA_LOG_FILE", None)
    return env


def test_capture_import_does_not_create_app_log(tmp_path: Path):
    """Capture must not inherit the web UI FileHandler via package import."""

    result = subprocess.run(
        [sys.executable, "-c", "import malla.mqtt_capture"],
        cwd=tmp_path,
        env=_subprocess_env(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "app.log").exists()


def test_web_ui_import_does_not_create_app_log(tmp_path: Path):
    result = subprocess.run(
        [sys.executable, "-c", "import malla.web_ui"],
        cwd=tmp_path,
        env=_subprocess_env(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "app.log").exists()


def test_package_create_app_remains_available():
    import malla
    from malla import create_app

    assert callable(create_app)
    assert "create_app" in dir(malla)


def test_optional_log_file_is_rotated(tmp_path: Path, restore_logging):
    log_path = tmp_path / "malla.log"
    _clear_config_cache()
    reset_logging_for_tests()
    _override_config(AppConfig(log_file=str(log_path), log_level="INFO"))

    configure_logging(force=True)
    logging.getLogger("malla.test").info("rotated-file-check")

    assert log_path.is_file()
    assert "rotated-file-check" in log_path.read_text(encoding="utf-8")
    file_handlers = [
        handler
        for handler in logging.getLogger().handlers
        if handler.__class__.__name__ == "RotatingFileHandler"
    ]
    assert len(file_handlers) == 1
    assert file_handlers[0].maxBytes == 10 * 1024 * 1024
    assert file_handlers[0].backupCount == 5


def test_packet_text_is_logged_at_debug_not_info(monkeypatch, caplog):
    monkeypatch.setattr(mqtt_capture, "log_packet_to_database", lambda *_a, **_k: None)
    message = build_text_message()

    with caplog.at_level(logging.INFO):
        mqtt_capture.process_message(message.topic, message.payload)
    assert "Text message from" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        mqtt_capture.process_message(message.topic, message.payload)
    assert "Text message from" in caplog.text
