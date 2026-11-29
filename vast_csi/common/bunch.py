import json


class Bunch(dict):
    """A dict whose keys are also accessible as attributes."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(f"{self.__class__.__name__} has no attribute {name!r}") from None

    def __setattr__(self, name, value):
        self[name] = value

    def __delattr__(self, name):
        try:
            del self[name]
        except KeyError:
            raise AttributeError(f"{self.__class__.__name__} has no attribute {name!r}") from None

    def __getstate__(self):
        return dict(self)

    def __setstate__(self, state):
        self.update(state)

    def __dir__(self):
        return sorted(set(dict.__dir__(self)) | {k for k in self if isinstance(k, str) and k.isidentifier()})

    def __repr__(self):
        return f"{self.__class__.__name__}({self.render()})"

    def render(self):
        return ", ".join(sorted(f"{k}={v!r}" for k, v in self.items() if isinstance(k, str) and not k.startswith("__")))

    def copy(self, deep=False):
        return _convert(self, self.__class__) if deep else self.__class__(self)

    def to_dict(self):
        return unbunchify(self)

    def to_json(self):
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, d):
        return _convert(d, cls)

    @classmethod
    def from_json(cls, s):
        return cls.from_dict(json.loads(s))

    def without(self, *keys):
        return self.__class__((k, v) for k, v in self.items() if k not in keys)

    def but_with(self, **kw):
        return self.__class__(self, **kw)


def _convert(d, typ):
    if isinstance(d, dict):
        return typ((str(k), _convert(v, typ)) for k, v in d.items())
    if isinstance(d, (tuple, list, set)):
        return type(d)(_convert(e, typ) for e in d)
    return d


def bunchify(d=None, **kw):
    """Recursively convert dicts in *d* (and *kw*) to Bunches."""
    d = _convert(d, Bunch) if d is not None else Bunch()
    if kw:
        d.update(bunchify(kw))
    return d


def unbunchify(d):
    """Recursively convert Bunches in *d* to plain dicts."""
    return _convert(d, dict)
