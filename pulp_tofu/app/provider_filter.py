"""A remote's ``includes`` and ``excludes``: which providers and versions it may fetch.

Each entry is a case-sensitive ``hostname/namespace/type`` glob, optionally followed by
whitespace and OpenTofu version constraints, for example
``registry.opentofu.org/hashicorp/aws ~> 6.0``.

- An include admits the providers its glob matches. With constraints, it admits only
  the versions OpenTofu would install under them, so a pre-release needs an exact ``=``.
- An exclude without constraints removes the providers its glob matches. With
  constraints, it removes the versions in their range, pre-releases included, so
  ``>= 7.0`` also removes ``7.1.0-beta1``.
- Excludes win over includes. Empty ``includes`` admits every provider.
"""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Self

from .constraints import ConstraintError, Constraints, parse_constraints, parse_version
from .protocol import ProviderAddress

log = logging.getLogger(__name__)

_SEPARATOR = re.compile(r"[\t\n\v\f\r ]+")
_CONSTRAINT_CHARACTERS = frozenset("<>=~,")


@dataclass(frozen=True, slots=True)
class FilterEntry:
    """One ``includes`` or ``excludes`` entry."""

    pattern: str
    constraints: Constraints | None

    def matches(self, address: ProviderAddress) -> bool:
        return fnmatchcase(str(address), self.pattern)


def parse_entry(text: str) -> FilterEntry:
    """Split ``text`` at its first whitespace into a glob and constraints.

    Raises ``ConstraintError`` if the constraints are ones OpenTofu would refuse.
    """
    pattern, *rest = _SEPARATOR.split(text.strip(), maxsplit=1)
    if not pattern:
        raise ConstraintError("An entry needs a hostname/namespace/type pattern.")
    # Otherwise "aws>=6.0", or a non-breaking space before the constraints, would leave
    # a pattern that matches nothing: an exclude that silently removes nothing.
    if any(c.isspace() or c in _CONSTRAINT_CHARACTERS for c in pattern):
        raise ConstraintError(
            f"The pattern {pattern!r} contains a space or an operator; separate the "
            "version constraints from the pattern with an ASCII space."
        )
    return FilterEntry(pattern=pattern, constraints=parse_constraints(rest[0]) if rest else None)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderFilter:
    """Parsed ``includes`` and ``excludes``."""

    includes: tuple[FilterEntry, ...]
    excludes: tuple[FilterEntry, ...]
    # Some include was given, even if none parsed: then nothing is admitted by default.
    restricted: bool

    @classmethod
    def from_entries(cls, includes: Sequence[str], excludes: Sequence[str]) -> Self:
        """Parse stored entries, failing closed on any that no longer parse.

        An include that doesn't parse admits nothing; an exclude that doesn't parse
        removes its whole provider.
        """
        parsed_includes: list[FilterEntry] = []
        for text in includes:
            try:
                parsed_includes.append(parse_entry(text))
            except ConstraintError as exc:
                log.warning("Ignoring include %r: %s", text, exc)
        parsed_excludes: list[FilterEntry] = []
        for text in excludes:
            try:
                parsed_excludes.append(parse_entry(text))
            except ConstraintError as exc:
                log.warning("Excluding every version for %r: %s", text, exc)
                pattern = _SEPARATOR.split(text.strip(), maxsplit=1)[0]
                if pattern:
                    parsed_excludes.append(FilterEntry(pattern=pattern, constraints=None))
        return cls(
            includes=tuple(parsed_includes),
            excludes=tuple(parsed_excludes),
            restricted=bool(includes),
        )

    def admits(self, address: ProviderAddress) -> bool:
        """Whether some version of the provider at ``address`` may be fetched."""
        if self.restricted and not any(e.matches(address) for e in self.includes):
            return False
        return not any(e.constraints is None and e.matches(address) for e in self.excludes)

    def admits_version(self, address: ProviderAddress, version: str) -> bool:
        """Whether ``version`` of the provider at ``address`` may be fetched.

        A version OpenTofu can't parse is admitted only where no constraint applies.
        """
        if not self.admits(address):
            return False
        includes = [e.constraints for e in self.includes if e.matches(address)]
        excludes = [e.constraints for e in self.excludes if e.matches(address)]
        if not excludes and (not self.restricted or None in includes):
            return True
        parsed = parse_version(version)
        if parsed is None:
            return False
        if self.restricted and not any(c is None or c.allows(parsed) for c in includes):
            return False
        return not any(c is not None and c.spans(parsed) for c in excludes)
