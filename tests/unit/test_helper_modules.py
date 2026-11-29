import pickle
import threading
import time

import pytest

from vast_csi.common.bunch import Bunch, bunchify, unbunchify
from vast_csi.common.caching import cached_property, locking_cache
from vast_csi.common.iterables import listify, separate
from vast_csi.configuration import Config, Mode
from vast_csi.common.exceptions import PredicateNotSatisfied, TimeoutException
from vast_csi.exceptions import TaskFailed
from vast_csi.common.resilience import kwargs_resilient, resilient
from vast_csi.common.semver import SemVer
from vast_csi.common.timing import Timer, wait


def test_bunch_attribute_access_and_round_trip():
    b = bunchify({"a": {"b": [{"c": 1}]}})
    assert b.a.b[0].c == 1
    assert type(unbunchify(b)["a"]) is dict
    assert pickle.loads(pickle.dumps(b)) == b
    assert not hasattr(b, "missing")
    assert Bunch.from_json('{"x": {"y": 2}}').x.y == 2


def test_listify_and_separate():
    assert listify("ab") == ["ab"]
    assert listify({"a": 1}) == [{"a": 1}]
    assert listify((1, 2)) == [1, 2]
    assert separate(range(5), key=lambda n: n > 2) == ([3, 4], [0, 1, 2])


def test_semver_fuzzy_ordering():
    assert SemVer.loads_fuzzy("5.3.0-sp10") > SemVer.loads_fuzzy("5.2.9-1")
    assert SemVer.loads_fuzzy("4.6.0-1.1").dumps() == "4.6.0.1-1"


def test_mode_parsing(monkeypatch):
    monkeypatch.setenv("X_CSI_MODE", "controller")
    assert Config().mode is Mode.CONTROLLER
    assert str(Mode.NODE) == "node"


def test_wait_returns_first_truthy_value_and_retries_predicate_not_satisfied():
    calls = []

    def pred():
        calls.append(1)
        if len(calls) < 3:
            raise PredicateNotSatisfied("not yet")
        return "done"

    assert wait(1, pred, sleep=0.001, message=False) == "done"
    assert len(calls) == 3


def test_wait_timeout_raises_timeout_or_last_predicate_exception():
    with pytest.raises(TimeoutException, match="gave up"):
        wait(0.02, lambda: False, sleep=0.005, message="gave up")

    def failing():
        raise TaskFailed(task=1, name="t", id=1, reason="r")

    with pytest.raises(TaskFailed):
        wait(0.02, failing, sleep=0.005, message=False)


def test_wait_accepts_zero_and_empty_results():
    assert wait(1, lambda: 0, sleep=0.01, message=False) == 0
    assert wait(1, lambda: [], sleep=0.01, message=False) == []


def test_wait_requires_message_with_predicate():
    with pytest.raises(ValueError):
        wait(1, lambda: True)


def test_timer_negative_start_is_expired():
    assert Timer(now=-1, expiration=3600).expired
    assert not Timer(expiration=3600).expired


def test_resilient_returns_default():
    @resilient(default=7, acceptable=ValueError)
    def boom():
        raise ValueError()

    assert boom() == 7


def test_kwargs_resilient_drops_unknown_kwargs():
    assert kwargs_resilient(lambda a, b=None: (a, b))(a=1, extra=2) == (1, None)


def test_locking_cache_computes_once_per_key_concurrently():
    calls = []

    @locking_cache
    def slow(key):
        calls.append(key)
        time.sleep(0.05)
        return object()

    results = []
    threads = [threading.Thread(target=lambda: results.append(slow("k"))) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == ["k"] and len(set(map(id, results))) == 1
    slow.cache_clear()
    slow("k")
    assert calls == ["k", "k"]


def test_cached_property_computes_once_concurrently():
    calls = []

    class Thing:
        @cached_property
        def value(self):
            calls.append(1)
            time.sleep(0.05)
            return 42

    thing = Thing()
    threads = [threading.Thread(target=lambda: thing.value) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert thing.value == 42 and len(calls) == 1
