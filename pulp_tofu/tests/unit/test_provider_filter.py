import pytest

from pulp_tofu.app.constraints import ConstraintError
from pulp_tofu.app.protocol import ProviderAddress
from pulp_tofu.app.provider_filter import ProviderFilter, UnlistedProvidersError, parse_entry

AWS = ProviderAddress(hostname="registry.opentofu.org", namespace="hashicorp", type="aws")


@pytest.mark.parametrize(
    ("includes", "excludes", "allowed"),
    [
        ([], [], True),
        (["registry.opentofu.org/hashicorp/*"], [], True),
        (["registry.opentofu.org/other/*"], [], False),
        ([], ["*/hashicorp/aws"], False),
        (["registry.opentofu.org/*/*"], ["*/*/aws"], False),
        (["registry.opentofu.org/hashicorp/aws ~> 6.0"], [], True),
        ([], ["registry.opentofu.org/hashicorp/aws >= 7"], True),
        (["Registry.opentofu.org/hashicorp/aws"], [], False),
    ],
)
def test_providers_are_admitted_by_glob(
    includes: list[str], excludes: list[str], allowed: bool
) -> None:
    assert ProviderFilter.from_entries(includes, excludes).admits(AWS) is allowed


@pytest.mark.parametrize(
    ("includes", "excludes", "admitted"),
    [
        ([], [], "5.9.0 6.0.0 6.21.0 7.0.0-beta1 7.0.0 7.1.0-rc1"),
        (["registry.opentofu.org/hashicorp/aws ~> 6.0"], [], "6.0.0 6.21.0"),
        (
            [
                "registry.opentofu.org/hashicorp/aws ~> 6.0",
                "registry.opentofu.org/*/* = 7.0.0-beta1",
            ],
            [],
            "6.0.0 6.21.0 7.0.0-beta1",
        ),
        (
            ["registry.opentofu.org/hashicorp/aws 6.21.0", "registry.opentofu.org/hashicorp/*"],
            [],
            "5.9.0 6.0.0 6.21.0 7.0.0-beta1 7.0.0 7.1.0-rc1",
        ),
        ([], ["registry.opentofu.org/hashicorp/aws >= 7.0"], "5.9.0 6.0.0 6.21.0 7.0.0-beta1"),
        (
            ["registry.opentofu.org/hashicorp/aws >= 6"],
            ["*/hashicorp/aws 6.21.0"],
            "6.0.0 7.0.0",
        ),
        (["registry.opentofu.org/other/aws ~> 6.0"], [], ""),
    ],
)
def test_versions_are_admitted_by_constraints(
    includes: list[str], excludes: list[str], admitted: str
) -> None:
    provider_filter = ProviderFilter.from_entries(includes, excludes)
    versions = "5.9.0 6.0.0 6.21.0 7.0.0-beta1 7.0.0 7.1.0-rc1".split()
    assert " ".join(v for v in versions if provider_filter.admits_version(AWS, v)) == admitted


def test_versions_opentofu_cannot_read_pass_only_unconstrained_filters() -> None:
    assert ProviderFilter.from_entries([], []).admits_version(AWS, "v6")
    assert ProviderFilter.from_entries(["*/*/aws"], []).admits_version(AWS, "v6")
    assert not ProviderFilter.from_entries(["*/*/aws >= 1"], []).admits_version(AWS, "v6")
    assert not ProviderFilter.from_entries([], ["*/*/aws >= 1"]).admits_version(AWS, "v6")


def test_stored_entries_that_no_longer_parse_fail_closed() -> None:
    broken = ProviderFilter.from_entries(["registry.opentofu.org/hashicorp/aws >> 6"], [])
    assert not broken.admits(AWS)
    removed = ProviderFilter.from_entries([], ["registry.opentofu.org/hashicorp/aws >> 6"])
    assert not removed.admits(AWS)


@pytest.mark.parametrize(
    ("text", "pattern", "constraints"),
    [
        ("registry.opentofu.org/hashicorp/aws", "registry.opentofu.org/hashicorp/aws", None),
        ("  */hashicorp/aws\t~> 6.0, != 6.1.0 ", "*/hashicorp/aws", "~> 6.0, != 6.1.0"),
        ("*/*/aws 6.21.0", "*/*/aws", "6.21.0"),
    ],
)
def test_entries_split_at_the_first_whitespace(
    text: str, pattern: str, constraints: str | None
) -> None:
    entry = parse_entry(text)
    assert entry.pattern == pattern
    assert (entry.constraints.text if entry.constraints else None) == constraints


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "*/*/aws ~> v6",
        "*/*/aws >= 1.0 < 2",
        "*/*/aws>=6.3.0",
        "*/*/aws=6.3.0",
        "*/*/aws >= 6.3.0",
    ],
)
def test_entries_with_invalid_constraints_are_refused(text: str) -> None:
    with pytest.raises(ConstraintError):
        parse_entry(text)


def test_excludes_cover_0_0_0_though_includes_never_admit_it() -> None:
    assert not ProviderFilter.from_entries([], ["*/*/aws >= 0"]).admits_version(AWS, "0.0.0")
    assert not ProviderFilter.from_entries(["*/*/aws >= 0"], []).admits_version(AWS, "0.0.0")


def test_includes_naming_one_provider_drive_a_sync() -> None:
    provider_filter = ProviderFilter.from_entries(
        [
            "registry.opentofu.org/hashicorp/aws ~> 6.0",
            "*/hashicorp/random",
            "registry.terraform.io/*/*",
            "registry.opentofu.org/hashicorp/tls",
        ],
        ["*/hashicorp/tls"],
    )
    named = provider_filter.named_providers("registry.opentofu.org")
    assert [(str(a), e.constraints.text if e.constraints else None) for a, e in named] == [
        ("registry.opentofu.org/hashicorp/aws", "~> 6.0"),
        ("registry.opentofu.org/hashicorp/random", None),
    ]


@pytest.mark.parametrize(
    "pattern",
    ["registry.opentofu.org/hashicorp/*", "*", "registry.opentofu.org/*", "*/*/aws", "*/h?/aws"],
)
def test_includes_matching_several_providers_cannot_drive_a_sync(pattern: str) -> None:
    with pytest.raises(UnlistedProvidersError):
        ProviderFilter.from_entries([pattern], []).named_providers("registry.opentofu.org")


@pytest.mark.parametrize(
    ("entry", "newest"),
    [
        ("*/*/aws", "6.21.0"),
        ("*/*/aws ~> 6.0", "6.21.0"),
        ("*/*/aws < 6.21", "6.9.0"),
        ("*/*/aws = 7.0.0-beta1", "7.0.0-beta1"),
        ("*/*/aws >= 8", None),
    ],
)
def test_an_include_selects_the_newest_version_it_admits(entry: str, newest: str | None) -> None:
    versions = ["5.9.0", "6.3.0", "6.21.0", "6.9.0", "7.0.0-beta1", "v8"]
    assert parse_entry(entry).newest(versions) == newest
