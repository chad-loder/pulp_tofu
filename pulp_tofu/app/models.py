"""Content, remote, repository and distribution models for OpenTofu providers."""

import tempfile
from functools import partial
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict, cast, override

from aiohttp import web
from django.apps import apps
from django.conf import settings
from django.db import models
from yarl import URL

from pulpcore.plugin.models import (
    AutoAddObjPermsMixin,
    BaseModel,
    Content,
    Distribution,
    Remote,
    Repository,
    RepositoryContent,
    SigningService,
)
from pulpcore.plugin.repo_version_utils import remove_duplicates, validate_repo_version
from pulpcore.plugin.util import get_domain, get_domain_pk

from .hashes import Sha256Hex, parse_sha256
from .protocol import Platform, PlatformKey, ProviderAddress, registry_host
from .provider_filter import ProviderFilter
from .signing import Fingerprint, SignatureError, Trust, parse_fingerprint, verify_sha256sums

type Policy = Literal["immediate", "on_demand", "streamed"]

if TYPE_CHECKING:
    from pulpcore.plugin.download import DownloaderFactory
    from pulpcore.plugin.models import ContentArtifact, RepositoryVersion, Task

logger = getLogger(__name__)

MIRROR_PATH_PREFIX = f"/{str(settings.TOFU_MIRROR_PATH_PREFIX).strip('/')}/"
# Module archives sit below this segment of a distribution's path. No provider origin
# hostname can be "_modules", so the provider routes never claim these paths.
MODULES_SEGMENT = "_modules"


class ArchiveRecord(TypedDict):
    """One platform's archive as recorded in ``ProviderVersion.archives``."""

    filename: str
    sha256: Sha256Hex
    size: int | None


def parse_archive_records(value: object) -> dict[PlatformKey, ArchiveRecord]:
    """Restore ``ProviderVersion.archives`` from JSON, dropping malformed entries.

    The column is only written by this plugin, so a dropped entry means a corrupted row.
    """
    records: dict[PlatformKey, ArchiveRecord] = {}
    if not isinstance(value, dict):
        return records
    for key, raw in value.items():
        platform = Platform.from_key(key) if isinstance(key, str) else None
        if platform is None or not isinstance(raw, dict):
            continue
        filename, sha256, size = raw.get("filename"), raw.get("sha256"), raw.get("size")
        digest = parse_sha256(sha256) if isinstance(sha256, str) else None
        if not isinstance(filename, str) or digest is None:
            continue
        records[platform.key] = {
            "filename": filename,
            "sha256": digest,
            "size": size if isinstance(size, int) and not isinstance(size, bool) else None,
        }
    return records


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str))


def _keyring_keys(keyring: Repository, *, armored: bool = True) -> list[tuple[Fingerprint, str]]:
    """The fingerprint and ASCII-armored form of each key in the keyring's latest version.

    With ``armored`` False, the armored form is "", which saves its queries.
    """
    public_key = apps.get_model("core", "OpenPGPPublicKey")
    version = keyring.latest_version()
    if version is None:
        return []
    held: list[tuple[Fingerprint, str]] = []
    for key in public_key.objects.filter(pk__in=version.content):
        fingerprint = parse_fingerprint(str(key.fingerprint))
        if fingerprint is not None:
            text = key.represent(repository_version=version) if armored else ""
            held.append((fingerprint, text))
    return held


class ProviderVersion(Content):
    """The checksums for one version of a provider, and their signature if any.

    ``shasums`` verified against ``shasums_signature`` when the version was fetched or
    published. An unsigned version has an empty ``signing_key``. ``archives`` maps ``os_arch`` to the archive that ``shasums`` lists for it.
    """

    TYPE = "provider_version"
    repo_key_fields = ("hostname", "namespace", "provider_type", "version")  # type: ignore[assignment]

    hostname = models.TextField()
    namespace = models.TextField()
    provider_type = models.TextField()
    version = models.TextField()
    protocols = models.JSONField(default=list)
    shasums = models.BinaryField()
    shasums_signature = models.BinaryField()
    signing_key_fingerprint = models.TextField(blank=True, default="")
    signing_key = models.TextField(blank=True, default="")
    archives = models.JSONField(default=dict)
    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)

    @property
    def address(self) -> ProviderAddress:
        """The provider's source address."""
        return ProviderAddress(
            hostname=self.hostname, namespace=self.namespace, type=self.provider_type
        )

    def archive_records(self) -> dict[PlatformKey, ArchiveRecord]:
        """``archives`` as typed records, with entries of the wrong structure dropped."""
        return parse_archive_records(self.archives)

    @property
    def protocol_versions(self) -> tuple[str, ...]:
        """``protocols``, keeping only string elements."""
        return _strings(self.protocols)

    def package_key(self, platform: Platform) -> "PackageKey":
        """The ``ProviderPackage`` fields that place ``platform``'s archive of this version."""
        return PackageKey(
            hostname=self.hostname,
            namespace=self.namespace,
            provider_type=self.provider_type,
            version=self.version,
            os=platform.os,
            arch=platform.arch,
        )

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("hostname", "namespace", "provider_type", "version", "_pulp_domain")


class PackageKey(TypedDict):
    """``ProviderPackage.repo_key_fields`` with their values."""

    hostname: str
    namespace: str
    provider_type: str
    version: str
    os: str
    arch: str


class ProviderPackage(Content):
    """One platform's archive of a provider version.

    ``h1`` is empty until Pulp holds the archive and has hashed its contents.
    """

    TYPE = "provider_package"
    repo_key_fields = (  # type: ignore[assignment]
        "hostname",
        "namespace",
        "provider_type",
        "version",
        "os",
        "arch",
    )

    hostname = models.TextField()
    namespace = models.TextField()
    provider_type = models.TextField()
    version = models.TextField()
    os = models.TextField()
    arch = models.TextField()
    filename = models.TextField()
    sha256 = models.CharField(max_length=64)
    size = models.BigIntegerField(null=True)
    h1 = models.TextField(blank=True, default="")
    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)

    @property
    def relative_path(self) -> str:
        """The archive's path below a distribution's base path."""
        return (
            f"{self.hostname}/{self.namespace}/{self.provider_type}/{self.version}/{self.filename}"
        )

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = (
            "hostname",
            "namespace",
            "provider_type",
            "version",
            "os",
            "arch",
            "sha256",
            "_pulp_domain",
        )


class ModuleVersion(Content):
    """One version of a module package: a ``.tar.gz`` of the module's directory.

    ``namespace`` and ``name`` keep the case they arrived with; the registry matches
    ``name`` ignoring case.
    """

    TYPE = "module_version"
    repo_key_fields = ("hostname", "namespace", "name", "system", "version")  # type: ignore[assignment]

    hostname = models.TextField()
    namespace = models.TextField()
    name = models.TextField()
    system = models.TextField()
    version = models.TextField()
    sha256 = models.CharField(max_length=64)
    size = models.BigIntegerField()
    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)

    @property
    def relative_path(self) -> str:
        """The archive's path below a distribution's base path."""
        return (
            f"{MODULES_SEGMENT}/{self.hostname}/{self.namespace}/{self.name}/{self.system}/"
            f"{self.version}.tar.gz"
        )

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = (
            "hostname",
            "namespace",
            "name",
            "system",
            "version",
            "sha256",
            "_pulp_domain",
        )


class TofuRemote(Remote, AutoAddObjPermsMixin):
    """An upstream OpenTofu provider registry.

    ``url`` is the registry's root, where service discovery starts. Downloads follow
    ``policy``: ``on_demand`` stores each archive on first request, ``streamed`` never
    stores archives.
    """

    TYPE = "tofu"  # type: ignore[assignment]

    includes = models.JSONField(default=list)
    excludes = models.JSONField(default=list)
    metadata_ttl = models.PositiveIntegerField(default=3600)
    require_signatures = models.BooleanField(default=False)
    signing_keys = models.JSONField(default=list)
    # pulpcore's keyring repository; pulpcore.plugin does not export the model. PROTECT,
    # because without its keyring the remote would accept any key the registry offers.
    keyring = models.ForeignKey(
        "core.OpenPGPKeyring", null=True, on_delete=models.PROTECT, related_name="tofu_remotes"
    )

    def trust(self, *, keys: bool = True) -> Trust:
        """The keys this remote accepts: ``signing_keys`` and the keyring's keys.

        With neither set, any key the registry offers. A keyring, even an empty one,
        limits the remote to the keys listed. With ``keys`` False, ``Trust.keys`` is
        empty, for callers that need only the fingerprints.
        """
        fingerprints = {f for s in _strings(self.signing_keys) if (f := parse_fingerprint(s))}
        if self.keyring is None:
            return Trust(fingerprints=frozenset(fingerprints) or None)
        held = _keyring_keys(self.keyring, armored=keys)
        fingerprints.update(f for f, _ in held)
        armored = tuple(k for _, k in held) if keys else ()
        return Trust(fingerprints=frozenset(fingerprints), keys=armored)

    @property
    def provider_filter(self) -> ProviderFilter:
        """``includes`` and ``excludes``, keeping only string elements."""
        return ProviderFilter.from_entries(_strings(self.includes), _strings(self.excludes))

    @property
    def download_policy(self) -> Policy:
        """``policy`` as one of the three values the serializer admits."""
        match self.policy:
            case "immediate" | "on_demand" | "streamed" as policy:
                return policy
            case other:
                raise ValueError(f"unknown remote policy {other!r}")

    @property
    def hostname(self) -> str:
        """The registry hostname as it appears in provider addresses, with a non-443 port."""
        return registry_host(URL(self.url))

    @property
    @override
    def download_factory(self) -> "DownloaderFactory":
        """pulpcore's factory, building resuming downloaders for http and https."""
        factory: DownloaderFactory | None = getattr(self, "_download_factory", None)
        if factory is None:
            # Both modules read Django settings on import, so they load after the models.
            from pulpcore.plugin.download import DownloaderFactory as Factory

            from .downloaders import ResumingHttpDownloader

            downloader = partial(ResumingHttpDownloader, total_timeout=self.total_timeout)
            factory = Factory(self, downloader_overrides={"http": downloader, "https": downloader})
            self._download_factory = factory
        return factory

    @override
    def get_remote_artifact_url(
        self, relative_path: str | None = None, request: web.Request | None = None
    ) -> str:
        # Archive URLs come from the upstream download document, never from request paths.
        raise NotImplementedError("pulp_tofu archives carry their upstream URL")

    @override
    def get_remote_artifact_content_type(self, relative_path: str | None = None) -> None:
        return None

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            ("manage_roles_tofuremote", "Can manage roles on tofu remotes"),
        ]


class ProviderIndex(BaseModel):
    """A remote's cached ``versions`` listing for one provider.

    ``versions`` holds ``{"version", "protocols", "platforms": [{"os", "arch"}]}`` entries.
    """

    remote = models.ForeignKey(TofuRemote, on_delete=models.CASCADE, related_name="indexes")
    hostname = models.TextField()
    namespace = models.TextField()
    provider_type = models.TextField()
    versions = models.JSONField(default=list)
    fetched_at = models.DateTimeField()

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("remote", "hostname", "namespace", "provider_type")


class TofuRepository(Repository, AutoAddObjPermsMixin):
    """A repository of provider versions and the archives pulled through for them."""

    TYPE = "tofu"  # type: ignore[assignment]
    CONTENT_TYPES = [ProviderVersion, ProviderPackage, ModuleVersion]
    REMOTE_TYPES = [TofuRemote]
    PULL_THROUGH_SUPPORTED = True

    @override
    def finalize_new_version(self, new_version: "RepositoryVersion") -> None:
        remove_duplicates(new_version)
        validate_repo_version(new_version)

    @override
    async def async_pull_through_add_content(
        self, content_artifact: "ContentArtifact"
    ) -> "Task | None":
        """Add a pulled package and its provider version in one new repository version."""
        package = await ProviderPackage.objects.filter(
            contentartifact__pk=content_artifact.pk
        ).afirst()
        if package is None:
            return None
        units = [package.pk]
        version = await ProviderVersion.objects.filter(
            hostname=package.hostname,
            namespace=package.namespace,
            provider_type=package.provider_type,
            version=package.version,
            _pulp_domain=get_domain(),
        ).afirst()
        if version is not None:
            units.append(version.pk)
        present = RepositoryContent.objects.filter(
            repository=self, content__in=units, version_removed__isnull=True
        )
        if await present.acount() == len(units):
            return None
        # pulpcore.plugin.tasking loads models on import, so it cannot load with this module.
        from pulpcore.plugin.tasking import aadd_and_remove, adispatch

        body = {"repository_pk": self.pk, "add_content_units": units, "remove_content_units": []}
        task: Task = await adispatch(
            aadd_and_remove, kwargs=body, exclusive_resources=[self], immediate=True
        )
        return task

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            ("sync_tofurepository", "Can start a sync task"),
            ("modify_tofurepository", "Can modify content of the repository"),
            ("repair_tofurepository", "Can repair repository versions"),
            ("manage_roles_tofurepository", "Can manage roles on tofu repositories"),
        ]


class TofuDistribution(Distribution, AutoAddObjPermsMixin):
    """Serves the provider network mirror protocol below ``MIRROR_PATH_PREFIX<base_path>/``."""

    TYPE = "tofu"  # type: ignore[assignment]

    # Namespaces served by this distribution accept published releases into its
    # repository. A distribution with a remote refuses uploads.
    allow_uploads = models.BooleanField(default=False)

    def mirror_url(self) -> URL:
        """The network mirror's URL, ending in ``/``; relative when CONTENT_ORIGIN is unset.

        Same origin handling as pulpcore's ``BaseURLField``.
        """
        origin = URL(cast("str | None", settings.CONTENT_ORIGIN) or "")
        prefix = (
            origin.join(URL(MIRROR_PATH_PREFIX)) if origin.absolute else URL(MIRROR_PATH_PREFIX)
        )
        domain = [self.pulp_domain.name] if settings.DOMAIN_ENABLED else []
        # joinpath splits base_path at its slashes into segments.
        return prefix.joinpath(*domain, self.base_path, "")

    def served_repository(self) -> "tuple[TofuRepository | None, RepositoryVersion | None]":
        """The repository and the version of it to serve: the pinned one, or else the latest.

        pulpcore 3.105 has no ``get_repository_publication_and_version`` to call instead.
        """
        if self.repository_version is not None:
            return self.repository_version.repository.cast(), self.repository_version
        if self.repository is not None:
            repository: TofuRepository = self.repository.cast()
            return repository, repository.latest_version()
        return None, None

    @override
    def content_handler(self, path: str) -> web.Response:  # pyright: ignore[reportIncompatibleMethodOverride]
        # The generic content route would proxy arbitrary paths to the remote.
        return web.Response(
            status=404, text=f"OpenTofu mirrors are served below {self.mirror_url().path}\n"
        )

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            ("manage_roles_tofudistribution", "Can manage roles on tofu distributions"),
        ]


class TofuSigningService(SigningService):
    """Signs a provider release's ``SHA256SUMS`` with a binary detached signature.

    The script receives the path of a ``SHA256SUMS`` file and prints
    ``{"file": "<that path>", "signature": "<path of the signature>"}``. OpenTofu reads
    only binary signatures, so an ASCII-armored one fails validation.
    """

    @override
    def validate(self) -> None:
        """Sign test data and check the signature as OpenTofu would.

        Raises:
            RuntimeError: The script's answer is malformed, the signature is armored, or
                it does not verify against the service's public key.
        """
        with tempfile.TemporaryDirectory(dir=settings.WORKING_DIRECTORY) as directory:
            sums = Path(directory) / "SHA256SUMS"
            sums.write_bytes(
                f"{'0' * 64}  terraform-provider-test_0.0.0_linux_amd64.zip\n".encode()
            )
            signature = self.sign_sums(sums, Path(directory))
            try:
                signer = verify_sha256sums(sums.read_bytes(), signature, [self.public_key])
            except SignatureError as exc:
                raise RuntimeError(
                    f"the signing service's signature does not verify: {exc}"
                ) from exc
            if signer.fingerprint != parse_fingerprint(self.pubkey_fingerprint):
                raise RuntimeError("the signing service signed with a key other than its own")

    def sign_sums(self, sums: Path, working_directory: Path) -> bytes:
        """The binary detached signature the script makes for ``sums``.

        Raises:
            RuntimeError: The script's answer is malformed or the signature is armored.
        """
        answer = self.sign(str(sums), env_vars={"PULP_TEMP_WORKING_DIR": str(working_directory)})
        path = answer.get("signature") if isinstance(answer, dict) else None
        if not isinstance(path, str):
            raise RuntimeError("the signing service did not report a 'signature' path")
        signature = Path(path).read_bytes()
        if signature.lstrip().startswith(b"-----BEGIN"):
            raise RuntimeError("the signing service made an ASCII-armored signature")
        return signature

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"


class TofuNamespace(BaseModel, AutoAddObjPermsMixin):
    """A registry namespace: the owner of every provider and module published under it.

    The registry answers ``<namespace>/...`` requests from ``distribution``'s repository.
    ``content_hostname`` is the origin hostname of the content served; empty means
    content published to this Pulp, whose origin is ``TOFU_REGISTRY_HOSTNAME``. A
    ``private`` namespace answers only callers with ``view_tofunamespace`` on it.
    Releases published to the namespace must be signed by a key in ``keyring``, unless
    they arrive unsigned and ``signing_service`` signs them. Without ``require_signatures``,
    a release that is neither is stored unsigned, and only the network mirror serves it.
    """

    name = models.TextField()
    pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)
    distribution = models.ForeignKey(
        TofuDistribution, null=True, on_delete=models.SET_NULL, related_name="namespaces"
    )
    # pulpcore's keyring repository; pulpcore.plugin does not export the model.
    keyring = models.ForeignKey(
        "core.OpenPGPKeyring", null=True, on_delete=models.SET_NULL, related_name="tofu_namespaces"
    )
    signing_service = models.ForeignKey(
        TofuSigningService, null=True, on_delete=models.SET_NULL, related_name="namespaces"
    )
    content_hostname = models.TextField(blank=True, default="")
    private = models.BooleanField(default=False)
    require_signatures = models.BooleanField(default=True)

    def armored_keys(self) -> list[str]:
        """The ASCII-armored public keys in the keyring's latest version."""
        if self.keyring is None:
            return []
        return [armored for _, armored in _keyring_keys(self.keyring)]

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("name", "pulp_domain")
        permissions = [
            ("manage_roles_tofunamespace", "Can manage roles on tofu namespaces"),
            ("publish_tofunamespace", "Can publish providers and modules to the namespace"),
        ]


TokenScope = Literal["read", "update", "publish"]
# Each scope covers the ones before it.
TOKEN_SCOPES: tuple[TokenScope, ...] = ("read", "update", "publish")


class TofuToken(BaseModel):
    """A user's bearer token for the registry, as OpenTofu sends ``TF_TOKEN_<host>``.

    The token acts as its user, narrowed to ``namespaces`` and to ``scope``: ``read``
    reads them, ``update`` also publishes new versions of providers and modules they
    already serve, ``publish`` also publishes new names. Only a SHA-256 digest of the
    secret is stored; the secret is high-entropy, so a slow hash adds nothing.
    ``prefix`` is public and finds the row.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tofu_tokens"
    )
    name = models.TextField()
    prefix = models.CharField(max_length=16, unique=True)
    digest = models.CharField(max_length=64)
    scope = models.TextField(choices=[(s, s) for s in TOKEN_SCOPES])
    namespaces = models.ManyToManyField(TofuNamespace, related_name="tokens")
    expires_at = models.DateTimeField(null=True)
    last_used_at = models.DateTimeField(null=True)

    def allows(self, namespace: TofuNamespace, scope: TokenScope) -> bool:
        """Whether the token covers ``scope`` on ``namespace``."""
        held = TOKEN_SCOPES.index(self.scope) if self.scope in TOKEN_SCOPES else -1
        if held < TOKEN_SCOPES.index(scope):
            return False
        return self.namespaces.filter(pk=namespace.pk).exists()

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
