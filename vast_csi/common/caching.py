import functools
import threading


class cached_property(functools.cached_property):
    """``functools.cached_property`` plus a lock.

    stdlib ``cached_property`` dropped its lock in 3.12, so two threads can
    both run the getter. easypy ``cached_property`` locks by default.
    """

    def __init__(self, func):
        super().__init__(func)
        self._compute_lock = threading.RLock()

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        try:
            return instance.__dict__[self.attrname]
        except KeyError:
            pass
        with self._compute_lock:
            return super().__get__(instance, owner)


def locking_cache(func):
    """Unbounded memoization keyed by call arguments; concurrent calls with the same key compute once."""
    cache = {}
    key_locks = {}
    lock = threading.Lock()

    @functools.wraps(func)
    def inner(*args, **kwargs):
        key = (args, tuple(sorted(kwargs.items())))
        try:
            return cache[key]
        except KeyError:
            pass
        with lock:
            key_lock = key_locks.setdefault(key, threading.Lock())
        with key_lock:
            if key not in cache:
                cache[key] = func(*args, **kwargs)
            return cache[key]

    def cache_clear():
        with lock:
            cache.clear()
            key_locks.clear()

    inner.cache_clear = cache_clear
    return inner
