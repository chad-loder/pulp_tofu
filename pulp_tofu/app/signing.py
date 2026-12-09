"""Verification of provider ``SHA256SUMS`` documents and their detached OpenPGP signatures."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NewType

from pysequoia import Cert, Sig, verify

from .hashes import Sha256Hex, parse_sha256

# Lowercase hex fingerprint of an OpenPGP certificate's primary key.
Fingerprint = NewType("Fingerprint", str)

_SUMS_LINE = re.compile(r"^([0-9a-f]{64}) [ *]?(\S+)$")
# Archive names become stored paths and archive URLs, so only plain names are kept.
ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


class SignatureError(Exception):
    """A ``SHA256SUMS`` document is malformed, unsigned or not signed by an offered key."""


def parse_sha256sums(document: bytes) -> dict[str, Sha256Hex]:
    """Parse a ``sha256sum``-style document into ``{filename: sha256}``.

    Lines naming anything but a plain archive filename are skipped.

    Raises:
        SignatureError: A line is malformed or a filename repeats with a different digest.
    """
    try:
        text = document.decode("ascii")
    except UnicodeDecodeError as exc:
        raise SignatureError("SHA256SUMS is not ASCII") from exc
    sums: dict[str, Sha256Hex] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        match = _SUMS_LINE.match(line)
        digest = parse_sha256(match.group(1)) if match else None
        if match is None or digest is None:
            raise SignatureError(f"SHA256SUMS line {number} is malformed")
        filename = match.group(2)
        if not ARCHIVE_NAME.match(filename):
            continue
        if sums.setdefault(filename, digest) != digest:
            raise SignatureError(f"SHA256SUMS lists {filename} twice with different digests")
    return sums


def verify_sha256sums(
    document: bytes,
    signature: bytes,
    armored_keys: Sequence[str],
    *,
    trusted: frozenset[Fingerprint] | None = None,
) -> "Signer":
    """Verify a detached signature over ``document`` against any of ``armored_keys``.

    ``trusted``, when given, admits only certificates with those fingerprints, so an
    empty set admits none. Of several copies of one key, only the first is used.

    Returns:
        The certificate that verified the signature.

    Raises:
        SignatureError: No usable key was offered, or no key verifies.
    """
    certs: list[Cert] = []
    for armored in armored_keys:
        try:
            certs.extend(Cert.split_bytes(armored.encode()))
        except Exception as exc:  # pysequoia raises bare exceptions for parse failures.
            raise SignatureError("a signing key does not parse as OpenPGP") from exc
    # The first copy of each key wins, so a stripped copy offered later cannot shed the
    # revocations an earlier one carries.
    first: dict[str, Cert] = {}
    for cert in certs:
        first.setdefault(cert.fingerprint, cert)
    certs = list(first.values())
    if trusted is not None:
        certs = [cert for cert in certs if Fingerprint(cert.fingerprint) in trusted]
        if not certs:
            raise SignatureError("none of the offered signing keys is a trusted key")
    if not certs:
        raise SignatureError("no signing keys offered")
    try:
        sig = Sig.from_bytes(signature)
    except Exception as exc:  # pysequoia raises bare exceptions for parse failures.
        raise SignatureError("the signature does not parse as OpenPGP") from exc

    for cert in certs:
        if _verifies(document, sig, cert):
            return Signer(fingerprint=Fingerprint(cert.fingerprint), public_key=str(cert))
    raise SignatureError("the signature does not verify against the offered keys")


@dataclass(frozen=True, slots=True, kw_only=True)
class Trust:
    """The signing keys a remote accepts.

    With ``fingerprints`` None, any key the registry offers is accepted. Otherwise only
    those fingerprints are, and ``keys`` holds armored keys Pulp has for some of them,
    which verify even when the registry offers no key.
    """

    fingerprints: frozenset[Fingerprint] | None
    keys: tuple[str, ...] = ()

    def admits(self, fingerprint: str) -> bool:
        return self.fingerprints is None or fingerprint in self.fingerprints


@dataclass(frozen=True, slots=True, kw_only=True)
class Signer:
    """The certificate that verified a signature: its fingerprint and armored public key."""

    fingerprint: Fingerprint
    public_key: str

    @property
    def key_id(self) -> str:
        """The 16-digit uppercase key ID OpenTofu's registry protocol lists."""
        return self.fingerprint[-16:].upper()


def parse_fingerprint(value: str) -> Fingerprint | None:
    """``value`` as a 40- or 64-digit hex fingerprint, lowercased, or None."""
    compact = value.replace(" ", "").lower()
    if len(compact) in (40, 64) and all(c in "0123456789abcdef" for c in compact):
        return Fingerprint(compact)
    return None


def _verifies(document: bytes, sig: Sig, cert: Cert) -> bool:
    def store(_key_ids: list[str]) -> list[Cert]:
        return [cert]

    try:
        verify(bytes=document, store=store, signature=sig)
    except Exception:  # pysequoia raises bare exceptions for verification failures.
        return False
    return True
