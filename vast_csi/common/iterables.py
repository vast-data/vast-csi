import random
from collections.abc import Iterable


def iterable(obj):
    return isinstance(obj, Iterable) and not isinstance(obj, (str, bytes, dict))


def listify(obj):
    """Normalize *obj* into a list: scalars (incl. str/dict) are wrapped, other iterables are expanded."""
    return list(obj) if iterable(obj) else [obj]


def grouped(sequence, key=None, transform=None):
    """Group *sequence* into a dict of lists by *key*."""
    key = key or (lambda x: x)
    transform = transform or (lambda x: x)
    groups = {}
    for item in sequence:
        groups.setdefault(key(item), []).append(transform(item))
    return groups


def separate(sequence, key=None):
    """Partition *sequence* into (matching, non_matching) lists."""
    key = key or (lambda x: x)
    groups = grouped(sequence, key=lambda e: bool(key(e)))
    return groups.get(True, []), groups.get(False, [])


def shuffled(items):
    items = list(items)
    random.shuffle(items)
    return items
