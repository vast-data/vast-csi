class VastCsiException(Exception):
    """Exception whose keyword params become attributes and are rendered under the message.

    Subclasses may define ``template``; it is formatted with the params to produce the message.
    """

    template = None

    def __init__(self, message="", *args, **params):
        if self.template is not None:
            args = (message, *args) if message else args
            message = self.template
        if args or params:
            message = message.format(*args, **params)
        super().__init__(message)
        self.message = message
        self._params = {}
        self.add_params(**params)

    def add_params(self, **params):
        for key, value in params.items():
            setattr(self, key, value)
        self._params.update(params)

    def __reduce__(self):
        return (self.__class__.__new__, (self.__class__,), (self.message, self._params))

    def __setstate__(self, state):
        self.message, params = state
        Exception.__init__(self, self.message)
        self._params = {}
        self.add_params(**params)

    def __repr__(self):
        params = ", ".join(sorted(f"{k}={v!r}" for k, v in self._params.items()))
        return f"{self.__class__.__name__}({self.message!r}{', ' if params else ''}{params})"

    def __str__(self):
        return self.render()

    def render(self, params=True, **_):
        text = self.message
        if params:
            for key in sorted(self._params):
                value = self._params[key]
                text += f"\n    {key} = {value if isinstance(value, str) else repr(value)}"
        return text


class TimeoutException(VastCsiException, TimeoutError):
    pass


class PredicateNotSatisfied(TimeoutException):
    """Raise from a ``wait`` predicate to keep polling; re-raised (instead of ``TimeoutException``) on timeout."""
