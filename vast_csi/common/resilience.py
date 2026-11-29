import functools
import inspect
import logging

logger = logging.getLogger(__name__)


class Retry(Exception):
    """Raise from a function decorated with ``tenacity.retry(retry=retry_if_exception_type(Retry))`` to retry it."""


def resilient(func=None, *, default=None, acceptable=Exception, msg=None, log_level=logging.DEBUG):
    """Suppress *acceptable* exceptions raised by the decorated function, returning *default* instead."""
    if func is None:
        return functools.partial(resilient, default=default, acceptable=acceptable, msg=msg, log_level=log_level)
    msg = msg or f"ignoring error in {func.__qualname__} ({{type}})"

    @functools.wraps(func)
    def inner(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except acceptable as exc:
            logger.log(log_level, msg.format(exc=exc, type=type(exc).__qualname__))
            if log_level > logging.DEBUG:
                logger.debug("Traceback:", exc_info=True)
            return default

    return inner


def kwargs_resilient(func):
    """Drop keyword arguments that *func* does not accept (unless it takes ``**kwargs``)."""
    spec = inspect.getfullargspec(inspect.unwrap(func))
    if spec.varkw is not None:
        return func
    acceptable = set(spec.args) | set(spec.kwonlyargs)

    @functools.wraps(func)
    def inner(*args, **kwargs):
        return func(*args, **{k: v for k, v in kwargs.items() if k in acceptable})

    return inner
