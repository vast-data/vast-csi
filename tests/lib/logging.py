"""Test-only logging helpers on top of the driver's ``vast_csi.logging``: NOTICE level, ``indented`` sections,
colors, and always-visible pytest lines."""
import logging
import sys
from contextlib import contextmanager
from time import perf_counter

from vast_csi.logging import Logger, init_logging, make_formatter, render_console

__all__ = ["NOTICE", "init_logging", "logger", "make_test_formatter", "progress", "visible"]

NOTICE = logging.INFO + 1
logging.addLevelName(NOTICE, "NOTICE")

_RESET = "\033[0m"
_LEVEL_STYLES = {
    "debug": "\033[1;34m",
    "info": "\033[1m",
    "notice": "\033[36m",
    "warning": "\033[1;33m",
    "error": "\033[1;31m",
    "critical": "\033[1;31m",
}


class TestLogger(Logger):
    def notice(self, msg, *args, **kwargs):
        if self.isEnabledFor(NOTICE):
            self._log(NOTICE, msg, args, **kwargs)

    @contextmanager
    def indented(self, header=None, *args, level=NOTICE, timing=True, footer=True):
        """Log ``┌─ [header]``, run the body, then log ``└─ [DONE]`` / ``╘═ [FAILED]`` / ``╘═ [ABORTED]``."""
        header = (header % args) if header and args else (header or "")
        self.log(level, "┌─ [%s]", header)
        start = perf_counter() if timing else None

        def _duration():
            return f" in {perf_counter() - start:.2f}s" if start is not None else ""

        try:
            yield
        except (KeyboardInterrupt, SystemExit):
            if footer:
                self.log(level, "╘═ [ABORTED]%s (%s)", _duration(), header)
            raise
        except Exception:
            if footer:
                self.log(level, "╘═ [FAILED]%s (%s)", _duration(), header)
            raise
        else:
            if footer:
                self.log(level, "└─ [DONE]%s (%s)", _duration(), header)


def _make_test_logger():
    previous = logging.getLoggerClass()
    logging.setLoggerClass(TestLogger)
    try:
        return logging.getLogger("vast-csi.tests")
    finally:
        logging.setLoggerClass(previous)


logger = _make_test_logger()


def _render_colored(logger_, method_name, event_dict):
    style = _LEVEL_STYLES.get(event_dict.get("level", ""), "")
    line = render_console(logger_, method_name, event_dict)
    return f"{style}{line}{_RESET}" if style else line


def make_test_formatter(colors=False):
    return make_formatter(renderer=_render_colored if colors else None)


def visible(msg: str, config=None) -> None:
    """Always-visible terminal line(s); bypasses pytest capture; does not log.

    Pytest's default FD capture redirects fd 1, so writes to ``sys.__stdout__``
    are still swallowed. Prefer suspending capture via the capturemanager; fall
    back to ``/dev/tty`` (works from sampler background threads without config).
    """
    text = "\n".join(msg.splitlines() or [""])

    cap = None
    if config is not None:
        cap = config.pluginmanager.get_plugin("capturemanager")
    if cap is not None:
        with cap.global_and_fixture_disabled():
            print(text, flush=True)
        return

    try:
        with open("/dev/tty", "w") as tty:
            tty.write(text + "\n")
            tty.flush()
        return
    except OSError:
        pass

    stream = getattr(sys, "__stdout__", None) or sys.stdout
    stream.write(text + "\n")
    stream.flush()


def progress(msg: str, config=None) -> None:
    """Always-visible e2e setup line (pytest capture does not hide it)."""
    logger.info(msg)
    visible(msg, config)
