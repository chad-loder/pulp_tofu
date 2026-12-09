"""The files of a provider release as GoReleaser lays them out, and what they declare.

A release of provider ``widget`` version ``1.2.0`` is::

    terraform-provider-widget_1.2.0_linux_amd64.zip      one per platform
    terraform-provider-widget_1.2.0_SHA256SUMS
    terraform-provider-widget_1.2.0_SHA256SUMS.sig       binary detached signature
    terraform-provider-widget_1.2.0_manifest.json        optional

https://opentofu.org/docs/internals/provider-registry-protocol/ and GoReleaser's
provider template both use these names. A module release is one ``.tar.gz`` of the
module's directory.
"""

import json
import re
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import IO

from .hashes import MAX_ENTRIES, MAX_UNPACKED_BYTES
from .protocol import Platform, is_provider_type, protocols_supported
from .versions import is_release_version

# Provider types and versions become path segments; parse_release holds both to
# OpenTofu's rules after matching.
_RELEASE_FILE = re.compile(
    r"^terraform-provider-(?P<type>[a-z0-9][a-z0-9-]*)"
    r"_(?P<version>[^_/]+)"
    r"_(?P<part>[a-z0-9]+_[a-z0-9]+\.zip|SHA256SUMS|SHA256SUMS\.sig|manifest\.json)$"
)
DEFAULT_PROTOCOLS = ("5.0",)
# The checksums, signature and manifest are read into memory; archives are not.
MAX_SMALL_FILE_BYTES = 64 * 1024


class ReleaseError(ValueError):
    """The uploaded files are not one complete provider release."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ReleaseFiles:
    """The filenames of one release, sorted by role.

    Without ``signature`` the namespace's signing service signs the release, or the
    release stays unsigned; without ``shasums`` too, Pulp writes them from the archives
    first.
    """

    provider_type: str
    version: str
    shasums: str | None
    signature: str | None
    manifest: str | None
    archives: dict[Platform, str]


def sha256sums(digests: Mapping[str, str]) -> bytes:
    """A ``SHA256SUMS`` document for ``{filename: sha256}``, as GoReleaser writes one."""
    return "".join(f"{digests[name]}  {name}\n" for name in sorted(digests)).encode()


def parse_release(filenames: list[str]) -> ReleaseFiles:
    """Sort ``filenames`` into one release's roles.

    Raises:
        ReleaseError: A name is not a release file, the names disagree on type or
            version, a role is missing or repeated, or there are no archives.
    """
    if len(set(filenames)) != len(filenames):
        raise ReleaseError("a file is uploaded twice")
    releases: set[tuple[str, str]] = set()
    singles: dict[str, str] = {}
    archives: dict[Platform, str] = {}
    for name in filenames:
        match = _RELEASE_FILE.match(name)
        if match is None:
            raise ReleaseError(f"{name} is not a provider release file")
        releases.add((match["type"], match["version"]))
        part = match["part"]
        if part.endswith(".zip"):
            platform = Platform.from_key(part.removesuffix(".zip"))
            if platform is None:
                raise ReleaseError(f"{name} does not name an os_arch platform")
            archives[platform] = name
        else:
            singles[part] = name
    if len(releases) != 1:
        raise ReleaseError("the files name more than one provider type or version")
    [(provider_type, version)] = releases
    if not is_provider_type(provider_type):
        raise ReleaseError(f"OpenTofu does not accept the provider type {provider_type!r}")
    if not is_release_version(version):
        raise ReleaseError(f"{version!r} is not a SemVer 2.0 version without build metadata")
    if "SHA256SUMS.sig" in singles and "SHA256SUMS" not in singles:
        raise ReleaseError("SHA256SUMS.sig needs the SHA256SUMS it signs")
    if not archives:
        raise ReleaseError("a release needs at least one platform archive")
    return ReleaseFiles(
        provider_type=provider_type,
        version=version,
        shasums=singles.get("SHA256SUMS"),
        signature=singles.get("SHA256SUMS.sig"),
        manifest=singles.get("manifest.json"),
        archives=archives,
    )


def check_module_archive(archive: IO[bytes]) -> None:
    """Refuse a module package OpenTofu would refuse or could unpack outside its target.

    The package must be a gzip-compressed tar holding only directories and regular
    files, with relative paths that stay inside it, within the unpacked size and
    entry limits that bound provider archives.

    Raises:
        ReleaseError: The archive breaks one of those rules.
    """
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            unpacked = 0
            for count, member in enumerate(tar, start=1):
                if count > MAX_ENTRIES:
                    raise ReleaseError(f"the module package has over {MAX_ENTRIES} entries")
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts:
                    raise ReleaseError(f"{member.name} leaves the module directory")
                if not (member.isfile() or member.isdir()):
                    raise ReleaseError(f"{member.name} is not a file or directory")
                unpacked += member.size
                if unpacked > MAX_UNPACKED_BYTES:
                    raise ReleaseError("the module package unpacks too large")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ReleaseError("the module package is not a .tar.gz archive") from exc


def manifest_protocols(document: bytes | None) -> tuple[str, ...]:
    """The plugin protocol versions a ``manifest.json`` declares; 5.0 without one.

    Raises:
        ReleaseError: The manifest is malformed or declares no protocol OpenTofu installs.
    """
    if document is None:
        return DEFAULT_PROTOCOLS
    try:
        parsed: object = json.loads(document)
    except ValueError as exc:
        raise ReleaseError("manifest.json is not JSON") from exc
    metadata = parsed.get("metadata") if isinstance(parsed, dict) else None
    declared = metadata.get("protocol_versions") if isinstance(metadata, dict) else None
    if declared is None:
        return DEFAULT_PROTOCOLS
    if not isinstance(declared, list) or not all(isinstance(p, str) for p in declared):
        raise ReleaseError("manifest.json protocol_versions is not a list of strings")
    protocols = tuple(declared)
    if not protocols or not protocols_supported(protocols):
        raise ReleaseError(f"manifest.json declares no supported protocol: {protocols}")
    return protocols
