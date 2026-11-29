import json
import logging
import re

import pytest
import structlog

from lib.logging import init_logging, logger


@pytest.fixture
def restore_root_logging():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    structlog.contextvars.clear_contextvars()
    yield
    root.handlers, root.level = handlers, level
    structlog.contextvars.clear_contextvars()


def test_console_line_matches_legacy_layout(capsys, restore_root_logging):
    init_logging("info")
    structlog.contextvars.bind_contextvars(request_id="0x0000abcd", volume_id="pvc-1")
    logger.info("mounted %s", "/mnt/a")

    line = capsys.readouterr().err.strip()
    # time│LEVEL   │THREADHEX│logger         │ message
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}│INFO    │[0-9A-F]+│vast-csi\.tests │ mounted /mnt/a",
        line,
    )
    # Bound RPC context is JSON-only.
    assert "request_id=" not in line
    assert "volume_id=" not in line


def test_console_always_shows_logger_name(capsys, restore_root_logging):
    init_logging("info")
    logging.getLogger("vast-csi").info("driver line")
    logging.getLogger("grpc._channel").info("connection reset")
    err = capsys.readouterr().err
    assert re.search(r"│vast-csi │ driver line$", err, re.M)
    assert re.search(r"│grpc\._channel │ connection reset$", err, re.M)


def test_console_keeps_non_request_extras(capsys, restore_root_logging):
    init_logging("info")
    structlog.contextvars.bind_contextvars(request_id="0x1", method="CreateVolume")
    logger.info("resized", extra={"size_gb": 5})
    line = capsys.readouterr().err.strip()
    assert line.endswith("resized size_gb=5")
    assert "request_id=" not in line
    assert "method=" not in line


def test_json_format_keeps_fields_and_exception(capsys, restore_root_logging):
    init_logging("info", fmt="json")
    structlog.contextvars.bind_contextvars(request_id="0x1")
    try:
        raise ValueError("bad")
    except ValueError:
        logger.exception("failed")

    record = json.loads(capsys.readouterr().err)
    assert record["event"] == "failed"
    assert record["level"] == "error"
    assert record["request_id"] == "0x1"
    assert "ValueError: bad" in record["exception"]


def test_stdlib_extra_becomes_json_field(capsys, restore_root_logging):
    init_logging("info", fmt="json")
    logger.info("resized", extra={"size_gb": 5})
    record = json.loads(capsys.readouterr().err)
    assert record["event"] == "resized"
    assert record["size_gb"] == 5


def test_run_with_timeout_keeps_bound_fields(capsys, restore_root_logging):
    from vast_csi.utils import run_with_timeout

    init_logging("info", fmt="json")
    structlog.contextvars.bind_contextvars(request_id="0x2")
    run_with_timeout(lambda: logger.info("in worker"), timeout=5)
    record = json.loads(capsys.readouterr().err)
    assert record["event"] == "in worker"
    assert record["request_id"] == "0x2"


def test_level_filters_debug(capsys, restore_root_logging):
    init_logging("info")
    logger.debug("hidden")
    assert capsys.readouterr().err == ""


def test_indented_logs_done_footer(capsys, restore_root_logging):
    init_logging("info")
    with logger.indented("section"):
        logger.info("inside")
    err = capsys.readouterr().err
    assert "┌─ [section]" in err
    assert "inside" in err
    assert "└─ [DONE]" in err
    assert "(section)" in err


def test_indented_logs_failed_footer(capsys, restore_root_logging):
    init_logging("info")
    with pytest.raises(RuntimeError):
        with logger.indented("boom"):
            raise RuntimeError("x")
    err = capsys.readouterr().err
    assert "┌─ [boom]" in err
    assert "╘═ [FAILED]" in err


def test_notice_above_info(capsys, restore_root_logging):
    init_logging("info")
    logger.notice("heads up")
    err = capsys.readouterr().err
    assert "NOTICE" in err
    assert "heads up" in err


def test_console_prefixes_multiline_body(capsys, restore_root_logging):
    init_logging("info")
    logging.getLogger("vast-csi").info(">>> [POST] https://example/\n    {'params': None}")
    lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    assert len(lines) == 2
    assert lines[0].endswith("│ >>> [POST] https://example/")
    assert lines[1].endswith("│     {'params': None}")
    assert "│vast-csi │" in lines[0]
