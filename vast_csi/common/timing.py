import time
from contextlib import contextmanager

import tenacity

from .exceptions import PredicateNotSatisfied, TimeoutException


class Timer:
    """Wall-clock stopwatch with optional expiration (seconds)."""

    __slots__ = ("t0", "t1", "expiration")

    def __init__(self, now=None, expiration=None):
        self.reset(now)
        self.expiration = expiration

    def reset(self, now=None):
        self.t0 = time.time() if now is None else now
        self.t1 = None

    def stop(self):
        self.t1 = time.time()
        return self.t1 - self.t0

    @property
    def stopped(self):
        return self.t1 is not None

    @property
    def elapsed(self):
        return time.time() - self.t0

    @property
    def duration(self):
        return (self.t1 or time.time()) - self.t0

    @property
    def expired(self):
        """Seconds past expiration (0 while not expired, or when there's no expiration)."""
        return max(0, self.elapsed - self.expiration) if self.expiration is not None else 0

    @property
    def remain(self):
        return max(0, self.expiration - self.elapsed) if self.expiration is not None else float("inf")


@contextmanager
def timing(timer=None):
    timer = timer or Timer()
    try:
        yield timer
    finally:
        timer.stop()


def _wait_strategy(sleep):
    if isinstance(sleep, tuple):
        first, maximum = sleep
        return tenacity.wait_exponential(multiplier=first, exp_base=1.5, min=first, max=maximum)
    if callable(sleep):
        return lambda retry_state: sleep()
    return tenacity.wait_fixed(sleep)


def _keep_polling(exc):
    # a PredicateNotSatisfied carrying ``duration`` comes from a nested ``wait`` that already timed out
    return isinstance(exc, PredicateNotSatisfied) and not getattr(exc, "duration", 0)


def wait(timeout, pred=None, sleep=0.5, message=None):
    """Poll *pred* until it returns a value other than ``None``/``False``, and return that value.

    - ``timeout=None`` waits forever; ``0`` makes a single attempt.
    - *pred* may raise ``PredicateNotSatisfied`` to keep polling; on timeout that exception is re-raised.
      Any other exception propagates immediately.
    - *sleep* is seconds, a callable, or a ``(first, max)`` tuple for 1.5x exponential backoff.
    - *message* (str or callable) is used for the ``TimeoutException``; may contain ``{duration}``.
      Required with *pred*, unless ``message=False``.
    - Without *pred*, ``wait`` just sleeps for *timeout*.
    """
    if pred is None:
        time.sleep(timeout)
        return None
    if message is None:
        raise ValueError("wait(): `message` is required when `pred` is passed")

    start = time.monotonic()
    retrying = tenacity.Retrying(
        retry=tenacity.retry_if_exception(_keep_polling) | tenacity.retry_if_result(lambda ret: ret is None or ret is False),
        stop=tenacity.stop_never if timeout is None else tenacity.stop_after_delay(timeout),
        wait=_wait_strategy(sleep),
    )
    try:
        return retrying(pred)
    except tenacity.RetryError as err:
        duration = time.monotonic() - start
        last_exc = err.last_attempt.exception()
    if last_exc is not None:
        last_exc.add_params(duration=duration)
        raise last_exc
    if callable(message):
        message = message()
    raise TimeoutException(message or "Timed out after {duration:.1f} seconds", duration=duration)
