"""Sync: fetch chosen providers and modules from a remote into a new repository version."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, Unpack, assert_never, override
from uuid import uuid4

from yarl import URL

from pulpcore.plugin.exceptions import SyncError
from pulpcore.plugin.models import Artifact, ProgressReport
from pulpcore.plugin.stages import (
    DeclarativeArtifact,
    DeclarativeContent,
    DeclarativeVersion,
    Stage,
)
from pulpcore.plugin.util import get_domain

from pulp_tofu.app.models import (
    ArchiveRecord,
    ModuleVersion,
    ProviderPackage,
    ProviderVersion,
    TofuRemote,
    TofuRepository,
)
from pulp_tofu.app.modules import (
    MAX_ARCHIVE_BYTES,
    ArchiveSource,
    GitSource,
    ModuleSource,
    ModuleSourceError,
    checkout,
    git_environment,
    pack,
    parse_location,
    unpack,
    workspace,
)
from pulp_tofu.app.narrowing import is_list
from pulp_tofu.app.protocol import (
    Platform,
    PlatformKey,
    ProviderAddress,
    protocols_supported,
)
from pulp_tofu.app.provider_filter import ProviderFilter, UnlistedProvidersError
from pulp_tofu.app.registry import RegistryClient, UpstreamError, UpstreamVersion
from pulp_tofu.app.signing import SignatureError
from pulp_tofu.app.tasks.hashing import record_h1
from pulp_tofu.app.verify import fetch_provider_version, platform_of
from pulp_tofu.app.versions import latest_releases

log = logging.getLogger(__name__)


class ProviderSelection(TypedDict):
    """One provider to sync. ``latest`` counts releases when ``versions`` is empty."""

    namespace: str
    type: str
    versions: list[str]
    latest: int


class ModuleSelection(TypedDict):
    """One module to sync. ``latest`` counts releases when ``versions`` is empty."""

    namespace: str
    name: str
    system: str
    versions: list[str]
    latest: int


class SyncKwargs(TypedDict):
    """The sync task's keyword arguments, as the viewset dispatches them."""

    remote_pk: str
    repository_pk: str
    providers: list[ProviderSelection]
    modules: list[ModuleSelection]
    platforms: list[str]
    mirror: bool


def synchronize(**kwargs: Unpack[SyncKwargs]) -> None:
    """Create a repository version holding the selected providers and modules.

    An empty ``versions`` selects the ``latest`` releases; an empty ``platforms``
    selects every platform. With no providers or modules named, each of the remote's
    includes that names one provider selects the newest version it admits. Provider archives download now under the ``immediate``
    policy and on first request otherwise. Module sources are always fetched now, since
    Pulp packs them.
    """
    remote = TofuRemote.objects.get(pk=kwargs["remote_pk"])
    repository = TofuRepository.objects.get(pk=kwargs["repository_pk"])
    providers = [_selection(raw) for raw in kwargs["providers"]]
    modules = [_module_selection(raw) for raw in kwargs.get("modules", [])]
    platforms = frozenset(
        p.key for raw in kwargs["platforms"] if (p := Platform.from_key(raw)) is not None
    )
    mirror = kwargs["mirror"]
    first_stage = RegistryStage(remote, providers, modules, platforms)
    version = DeclarativeVersion(first_stage, repository, mirror=mirror).create()
    if version is None:
        return
    unhashed = ProviderPackage.objects.filter(
        pk__in=version.content, h1="", contentartifact__artifact__isnull=False
    ).values_list("pk", flat=True)
    for package_pk in unhashed:
        record_h1(str(package_pk))


def _selection(raw: object) -> ProviderSelection:
    """Check one provider selection from the task's JSON-deserialized kwargs."""
    if not isinstance(raw, dict):
        raise SyncError("a provider selection is not an object")
    namespace, provider_type = raw.get("namespace"), raw.get("type")
    if not (isinstance(namespace, str) and isinstance(provider_type, str)):
        raise SyncError("a provider selection lacks namespace or type")
    versions, latest = _releases(raw, f"{namespace}/{provider_type}")
    return {"namespace": namespace, "type": provider_type, "versions": versions, "latest": latest}


def _releases(raw: dict[str, object], label: str) -> tuple[list[str], int]:
    """A selection's ``versions`` and ``latest``, checked."""
    versions, latest = raw.get("versions", []), raw.get("latest", 1)
    if not is_list(versions) or not all(isinstance(v, str) for v in versions):
        raise SyncError(f"{label}: versions must be strings")
    if not isinstance(latest, int) or isinstance(latest, bool) or latest < 1:
        raise SyncError(f"{label}: latest must be a positive integer")
    return [str(v) for v in versions], latest


def _module_selection(raw: object) -> ModuleSelection:
    """Check one module selection from the task's JSON-deserialized kwargs."""
    if not isinstance(raw, dict):
        raise SyncError("a module selection is not an object")
    namespace, name, system = raw.get("namespace"), raw.get("name"), raw.get("system")
    if not (isinstance(namespace, str) and isinstance(name, str) and isinstance(system, str)):
        raise SyncError("a module selection lacks namespace, name or system")
    versions, latest = _releases(raw, f"{namespace}/{name}/{system}")
    return {
        "namespace": namespace,
        "name": name,
        "system": system,
        "versions": versions,
        "latest": latest,
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class _Selected:
    address: ProviderAddress
    upstream: UpstreamVersion


class RegistryStage(Stage):
    """Emits each selected provider version with its platform archives, then each
    selected module version with its package."""

    def __init__(
        self,
        remote: TofuRemote,
        providers: list[ProviderSelection],
        modules: list[ModuleSelection],
        platforms: frozenset[PlatformKey],
    ) -> None:
        super().__init__()
        self._remote = remote
        self._providers = providers
        self._modules = modules
        self._platforms = platforms

    @override
    async def run(self) -> None:
        client = RegistryClient(self._remote)
        selected = [s async for s in self._select(client)]
        async with ProgressReport(
            message="Verifying provider versions",
            code="sync.verifying.provider_versions",
            total=len(selected),
        ) as progress:
            for item in selected:
                await self._emit(client, item)
                await progress.aincrement()
        if not self._modules:
            return
        # The task's working directory, which the worker removes when the task ends.
        environment = git_environment(
            self._remote.ca_cert, _proxy_with_credentials(self._remote), Path.cwd()
        )
        async with ProgressReport(
            message="Packing module versions", code="sync.packing.module_versions"
        ) as progress:
            for wanted in self._modules:
                async for version in self._module_versions(client, wanted):
                    await self._emit_module(client, wanted, version, environment)
                    await progress.aincrement()

    async def _module_versions(
        self, client: RegistryClient, wanted: ModuleSelection
    ) -> AsyncGenerator[str]:
        label = f"{self._remote.hostname}/{wanted['namespace']}/{wanted['name']}/{wanted['system']}"
        try:
            available = await client.module_versions(
                wanted["namespace"], wanted["name"], wanted["system"]
            )
        except UpstreamError as exc:
            raise SyncError(f"{label}: {exc}") from exc
        versions = wanted["versions"] or latest_releases(available, wanted["latest"])
        if not versions:
            raise SyncError(f"{label} has no release")
        missing = [v for v in versions if v not in available]
        if missing:
            raise SyncError(f"{label} has no version {', '.join(missing)}")
        for version in versions:
            yield version

    async def _emit_module(
        self,
        client: RegistryClient,
        wanted: ModuleSelection,
        version: str,
        environment: dict[str, str],
    ) -> None:
        remote = self._remote
        key = {
            "hostname": remote.hostname,
            "namespace": wanted["namespace"],
            "name": wanted["name"],
            "system": wanted["system"],
            "version": version,
        }
        label = (
            f"{remote.hostname}/{wanted['namespace']}/{wanted['name']}/{wanted['system']} {version}"
        )
        stored = await ModuleVersion.objects.filter(**key, _pulp_domain=get_domain()).afirst()
        if stored is not None:
            # QueryExistingContents resolves this to the stored unit; nothing is fetched.
            unit = ModuleVersion(**key, sha256=stored.sha256, size=stored.size)
            await self.put(DeclarativeContent(content=unit))
            return
        try:
            location, base = await client.module_location(
                wanted["namespace"], wanted["name"], wanted["system"], version
            )
            source = parse_location(location, base)
            data = None
            if isinstance(source, ArchiveSource):
                data = await client.fetch_bytes(source.url, max_bytes=MAX_ARCHIVE_BYTES)
            # The package stays in the task's working directory until ArtifactSaver moves it.
            package = Path(f"{uuid4()}.tar.gz").resolve()
            await asyncio.to_thread(_build_package, source, data, environment, package)
        except (UpstreamError, ModuleSourceError) as exc:
            raise SyncError(f"{label}: {exc}") from exc
        artifact = Artifact.init_and_validate(str(package))
        unit = ModuleVersion(**key, sha256=artifact.sha256, size=artifact.size)
        d_artifact = DeclarativeArtifact(
            artifact=artifact,
            url=location,
            relative_path=unit.relative_path,
            remote=remote,
            deferred_download=False,
        )
        await self.put(DeclarativeContent(content=unit, d_artifacts=[d_artifact]))

    async def _select(self, client: RegistryClient) -> AsyncGenerator[_Selected]:
        if not self._providers and not self._modules:
            async for item in self._select_includes(client):
                yield item
            return
        remote = self._remote
        provider_filter = remote.provider_filter
        for wanted in self._providers:
            address = ProviderAddress(
                hostname=remote.hostname, namespace=wanted["namespace"], type=wanted["type"]
            )
            if not provider_filter.admits(address):
                raise SyncError(f"{address} is excluded by the remote's filters")
            refused = [
                v for v in wanted["versions"] if not provider_filter.admits_version(address, v)
            ]
            if refused:
                raise SyncError(f"{address} {', '.join(refused)} excluded by the remote's filters")
            available = await self._available(client, provider_filter, address)
            versions = wanted["versions"] or latest_releases(list(available), wanted["latest"])
            if not versions:
                raise SyncError(f"{address} has no installable release the remote's filters admit")
            missing = [v for v in versions if v not in available]
            if missing:
                raise SyncError(f"{address} has no installable version {', '.join(missing)}")
            for version in versions:
                yield _Selected(address=address, upstream=available[version])

    async def _select_includes(self, client: RegistryClient) -> AsyncGenerator[_Selected]:
        """For each include naming one provider, the newest version it admits."""
        remote = self._remote
        provider_filter = remote.provider_filter
        try:
            named = provider_filter.named_providers(remote.hostname)
        except UnlistedProvidersError as exc:
            raise SyncError(str(exc)) from exc
        if not named:
            raise SyncError(f"The remote's includes name no provider on {remote.hostname}")
        listings: dict[ProviderAddress, dict[str, UpstreamVersion]] = {}
        chosen: set[tuple[ProviderAddress, str]] = set()
        for address, entry in named:
            if address not in listings:
                listings[address] = await self._available(client, provider_filter, address)
            available = listings[address]
            version = entry.newest(available)
            if version is None:
                raise SyncError(
                    f"{address} has no installable release matching {entry.constraints.text}"
                    if entry.constraints
                    else f"{address} has no installable release the remote's filters admit"
                )
            if (address, version) not in chosen:
                chosen.add((address, version))
                yield _Selected(address=address, upstream=available[version])

    @staticmethod
    async def _available(
        client: RegistryClient, provider_filter: ProviderFilter, address: ProviderAddress
    ) -> dict[str, UpstreamVersion]:
        """The provider's upstream versions OpenTofu can install and the filters admit."""
        try:
            listing = await client.versions(address)
        except UpstreamError as exc:
            raise SyncError(f"{address}: {exc}") from exc
        return {
            v.version: v
            for v in listing
            if protocols_supported(v.protocols)
            and provider_filter.admits_version(address, v.version)
        }

    async def _emit(self, client: RegistryClient, item: _Selected) -> None:
        remote = self._remote
        try:
            provider_version = await fetch_provider_version(remote, item.address, item.upstream)
        except (UpstreamError, SignatureError) as exc:
            raise SyncError(f"{item.address} {item.upstream.version}: {exc}") from exc
        await self.put(DeclarativeContent(content=provider_version))
        for key, record in _wanted_archives(provider_version, self._platforms):
            platform = platform_of(key)
            try:
                info = await client.download(item.address, provider_version.version, platform)
            except UpstreamError as exc:
                raise SyncError(f"{item.address} {provider_version.version} {key}: {exc}") from exc
            if info.filename != record["filename"] or info.shasum != record["sha256"]:
                raise SyncError(
                    f"{item.address} {provider_version.version} {key}: "
                    "download document disagrees with signed SHA256SUMS"
                )
            package = ProviderPackage(
                **provider_version.package_key(platform),
                filename=record["filename"],
                sha256=record["sha256"],
                size=record["size"],
            )
            # Size is only known when the registry reported it.
            expected = Artifact(sha256=record["sha256"])
            if record["size"] is not None:
                expected.size = record["size"]
            artifact = DeclarativeArtifact(
                artifact=expected,
                url=info.download_url,
                relative_path=package.relative_path,
                remote=remote,
                deferred_download=remote.download_policy != "immediate",
            )
            await self.put(DeclarativeContent(content=package, d_artifacts=[artifact]))


def _build_package(
    source: ModuleSource, data: bytes | None, environment: dict[str, str], package: Path
) -> None:
    """Fetch or unpack ``source`` in a scratch directory and pack it to ``package``."""
    with workspace() as workdir:
        match source:
            case GitSource():
                module_dir = checkout(source, workdir, environment)
            case ArchiveSource():
                module_dir = unpack(source, data or b"", workdir)
            case _:
                assert_never(source)
        pack(module_dir, package)


def _proxy_with_credentials(remote: TofuRemote) -> str | None:
    """The remote's proxy URL with its credentials, for git's environment only."""
    if not remote.proxy_url:
        return None
    proxy = URL(remote.proxy_url)
    if remote.proxy_username:
        proxy = proxy.with_user(remote.proxy_username).with_password(remote.proxy_password)
    return str(proxy)


def _wanted_archives(
    provider_version: ProviderVersion, platforms: frozenset[PlatformKey]
) -> Iterator[tuple[PlatformKey, ArchiveRecord]]:
    for key, record in sorted(provider_version.archive_records().items()):
        if not platforms or key in platforms:
            yield key, record
