"""Provider version constraints, read the way OpenTofu reads ``required_providers``.

OpenTofu checks a constraint string twice. HashiCorp's go-version must accept its
syntax; apparentlymart/go-versions then parses it again, and only go-versions decides
which versions match. Both checks run here, so a string is valid exactly when
OpenTofu would accept it, and it matches the versions OpenTofu would install.

go-versions differs from SemVer in two places that matter here:

- A pre-release matches only when some ``=`` constraint names it exactly and the
  other constraints admit it. ``>= 1.0.0-beta`` never matches ``1.0.0-beta``.
- Pre-release identifiers order by part count first: ``1.0.0-beta`` sorts before
  ``1.0.0-alpha.1``.
"""

import re
from dataclasses import dataclass
from enum import Enum, auto
from typing import override

# Go's unicode.IsSpace for ASCII, which strings.TrimSpace and Ragel's ``space`` use.
_GO_SPACE = " \t\n\v\f\r"
# Go's regexp ``\s``, which lacks ``\v``.
_RE_SPACE = r"[\t\n\f\r ]"
# go-version's VersionRegexpRaw.
_GATE_VERSION = (
    r"v?(?P<numbers>[0-9]+(?:\.[0-9]+)*)"
    r"(?:-[0-9]+[0-9A-Za-z\-~]*(?:\.[0-9A-Za-z\-~]+)*"
    r"|-?[A-Za-z\-~]+[0-9A-Za-z\-~]*(?:\.[0-9A-Za-z\-~]+)*)?"
    r"(?:\+[0-9A-Za-z\-~]+(?:\.[0-9A-Za-z\-~]+)*)?"
)
_GATE_PIECE = re.compile(
    rf"{_RE_SPACE}*(?:<=|>=|!=|~>|<|>|=|){_RE_SPACE}*{_GATE_VERSION}{_RE_SPACE}*"
)
_INT64_MAX = 2**63 - 1
_UINT64_MAX = 2**64 - 1
_NUMBER_NAMES = ("major", "minor", "patch")


class ConstraintError(ValueError):
    """A constraint string OpenTofu would refuse, with the reason OpenTofu gives."""


@dataclass(frozen=True, slots=True, order=False)
class Version:
    """A version as go-versions holds it. Missing minor and patch numbers are zero."""

    major: int
    minor: int
    patch: int
    prerelease: str = ""
    metadata: str = ""

    @override
    def __str__(self) -> str:
        text = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            text += f"-{self.prerelease}"
        if self.metadata:
            text += f"+{self.metadata}"
        return text

    def same(self, other: "Version") -> bool:
        """Equal precedence: everything but build metadata matches."""
        return (self.major, self.minor, self.patch, self.prerelease) == (
            other.major,
            other.minor,
            other.patch,
            other.prerelease,
        )

    def less_than(self, other: "Version") -> bool:
        """go-versions' ``LessThan``; build metadata never affects order."""
        mine = (self.major, self.minor, self.patch)
        theirs = (other.major, other.minor, other.patch)
        if mine != theirs:
            return mine < theirs
        if self.prerelease == other.prerelease:
            return False
        if not self.prerelease:
            return False
        if not other.prerelease:
            return True
        return _prerelease_less(self.prerelease, other.prerelease)

    def greater_than(self, other: "Version") -> bool:
        """go-versions' ``GreaterThan``."""
        return not self.same(other) and other.less_than(self)


# go-versions' "unspecified" version, which no constraint matches.
_UNSPECIFIED = Version(0, 0, 0)


class _Op(Enum):
    EQUAL = auto()
    NOT_EQUAL = auto()
    GREATER = auto()
    GREATER_OR_EQUAL = auto()
    LESS = auto()
    LESS_OR_EQUAL = auto()
    PESSIMISTIC_MINOR = auto()  # ~> X or ~> X.Y
    PESSIMISTIC_PATCH = auto()  # ~> X.Y.Z


_OPERATORS = {
    "": _Op.EQUAL,
    "=": _Op.EQUAL,
    "!=": _Op.NOT_EQUAL,
    ">": _Op.GREATER,
    ">=": _Op.GREATER_OR_EQUAL,
    "<": _Op.LESS,
    "<=": _Op.LESS_OR_EQUAL,
}


@dataclass(frozen=True, slots=True)
class _Selection:
    op: _Op
    # Missing numbers are zero; metadata is kept only for = and !=.
    boundary: Version

    def admits(self, version: Version) -> bool:
        """Whether ``version`` is in this selection's set, pre-releases included."""
        b = self.boundary
        match self.op:
            case _Op.EQUAL:
                return version == b
            case _Op.NOT_EQUAL:
                return version != b
            case _Op.GREATER:
                return version.greater_than(b)
            case _Op.GREATER_OR_EQUAL:
                return not version.less_than(b)
            case _Op.LESS:
                return version.less_than(b)
            case _Op.LESS_OR_EQUAL:
                return not version.greater_than(b)
            case _Op.PESSIMISTIC_MINOR:
                return not version.less_than(b) and version.less_than(Version(b.major + 1, 0, 0))
            case _Op.PESSIMISTIC_PATCH:
                upper = Version(b.major, b.minor + 1, 0)
                return not version.less_than(b) and version.less_than(upper)


@dataclass(frozen=True, slots=True)
class Constraints:
    """A comma-separated list of constraints, all of which a version must meet."""

    text: str
    selections: tuple[_Selection, ...]

    def allows(self, version: Version) -> bool:
        """Whether OpenTofu would install ``version`` under these constraints.

        A pre-release qualifies only when an ``=`` constraint names it exactly.
        """
        if not self.covers(version):
            return False
        if not version.prerelease:
            return True
        return any(s.op is _Op.EQUAL and s.boundary == version for s in self.selections)

    def covers(self, version: Version) -> bool:
        """Whether ``version`` lies in the constraints' range, pre-releases included.

        0.0.0 never does, as in OpenTofu.
        """
        return version != _UNSPECIFIED and self.spans(version)

    def spans(self, version: Version) -> bool:
        """Whether ``version`` lies in the constraints' range, 0.0.0 and pre-releases included.

        Excludes use this, so that they fail closed.
        """
        return all(s.admits(version) for s in self.selections)


@dataclass(slots=True)
class _Raw:
    op: str = ""
    sep: str = ""
    numbers: tuple[str, ...] = ()
    prerelease: str = ""
    metadata: str = ""


def parse_constraints(text: str) -> Constraints:
    """Parse ``text`` as OpenTofu parses a provider ``version`` argument.

    Raises ``ConstraintError`` with OpenTofu's wording when OpenTofu would refuse it.
    """
    _check_syntax(text)
    selections: list[_Selection] = []
    remain = text.strip(_GO_SPACE)
    while remain:
        raw, rest = _scan(remain)
        consumed = remain[: len(remain) - len(rest)]
        try:
            selections.append(_selection(raw))
        except ConstraintError as exc:
            raise _incorrect(f"invalid specification {_quote(consumed)}: {exc}") from None
        remain = rest.strip(_GO_SPACE)
        if remain:
            if remain.startswith("v"):
                raise _incorrect('a "v" prefix should not be used when specifying versions')
            if not remain.startswith(","):
                raise _incorrect(f"missing comma after {_quote(consumed)}")
            remain = remain[1:].strip(_GO_SPACE)
    return Constraints(text=text.strip(_GO_SPACE), selections=tuple(selections))


def parse_version(text: str) -> Version | None:
    """``text`` as go-versions reads an exact version, or None if it can't.

    Missing minor and patch numbers become zero. OpenTofu skips versions it can't
    read when they come from a mirror.
    """
    raw, rest = _scan(text)
    if raw.op or raw.sep or rest or not 1 <= len(raw.numbers) <= 3:
        return None
    if not all(n.isascii() and n.isdigit() for n in raw.numbers):
        return None
    major, minor, patch = _padded(raw.numbers)
    if max(major, minor, patch) > _UINT64_MAX:
        return None
    return Version(major, minor, patch, prerelease=raw.prerelease, metadata=raw.metadata)


def _check_syntax(text: str) -> None:
    """go-version's check, which OpenTofu runs first and reports in its own words."""
    for piece in text.split(","):
        match = _GATE_PIECE.fullmatch(piece)
        if match is None or any(int(n) > _INT64_MAX for n in match.group("numbers").split(".")):
            raise ConstraintError("This string does not use correct version constraint syntax.")


def _selection(raw: _Raw) -> _Selection:
    """go-versions' ``parseRubyStyle`` after scanning."""
    if raw.op == "~>":
        op = _Op.PESSIMISTIC_PATCH if len(raw.numbers) == 3 else _Op.PESSIMISTIC_MINOR
    elif raw.op in _OPERATORS:
        op = _OPERATORS[raw.op]
    elif raw.op == "=<":
        raise ConstraintError(f'invalid constraint operator {_quote(raw.op)}; did you mean "<="?')
    elif raw.op == "=>":
        raise ConstraintError(f'invalid constraint operator {_quote(raw.op)}; did you mean ">="?')
    else:
        raise ConstraintError(f"invalid constraint operator {_quote(raw.op)}")

    if raw.sep and not (raw.sep == " " and raw.op):
        if "v" in raw.sep:
            raise ConstraintError('a "v" prefix should not be used when specifying versions')
        if not raw.op:
            raise ConstraintError("extraneous spaces at start of specification")
        raise ConstraintError(f"only one space is expected after the operator {_quote(raw.op)}")

    if len(raw.numbers) > 3:
        raise ConstraintError(
            "too many numbered portions; only three are allowed (major, minor, patch)"
        )
    for name, number in zip(_NUMBER_NAMES, raw.numbers, strict=False):
        if number in {"*", "x", "X"}:
            raise ConstraintError(
                f"can't use wildcard for {name} number; omit segments that should be unconstrained"
            )

    major, minor, patch = _padded(raw.numbers)
    metadata = raw.metadata if op in {_Op.EQUAL, _Op.NOT_EQUAL} else ""
    return _Selection(
        op, Version(major, minor, patch, prerelease=raw.prerelease, metadata=metadata)
    )


def _padded(numbers: tuple[str, ...]) -> tuple[int, int, int]:
    """Up to three numbers, with missing ones as zero."""
    major, minor, patch = (int(n) for n in (*numbers, "0", "0", "0")[:3])
    return major, minor, patch


def _scan(data: str) -> tuple[_Raw, str]:
    """go-versions' Ragel scanner: one constraint from the front of ``data``.

    Returns the parts and the unscanned rest, which starts where scanning stopped.
    """
    raw = _Raw()
    end = len(data)
    i = 0
    while i < end and not (data[i] in _GO_SPACE or _ascii_alnum(data[i]) or data[i] in ".*"):
        i += 1
    raw.op = data[:i]
    start = i
    while i < end and (data[i] in _GO_SPACE or data[i] == "v"):
        i += 1
    raw.sep = data[start:i]
    numbers: list[str] = []
    while True:
        start = i
        if i < end and _ascii_digit(data[i]):
            while i < end and _ascii_digit(data[i]):
                i += 1
        elif i < end and data[i] in "*xX":
            i += 1
        else:
            break  # A dot with no number after it stays consumed, as in Ragel.
        numbers.append(data[start:i])
        if i < end and data[i] == ".":
            i += 1
            continue
        break
    raw.numbers = tuple(numbers)
    if not numbers or (i > 0 and data[i - 1] == "."):
        return raw, data[i:]
    for marker in "-+":
        if i < end and data[i] == marker:
            i += 1
            start = i
            while i < end and (_ascii_alnum(data[i]) or data[i] in ".-"):
                i += 1
            if marker == "-":
                raw.prerelease = data[start:i]
            else:
                raw.metadata = data[start:i]
            if start == i:
                break
    return raw, data[i:]


def _prerelease_less(first: str, second: str) -> bool:
    """go-versions' ``VersionExtra.LessThan``: fewer dot parts sorts first, whatever they hold."""
    while True:
        d1 = first.find(".")
        d2 = second.find(".")
        if d1 == -1 and d2 != -1:
            return True
        if d2 == -1 and d1 != -1:
            return False
        if d1 == -1:
            return _identifier_less(first, second)
        if first[:d1] != second[:d2]:
            return _identifier_less(first[:d1], second[:d2])
        first, second = first[d1 + 1 :], second[d2 + 1 :]


def _identifier_less(first: str, second: str) -> bool:
    """Numbers before words; numbers by length, then bytes, so ``01`` follows ``1``."""
    first_numeric = all(_ascii_digit(c) for c in first)
    second_numeric = all(_ascii_digit(c) for c in second)
    if first_numeric != second_numeric:
        return first_numeric
    if first_numeric and len(first) != len(second):
        return len(first) < len(second)
    return first.encode() < second.encode()


def _ascii_digit(char: str) -> bool:
    return "0" <= char <= "9"


def _ascii_alnum(char: str) -> bool:
    return _ascii_digit(char) or "a" <= char <= "z" or "A" <= char <= "Z"


def _quote(text: str) -> str:
    """Go's ``%q``, as OpenTofu's messages quote the input."""
    return '"' + "".join(_GO_ESCAPES.get(c) or _go_escape(c) for c in text) + '"'


_GO_ESCAPES = {
    "\a": r"\a",
    "\b": r"\b",
    "\f": r"\f",
    "\n": r"\n",
    "\r": r"\r",
    "\t": r"\t",
    "\v": r"\v",
    "\\": "\\\\",
    '"': '\\"',
}


def _go_escape(char: str) -> str:
    if char.isprintable():
        return char
    code = ord(char)
    if code < 0x80:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


def _incorrect(reason: str) -> ConstraintError:
    return ConstraintError(f"Incorrect version constraint syntax: {reason}.")
