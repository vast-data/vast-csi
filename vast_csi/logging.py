import logging
import re

import structlog
from plumbum.commands.modifiers import PipeToLoggerMixin


class Logger(logging.Logger, PipeToLoggerMixin):
    pass


logging.setLoggerClass(Logger)


logger = logging.getLogger("vast-csi")

_HIDDEN_CONSOLE_KEYS = frozenset({"request_id", "method", "volume_id", "snapshot_id"})
_NEEDS_QUOTING = re.compile(r"[\s\"'=]|^$").search


def _callsite(fmt):
    """Console only needs the thread id; JSON keeps the full callsite set."""
    params = {structlog.processors.CallsiteParameter.THREAD}
    if fmt == "json":
        params |= {
            structlog.processors.CallsiteParameter.FUNC_NAME,
            structlog.processors.CallsiteParameter.LINENO,
            structlog.processors.CallsiteParameter.THREAD_NAME,
        }
    return structlog.processors.CallsiteParameterAdder(params)


def _shared_processors(fmt):
    """Processors run on both stdlib and structlog entries, so both render identically."""
    timestamper = (
        structlog.processors.TimeStamper(fmt="iso", utc=True)
        if fmt == "json"
        else structlog.processors.TimeStamper(fmt="%Y-%m-%d %H:%M:%S,%f", utc=False)
    )
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        timestamper,
        _callsite(fmt),
    ]


def _field_value(value):
    return repr(value) if not isinstance(value, str) or _NEEDS_QUOTING(value) else value


def render_console(_, __, event_dict):
    """Console layout: ``time│LEVEL   │THREADHEX│logger │ message``.

    Logger name is always shown (including ``vast-csi``), matching the pre-structlog
    layout. Bound RPC context stays JSON-only; other ``extra`` / kwargs append as
    ``key=value``.
    """
    event_dict.pop("lineno", None)
    event_dict.pop("func_name", None)
    event_dict.pop("thread_name", None)
    logger_name = event_dict.pop("logger", "") or ""
    thread_id = int(event_dict.pop("thread", 0) or 0)
    # TimeStamper with ``%f`` yields microseconds; keep millisecond precision like logging.
    timestamp = event_dict.pop("timestamp")[:-3]
    level = event_dict.pop("level").upper()
    event = str(event_dict.pop("event"))
    exception = event_dict.pop("exception", None)
    extras = " ".join(
        f"{key}={_field_value(value)}"
        for key, value in sorted(event_dict.items())
        if key not in _HIDDEN_CONSOLE_KEYS
    )
    if extras:
        event = event.replace("\n", f" {extras}\n", 1) if "\n" in event else f"{event} {extras}"
    # Width 8 fits CRITICAL; one space after the logger name before │.
    prefix = f"{timestamp}│{level:8}│{thread_id:X}│{logger_name} │ "
    rendered = "\n".join(prefix + line for line in (event.splitlines() or [""]))
    return f"{rendered}\n{exception}" if exception else rendered


def make_formatter(fmt="console", renderer=None):
    """Build the ``ProcessorFormatter`` for console text or JSON lines; *renderer* overrides the console one."""
    if fmt == "json":
        renderer = structlog.processors.JSONRenderer()
    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[*_shared_processors(fmt), structlog.stdlib.ExtraAdder()],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer or render_console,
        ],
    )


def init_logging(level, fmt="console"):
    """Route all stdlib and structlog logging to stderr as console text or JSON lines (*fmt*)."""
    handler = logging.StreamHandler()
    handler.setFormatter(make_formatter(fmt))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *_shared_processors(fmt),
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
