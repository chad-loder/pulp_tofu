import dataclasses
import hashlib
import io
import secrets
import time
from collections.abc import Callable
from typing import Any

import pytest

from pulpcore.client.pulp_tofu.exceptions import ApiException
from pulpcore.tests.functional.utils import PulpTaskError

from pulp_tofu.app.hashes import h1_hash

from .conftest import Mirror
from .fake_registry import NAMESPACE, Release

pytestmark = pytest.mark.parallel


def _release(mirror: Mirror, version: str = "1.0.0") -> Release:
    release = mirror.registry.release(mirror.provider_type, version)
    assert release is not None
    return release


def _archive(mirror: Mirror, version: str = "1.0.0") -> tuple[str, bytes]:
    release = _release(mirror, version)
    name = release.filename("linux", "amd64")
    return name, release.archives[name]


def test_pull_through_then_serve_from_pulp(mirror: Mirror) -> None:
    assert mirror.json("index.json") == {"versions": {"1.0.0": {}, "1.1.0": {}}}

    archives = mirror.json("1.0.0.json")["archives"]
    release = _release(mirror)
    expected = {
        f"{os_name}_{arch}": {
            "url": f"1.0.0/{release.filename(os_name, arch)}",
            "hashes": [
                "zh:"
                + hashlib.sha256(release.archives[release.filename(os_name, arch)]).hexdigest()
            ],
        }
        for os_name, arch in (("linux", "amd64"), ("linux", "arm64"), ("darwin", "arm64"))
    }
    assert archives == expected

    name, data = _archive(mirror)
    first = mirror.get(f"1.0.0/{name}")
    assert (first.status, first.complete, first.body == data) == (200, True, True)
    fetched_upstream = mirror.registry.state.hits(f"/{name}")

    second = mirror.get(f"1.0.0/{name}")
    assert second.body == data
    assert mirror.registry.state.hits(f"/{name}") == fetched_upstream

    h1 = h1_hash(io.BytesIO(data))
    hashes: list[str] = []
    for _ in range(60):
        hashes = mirror.json("1.0.0.json")["archives"]["linux_amd64"]["hashes"]
        if h1 in hashes:
            break
        time.sleep(0.5)
    assert h1 in hashes

    assert mirror.present_content() == {
        "tofu.provider_package": 1,
        "tofu.provider_version": 1,
    }


def test_metadata_is_served_stale_when_upstream_is_down(mirror: Mirror) -> None:
    listing = mirror.json("index.json")
    document = mirror.json("1.0.0.json")
    mirror.update_remote(metadata_ttl=0)
    mirror.registry.state.down = True

    assert mirror.json("index.json") == listing
    assert mirror.json("1.0.0.json") == document
    assert mirror.get("1.1.0.json").status == 502


def test_unknown_provider_is_not_found(mirror: Mirror) -> None:
    mirror.provider_type = "absent"
    assert mirror.get("index.json").status == 404


def test_excluded_provider_never_reaches_upstream(mirror: Mirror) -> None:
    mirror.update_remote(excludes=[f"*/{NAMESPACE}/{mirror.provider_type}"])
    assert mirror.get("index.json").status == 404
    assert mirror.get("1.0.0.json").status == 404
    assert mirror.registry.state.requests == []


def test_version_constraints_limit_what_is_listed_and_fetched(mirror: Mirror) -> None:
    provider = f"*/{NAMESPACE}/{mirror.provider_type}"
    mirror.update_remote(includes=[f"{provider} ~> 1.1.0"])
    name, _ = _archive(mirror, "1.0.0")

    assert mirror.json("index.json") == {"versions": {"1.1.0": {}}}
    assert mirror.get("1.0.0.json").status == 404
    assert mirror.get(f"1.0.0/{name}").status == 404
    assert mirror.registry.state.hits("/1.0.0/") == 0
    assert mirror.json("1.1.0.json")["archives"]

    mirror.update_remote(includes=[provider], excludes=[f"{provider} >= 1.1"])
    assert mirror.json("index.json") == {"versions": {"1.0.0": {}}}

    mirror.update_remote(includes=[f"{provider} >= 2"], excludes=[])
    assert mirror.json("index.json") == {"versions": {}}


def test_constraints_opentofu_refuses_are_refused(
    tofu_remote_factory: Callable[..., Any],
) -> None:
    with pytest.raises(ApiException) as error:
        tofu_remote_factory(
            url="https://registry.example/", includes=["registry.example/hashicorp/aws ~> v6"]
        )
    assert error.value.status == 400
    assert "prefix should not be used when specifying versions" in str(error.value.body)


def test_a_keyring_limits_the_keys_a_remote_accepts(
    mirror: Mirror,
    pulpcore_bindings: Any,
    gen_object_with_cleanup: Callable[..., Any],
    monitor_task: Callable[[str], Any],
) -> None:
    keyring = gen_object_with_cleanup(
        pulpcore_bindings.RepositoriesOpenpgpKeyringApi, {"name": secrets.token_hex(8)}
    )
    mirror.update_remote(keyring=keyring.pulp_href)
    try:
        assert mirror.get("1.0.0.json").status == 502

        response = pulpcore_bindings.ContentOpenpgpPublickeyApi.create(
            file=("key.asc", mirror.registry.armored_key.encode()), repository=keyring.pulp_href
        )
        monitor_task(response.task)
        mirror.registry.state.unsigned = True
        assert mirror.json("1.0.0.json")["archives"]

        delete = pulpcore_bindings.RepositoriesOpenpgpKeyringApi.delete(keyring.pulp_href)
        with pytest.raises(PulpTaskError):
            monitor_task(delete.task)
    finally:
        # The remote protects its keyring, which cleanup deletes first.
        mirror.update_remote(keyring=None)


def test_a_stored_version_is_served_only_through_remotes_that_trust_its_signer(
    mirror: Mirror,
    tofu_remote_factory: Callable[..., Any],
    tofu_repository_factory: Callable[..., Any],
    tofu_distribution_factory: Callable[..., Any],
) -> None:
    assert mirror.json("1.0.0.json")["archives"]
    strict = tofu_remote_factory(
        url=mirror.remote.url, ca_cert=mirror.remote.ca_cert, signing_keys=["ab" * 20]
    )
    other = dataclasses.replace(
        mirror,
        remote=strict,
        repository=(repository := tofu_repository_factory()),
        distribution=tofu_distribution_factory(remote=strict, repository=repository),
    )
    assert other.get("1.0.0.json").status == 502


def test_signature_from_another_key_is_refused(mirror: Mirror) -> None:
    mirror.registry.state.bad_signature = True
    assert mirror.get("1.0.0.json").status == 502
    name, _ = _archive(mirror)
    assert mirror.get(f"1.0.0/{name}").status == 502
    assert mirror.registry.state.hits(f"/{name}") == 0


def test_unsigned_provider_is_refused_outside_opentofu_registry(mirror: Mirror) -> None:
    mirror.registry.state.unsigned = True
    assert mirror.get("1.0.0.json").status == 502


def test_platforms_map_through_signed_sums_without_packages(mirror: Mirror) -> None:
    mirror.registry.state.report_packages = False
    archives = mirror.json("1.0.0.json")["archives"]
    assert sorted(archives) == ["darwin_arm64", "linux_amd64", "linux_arm64"]


def test_corrupt_archive_is_never_stored(mirror: Mirror) -> None:
    name, data = _archive(mirror)
    mirror.registry.state.corrupt_archive = True
    corrupt = mirror.get(f"1.0.0/{name}")
    assert not (corrupt.complete and corrupt.status == 200 and corrupt.body != data)
    assert all(p.artifact is None for p in mirror.packages())

    mirror.registry.state.corrupt_archive = False
    clean = mirror.get(f"1.0.0/{name}")
    assert (clean.status, clean.body == data) == (200, True)


# Bytes before the end where the upstream cuts an archive: past pulpcore's first 1 MiB
# read, so bytes have reached the client before the cut.
CUT_BEFORE_END = 100_000


def test_upstream_cut_mid_archive_resumes_the_same_stream(mirror: Mirror) -> None:
    name, data = _archive(mirror)
    mirror.registry.state.truncate_archive_after = len(data) - CUT_BEFORE_END
    mirror.registry.state.truncate_once = True
    response = mirror.get(f"1.0.0/{name}")
    assert (response.status, response.complete) == (200, True)
    assert hashlib.sha256(response.body).hexdigest() == hashlib.sha256(data).hexdigest()
    assert mirror.registry.state.hits(f"/{name}") == 2


def test_upstream_cut_without_validator_ends_the_stream(mirror: Mirror) -> None:
    name, data = _archive(mirror)
    mirror.registry.state.archive_etag = False
    mirror.registry.state.truncate_archive_after = len(data) - CUT_BEFORE_END
    mirror.registry.state.truncate_once = True
    response = mirror.get(f"1.0.0/{name}")
    assert not response.complete, (len(response.body), len(data))
    assert data.startswith(response.body)
    assert all(p.artifact is None for p in mirror.packages())
    assert mirror.get(f"1.0.0/{name}").body == data
