import re
from collections import namedtuple

_FUZZY_RE = re.compile(r"((?:\d+[.-])+)(.*)")


class SemVer(namedtuple("SemVer", "major minor patch build tag")):
    """MAJOR.MINOR[.PATCH[.BUILD]][-TAG] version, ordered by numeric parts then tag."""

    @classmethod
    def loads(cls, string, *, separator=".", tag_separator="-"):
        string, _, tag = string.partition(tag_separator)
        return cls(*string.split(separator), tag=tag)

    @classmethod
    def loads_fuzzy(cls, string):
        """Parse loosely formatted VMS versions such as ``5.3.0-sp10-123``.

        The trailing component (after the last ``.`` or ``-``) becomes the tag.
        """
        string, tag = _FUZZY_RE.fullmatch(string).groups()
        return cls(*filter(None, re.split("[-.]", string)), tag=tag)

    def __new__(cls, major=0, minor=0, patch=None, build=None, *, tag=None):
        return super().__new__(
            cls,
            major=int(major),
            minor=int(minor),
            patch=int(patch) if patch is not None else None,
            build=int(build) if build is not None else None,
            tag="" if tag is None else str(tag),
        )

    def _key(self):
        return (self.major, self.minor, self.patch or 0, self.build or 0), self.tag

    def __eq__(self, other):
        return isinstance(other, SemVer) and self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __lt__(self, other):
        return self._key() < other._key()

    def __gt__(self, other):
        return self._key() > other._key()

    def __le__(self, other):
        return not self > other

    def __ge__(self, other):
        return not self < other

    def __str__(self):
        return self.dumps()

    def __repr__(self):
        return f"<{self.__class__.__name__} {self}>"

    def dumps(self, *, separator=".", tag_separator="-"):
        text = f"{self.major}{separator}{self.minor}"
        if self.patch is not None:
            text += f"{separator}{self.patch}"
        if self.build:
            text += f"{separator}{self.build}"
        if self.tag:
            text += f"{tag_separator}{self.tag}"
        return text
