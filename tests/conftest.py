"""Shared pytest hooks: one logger facade (``vast_csi.logging``) for prod + tests."""
from __future__ import annotations

import logging
import os

import pytest

from lib.logging import init_logging, make_test_formatter

_NOISY_LOGGERS = (
    "urllib3",
    "urllib3.connectionpool",
    "kubernetes",
    "kubernetes.client",
    "httpx",
    "httpcore",
)


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    init_logging(level)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    # structlog chain is live; drop root StreamHandler so only pytest log_cli emits
    # (avoids double lines + two ProcessorFormatters consuming one LogRecord).
    logging.getLogger().handlers.clear()

    logging_plugin = config.pluginmanager.get_plugin("logging-plugin")
    if logging_plugin is None:
        return
    # log_cli stream often not a TTY — force colors unless NO_COLOR (https://no-color.org).
    use_color = not os.environ.get("NO_COLOR", "")
    colored = make_test_formatter(colors=use_color)
    plain = make_test_formatter(colors=False)
    for attr, formatter in (
        ("log_cli_handler", colored),
        ("report_handler", colored),
        ("log_file_handler", plain),
        ("caplog_handler", plain),
    ):
        handler = getattr(logging_plugin, attr, None)
        if handler is not None:
            handler.setFormatter(formatter)
