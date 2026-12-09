from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from pulpcore.client.pulp_tofu.exceptions import ApiException
from pulpcore.tests.functional.utils import PulpTaskError

from .conftest import Mirror
from .fake_registry import NAMESPACE

pytestmark = pytest.mark.parallel


def _selection(mirror: Mirror, **extra: object) -> list[dict[str, object]]:
    return [{"namespace": NAMESPACE, "type": mirror.provider_type, **extra}]


def test_on_demand_sync_records_latest_release_without_downloading(
    mirror: Mirror, tofu_sync: Callable[..., Any]
) -> None:
    tofu_sync(mirror.repository, mirror.remote, _selection(mirror))

    assert mirror.present_content() == {
        "tofu.provider_package": 3,
        "tofu.provider_version": 1,
    }
    assert mirror.registry.state.hits(".zip") == 0
    assert {p.version for p in mirror.packages()} == {"1.1.0"}
    assert all(p.artifact is None for p in mirror.packages())


def test_immediate_sync_downloads_selected_platforms_and_hashes_them(
    mirror: Mirror, tofu_sync: Callable[..., Any]
) -> None:
    mirror.update_remote(policy="immediate")
    tofu_sync(
        mirror.repository,
        mirror.remote,
        _selection(mirror, latest=2),
        platforms=["linux_amd64"],
    )

    packages = mirror.packages()
    assert sorted((p.version, p.os, p.arch) for p in packages) == [
        ("1.0.0", "linux", "amd64"),
        ("1.1.0", "linux", "amd64"),
    ]
    assert all(p.artifact is not None and p.h1.startswith("h1:") for p in packages)
    hashes = mirror.json("1.1.0.json")["archives"]["linux_amd64"]["hashes"]
    assert packages[0].h1 in hashes or packages[1].h1 in hashes


def test_sync_selects_only_versions_the_remote_admits(
    mirror: Mirror, tofu_sync: Callable[..., Any]
) -> None:
    mirror.update_remote(includes=[f"*/{NAMESPACE}/{mirror.provider_type} ~> 1.0.0"])
    tofu_sync(mirror.repository, mirror.remote, _selection(mirror))
    assert {p.version for p in mirror.packages()} == {"1.0.0"}

    with pytest.raises(PulpTaskError) as error:
        tofu_sync(mirror.repository, mirror.remote, _selection(mirror, versions=["1.1.0"]))
    assert "excluded by the remote's filters" in error.value.task.error["description"]


def test_sync_without_a_selection_fetches_what_the_includes_name(
    mirror: Mirror, tofu_sync: Callable[..., Any]
) -> None:
    provider = f"*/{NAMESPACE}/{mirror.provider_type}"
    mirror.update_remote(includes=[f"{provider} ~> 1.0.0", f"{provider} 1.1.0"])
    tofu_sync(mirror.repository, mirror.remote, [])
    assert {p.version for p in mirror.packages()} == {"1.0.0", "1.1.0"}

    mirror.update_remote(includes=[f"*/{NAMESPACE}/*"])
    with pytest.raises(ApiException) as error:
        tofu_sync(mirror.repository, mirror.remote, [])
    assert error.value.status == 400
    assert "matches more than one provider" in str(error.value.body)


def test_synced_repository_serves_without_upstream_metadata(
    mirror: Mirror, tofu_sync: Callable[..., Any]
) -> None:
    mirror.update_remote(policy="immediate")
    tofu_sync(mirror.repository, mirror.remote, _selection(mirror), platforms=["linux_amd64"])
    mirror.registry.state.down = True

    assert mirror.json("index.json")["versions"].keys() >= {"1.1.0"}
    release = mirror.registry.release(mirror.provider_type, "1.1.0")
    assert release is not None
    name = release.filename("linux", "amd64")
    response = mirror.get(f"1.1.0/{name}")
    assert (response.status, response.body == release.archives[name]) == (200, True)


def test_distribution_without_remote_downloads_only_what_an_on_demand_sync_admitted(
    mirror: Mirror,
    tofu_sync: Callable[..., Any],
    tofu_distribution_factory: Callable[..., Any],
) -> None:
    tofu_sync(mirror.repository, mirror.remote, _selection(mirror), platforms=["linux_amd64"])
    strict = replace(mirror, distribution=tofu_distribution_factory(repository=mirror.repository))
    release = mirror.registry.release(mirror.provider_type, "1.1.0")
    assert release is not None
    name = release.filename("linux", "amd64")

    assert strict.json("index.json")["versions"].keys() == {"1.1.0"}
    assert strict.get("1.0.0.json").status == 404
    assert strict.get(f"1.1.0/{release.filename('darwin', 'arm64')}").status == 404
    for _ in range(2):
        response = strict.get(f"1.1.0/{name}")
        assert (response.status, response.body == release.archives[name]) == (200, True)
    assert mirror.registry.state.hits(".zip") == 1
    stored = [(p.os, p.arch) for p in strict.packages() if p.artifact is not None]
    assert stored == [("linux", "amd64")]

    # Stored through another distribution, a skipped platform stays unserved.
    skipped = f"1.1.0/{release.filename('darwin', 'arm64')}"
    assert mirror.get(skipped).status == 200
    assert strict.get(skipped).status == 404
