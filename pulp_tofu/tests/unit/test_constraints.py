"""Vectors from go-versions' and go-version's tests, and from OpenTofu's parse pipeline."""

from collections.abc import Sequence

import pytest

from pulp_tofu.app.constraints import (
    ConstraintError,
    Version,
    parse_constraints,
    parse_version,
)

SYNTAX = "This string does not use correct version constraint syntax."

PROBE = (
    "0.9.0 1.0.0-beta 1.0.0 1.0.0+meta 1.0.1 1.1.0 1.2.0 1.2.3-rc.1 1.2.3 1.2.4 1.3.0 "
    "2.0.0-alpha 2.0.0 2.1.0 6.0.0 6.0.1 6.21.0 6.99.9 7.0.0-beta1 7.0.0"
).split()
RELEASES_BELOW_2 = "0.9.0 1.0.0 1.0.0+meta 1.0.1 1.1.0 1.2.0 1.2.3 1.2.4 1.3.0"


def _matches(constraint: str, versions: Sequence[str] = PROBE) -> str:
    parsed = parse_constraints(constraint)
    allowed: list[str] = []
    for text in versions:
        version = parse_version(text)
        assert version is not None, text
        if parsed.allows(version):
            allowed.append(text)
    return " ".join(allowed)


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        ("~> 6.0", "6.0.0 6.0.1 6.21.0 6.99.9"),
        ("~> 6", "6.0.0 6.0.1 6.21.0 6.99.9"),
        ("~>6.0", "6.0.0 6.0.1 6.21.0 6.99.9"),
        (" ~> 6.0 ", "6.0.0 6.0.1 6.21.0 6.99.9"),
        ("~> 6.0.1", "6.0.1"),
        ("~> 1.2.3-rc.1", "1.2.3 1.2.4"),
        ("~> 1.2-rc.1", "1.2.0 1.2.3 1.2.4 1.3.0"),
        ("~> 7.0.0-beta1", "7.0.0"),
        (
            ">= 1",
            "1.0.0 1.0.0+meta 1.0.1 1.1.0 1.2.0 1.2.3 1.2.4 1.3.0 2.0.0 2.1.0 "
            "6.0.0 6.0.1 6.21.0 6.99.9 7.0.0",
        ),
        ("> 1", "1.0.1 1.1.0 1.2.0 1.2.3 1.2.4 1.3.0 2.0.0 2.1.0 6.0.0 6.0.1 6.21.0 6.99.9 7.0.0"),
        (
            "> 1.0",
            "1.0.1 1.1.0 1.2.0 1.2.3 1.2.4 1.3.0 2.0.0 2.1.0 6.0.0 6.0.1 6.21.0 6.99.9 7.0.0",
        ),
        ("<= 1.2", "0.9.0 1.0.0 1.0.0+meta 1.0.1 1.1.0 1.2.0"),
        ("< 2", RELEASES_BELOW_2),
        (">= 0.9, < 2", RELEASES_BELOW_2),
        ("1", "1.0.0"),
        ("1.2", "1.2.0"),
        ("= 6.21.0", "6.21.0"),
        ("6.21.0", "6.21.0"),
        ("=6.21.0", "6.21.0"),
        ("01.0.0", "1.0.0"),
        (
            "!= 1.0.0",
            "0.9.0 1.0.0+meta 1.0.1 1.1.0 1.2.0 1.2.3 1.2.4 1.3.0 2.0.0 2.1.0 "
            "6.0.0 6.0.1 6.21.0 6.99.9 7.0.0",
        ),
        (
            "!= 1.0.0-beta",
            "0.9.0 1.0.0 1.0.0+meta 1.0.1 1.1.0 1.2.0 1.2.3 1.2.4 1.3.0 2.0.0 "
            "2.1.0 6.0.0 6.0.1 6.21.0 6.99.9 7.0.0",
        ),
        (">= 1.0.0-beta, < 1.1", "1.0.0 1.0.0+meta 1.0.1"),
        ("1.0.0-beta", "1.0.0-beta"),
        ("1.0.0-beta, >= 0.1", "1.0.0-beta"),
        (">= 1.0.0-beta, 1.0.0-beta", "1.0.0-beta"),
        ("2.0.0-alpha, < 2.0.0", "2.0.0-alpha"),
        ("1.0.0-beta, != 1.0.0-beta", ""),
        ("= 1.0.0-beta, = 1.0.0-rc", ""),
        ("1.0.0, 2.0.0", ""),
        ("1.0.0, != 1.0.0", ""),
        ("1.0.0+meta", "1.0.0+meta"),
        (">= 1.0.0+meta, < 1.0.1", "1.0.0 1.0.0+meta"),
    ],
)
def test_constraints_match_what_opentofu_installs(constraint: str, expected: str) -> None:
    assert _matches(constraint) == expected


@pytest.mark.parametrize(
    ("constraint", "versions", "expected"),
    [
        ("> 1.0.0-beta", "1.0.0-beta 1.0.0-rc 1.0.0", "1.0.0"),
        ("~> 1.0.0-beta", "1.0.0-beta 1.0.0-rc 1.0.0 1.0.5 1.1.0", "1.0.0 1.0.5"),
        (">= 1.0 , < 2", "1.0.0 1.5.0 2.0.0", "1.0.0 1.5.0"),
        ("1.0.0-beta, > 1.0.0-alpha.1", "1.0.0-beta 1.0.0-alpha.1 1.0.0", ""),
        ("1.0.0-beta", "1.0.0-beta+build1", ""),
        ("1.0.0-beta+build1", "1.0.0-beta 1.0.0-beta+build1", "1.0.0-beta+build1"),
        ("= 1.0.0", "1.0.0+meta", ""),
        ("~> 0.1", "0.1.0 0.1.9 0.2.0 0.9.0 1.0.0", "0.1.0 0.1.9 0.2.0 0.9.0"),
        ("~> 0", "0.0.1 0.1.0 0.9.9 1.0.0", "0.0.1 0.1.0 0.9.9"),
        ("~> 0.0.1", "0.0.1 0.0.5 0.1.0", "0.0.1 0.0.5"),
        (">= 0.0.0", "0.0.0 0.0.1", "0.0.1"),
        ("< 1.0.0", "0.0.0 0.9.0 1.0.0-rc1", "0.9.0"),
        (">= 1, 1.0.0", "1.0.0 1.0.1", "1.0.0"),
        ("~> 1.2.3", "1.2.2 1.2.3 1.2.9 1.3.0", "1.2.3 1.2.9"),
        ("~> 1.2", "1.1.9 1.2.0 1.9.0 2.0.0", "1.2.0 1.9.0"),
        (">= 1, < 2", "0.9.0 1.0.0 1.9.9 2.0.0", "1.0.0 1.9.9"),
    ],
)
def test_constraints_match_go_versions_vectors(
    constraint: str, versions: str, expected: str
) -> None:
    assert _matches(constraint, versions.split()) == expected


@pytest.mark.parametrize(
    ("constraint", "message"),
    [
        ("", SYNTAX),
        (">= 1.0,", SYNTAX),
        (", , ", SYNTAX),
        ("^1.0", SYNTAX),
        ("~1.0", SYNTAX),
        ("=> 1.0", SYNTAX),
        ("=< 1.0", SYNTAX),
        ("== 1.0", SYNTAX),
        ("1.*", SYNTAX),
        ("1.x", SYNTAX),
        ("1.0 || 2.0", SYNTAX),
        ("1.0.0 - 2.0.0", SYNTAX),
        (">= 1.0 < 2", SYNTAX),
        ("1.0.0-beta..1", SYNTAX),
        ("garbage", SYNTAX),
        ("99999999999999999999", SYNTAX),
        ("1.0.0+a_b", SYNTAX),
        (
            "~> v6.0",
            'Incorrect version constraint syntax: invalid specification "~> v6.0": '
            'a "v" prefix should not be used when specifying versions.',
        ),
        (
            "v6.0.0",
            'Incorrect version constraint syntax: invalid specification "v6.0.0": '
            'a "v" prefix should not be used when specifying versions.',
        ),
        (
            ">= 1.0, < v2.0",
            'Incorrect version constraint syntax: invalid specification "< v2.0": '
            'a "v" prefix should not be used when specifying versions.',
        ),
        (
            ">=  1.0",
            'Incorrect version constraint syntax: invalid specification ">=  1.0": '
            'only one space is expected after the operator ">=".',
        ),
        (
            ">=\t1.0",
            r'Incorrect version constraint syntax: invalid specification ">=\t1.0": '
            'only one space is expected after the operator ">=".',
        ),
        (
            "6.0.0.1",
            'Incorrect version constraint syntax: invalid specification "6.0.0.1": '
            "too many numbered portions; only three are allowed (major, minor, patch).",
        ),
        ("1.0beta", 'Incorrect version constraint syntax: missing comma after "1.0".'),
        (
            "1.0.0-beta~1",
            'Incorrect version constraint syntax: missing comma after "1.0.0-beta".',
        ),
    ],
)
def test_constraints_opentofu_refuses_fail_with_its_reason(constraint: str, message: str) -> None:
    with pytest.raises(ConstraintError) as raised:
        parse_constraints(constraint)
    assert str(raised.value) == message


@pytest.mark.parametrize(
    ("lower", "higher"),
    [
        ("1.0.0-beta", "1.0.0-alpha.1"),
        ("1.0.0-rc", "1.0.0-beta.2"),
        ("1.0.0-alpha.1", "1.0.0-alpha.beta"),
        ("1.0.0-beta", "1.0.0-alpha.beta"),
        ("1.0.0-beta.2", "1.0.0-beta.11"),
        ("1.0.0-2", "1.0.0-10"),
        ("1.0.0-1", "1.0.0-01"),
        ("1.0.0-beta", "1.0.0"),
        ("1.0.0-alpha", "1.0.0-alpha.1"),
        ("1.9.9", "1.10.0"),
    ],
)
def test_versions_order_as_go_versions_orders_them(lower: str, higher: str) -> None:
    a, b = parse_version(lower), parse_version(higher)
    assert a is not None and b is not None
    assert (a.less_than(b), b.less_than(a), b.greater_than(a), a.greater_than(b)) == (
        True,
        False,
        True,
        False,
    )


def test_build_metadata_never_orders_versions() -> None:
    a, b = parse_version("1.0.0+a"), parse_version("1.0.0+b")
    assert a is not None and b is not None
    assert (a.less_than(b), b.less_than(a), a.greater_than(b)) == (False, False, False)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", Version(1, 0, 0)),
        ("1.2", Version(1, 2, 0)),
        ("01.02.03", Version(1, 2, 3)),
        ("1.0.0-01", Version(1, 0, 0, prerelease="01")),
        ("1.0.0-beta..1", Version(1, 0, 0, prerelease="beta..1")),
        ("1.0.0-rc.1+build.5", Version(1, 0, 0, prerelease="rc.1", metadata="build.5")),
        ("v1.0.0", None),
        ("1.0.0.0", None),
        ("=1.0.0", None),
        (">1.0.0", None),
        (" 1.0.0", None),
        ("1.0.0 ", None),
        ("garbage", None),
        ("1.0.0+a_b", None),
        ("1.*.*", None),
        ("", None),
    ],
)
def test_versions_parse_as_opentofu_reads_mirror_listings(
    text: str, expected: Version | None
) -> None:
    assert parse_version(text) == expected


def test_prereleases_fall_inside_a_range_without_being_allowed() -> None:
    constraints = parse_constraints(">= 7.0")
    beta = parse_version("7.1.0-beta1")
    assert beta is not None
    assert (constraints.covers(beta), constraints.allows(beta)) == (True, False)
    before = parse_version("7.0.0-beta1")
    assert before is not None
    assert not constraints.covers(before)
