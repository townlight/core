"""Signed publication manifests for Townlight portals.

A signed publication manifest states that a particular publisher key signed a
specific portal publication: one city, one stream, one revision, a sequence
number, and the SHA-256 hash of every file in the publication. A portal that
holds the publisher's public key can then refuse a manifest that is unsigned,
signed by an unknown or revoked key, out of sequence, or for another city or
stream.

The signed payload is canonical JSON built with the same rules as the audit
checkpoint payloads, and the key id rule matches
:func:`townlight_core.audit.checkpoint._key_id_for_public_key` (first 16 hex
characters of SHA-256 over the raw public key). The models are storage-neutral:
no database, network, or filesystem state is kept here.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator

from townlight_core.audit.checkpoint import _key_id_for_public_key
from townlight_core.audit.primitives import (
    _canonical_json,
    _canonicalize,
    _require_timezone,
)
from townlight_core.connectors.manifest import _sha256_file

PUBLICATION_MANIFEST_FORMAT = "townlight-publication-manifest/1"

_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


class PublicationManifestError(ValueError):
    """Raised when a signed publication manifest does not verify."""


class PublicationFile(BaseModel):
    """A file entry: relative path plus the SHA-256 of its bytes."""

    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str

    @field_validator("path")
    @classmethod
    def _validate_relative_path(cls, value: str) -> str:
        cleaned = value.replace("\\", "/").strip()
        if not cleaned:
            raise ValueError("path must not be blank")
        candidate = Path(cleaned)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError("path must be a relative path within the publication")
        return cleaned

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not _SHA256_RE.fullmatch(cleaned):
            raise ValueError("sha256 must be a 64-character lowercase hex digest")
        return cleaned


class SignedPublicationManifest(BaseModel):
    """One signed portal publication, bound to city, stream, revision, sequence."""

    model_config = ConfigDict(extra="forbid")

    format: str = PUBLICATION_MANIFEST_FORMAT
    city_id: str = Field(min_length=1)
    stream: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    created_at: datetime
    files: list[PublicationFile] = Field(min_length=1)
    key_id: str = Field(min_length=16, max_length=16)
    signature: str

    @field_validator("created_at")
    @classmethod
    def _validate_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "created_at must include a time zone (e.g. tzinfo=UTC)"
            )
        return value

    @field_validator("format")
    @classmethod
    def _validate_format(cls, value: str) -> str:
        if value != PUBLICATION_MANIFEST_FORMAT:
            raise ValueError(f"unsupported publication manifest format {value!r}")
        return value

    @field_validator("city_id", "stream", "revision")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("field must not be blank")
        return cleaned

    @field_validator("files")
    @classmethod
    def _validate_unique_paths(cls, value: list[PublicationFile]) -> list[PublicationFile]:
        paths = [file.path for file in value]
        duplicates = sorted({path for path in paths if paths.count(path) > 1})
        if duplicates:
            raise ValueError(f"duplicate file paths: {', '.join(duplicates)}")
        return value


def _manifest_payload(manifest: SignedPublicationManifest) -> dict[str, Any]:
    """Return the signed portion of ``manifest`` (every field but signature)."""

    payload = manifest.model_dump(mode="python", exclude={"signature"})
    return _canonicalize(payload)


def sign_manifest(
    *,
    city_id: str,
    stream: str,
    revision: str,
    sequence: int,
    files: Sequence[PublicationFile | Mapping[str, str] | str],
    private_key: Ed25519PrivateKey,
    created_at: datetime | None = None,
    base_path: str | Path | None = None,
) -> SignedPublicationManifest:
    """Build and sign a publication manifest.

    ``files`` may be :class:`PublicationFile` entries, ``{"path", "sha256"}``
    mappings, or relative paths (hashed from ``base_path`` when given).
    """

    if not isinstance(private_key, Ed25519PrivateKey):
        raise TypeError("private_key must be an Ed25519PrivateKey")

    entries: list[PublicationFile] = []
    for item in files:
        if isinstance(item, PublicationFile):
            entries.append(item)
        elif isinstance(item, Mapping):
            entries.append(PublicationFile.model_validate(dict(item)))
        elif isinstance(item, (str, Path)):
            if base_path is None:
                raise PublicationManifestError(
                    f"a base_path is required to hash file {item!r}"
                )
            file_path = Path(base_path) / str(item)
            if not file_path.is_file():
                raise PublicationManifestError(f"publication file is missing: {item}")
            entries.append(PublicationFile(path=str(item), sha256=_sha256_file(file_path)))
        else:
            raise TypeError("files must contain PublicationFile, mapping, or path entries")
    if not entries:
        raise PublicationManifestError("a publication manifest needs at least one file")

    if created_at is None:
        created_at = datetime.now(UTC)
    try:
        _require_timezone(created_at)
    except ValueError as exc:
        raise ValueError(
            "manifest created_at must include a time zone (e.g. tzinfo=UTC)"
        ) from exc

    unsigned = SignedPublicationManifest(
        city_id=city_id,
        stream=stream,
        revision=revision,
        sequence=sequence,
        created_at=created_at,
        files=entries,
        key_id=_key_id_for_public_key(private_key.public_key()),
        signature="",
    )
    signature = private_key.sign(_canonical_json(_manifest_payload(unsigned)).encode("utf-8"))
    return unsigned.model_copy(
        update={"signature": base64.b64encode(signature).decode("ascii")}
    )


def verify_manifest(
    manifest: SignedPublicationManifest,
    trusted_keys: Mapping[str, Ed25519PublicKey],
    *,
    city_id: str,
    stream: str,
    last_sequence: int,
    revoked_key_ids: Sequence[str] = (),
    base_path: str | Path | None = None,
) -> None:
    """Verify a signed publication manifest or raise :class:`PublicationManifestError`.

    Checks, in order: the key id is trusted and not revoked, the signature
    matches the canonical payload, the city and stream match, the sequence is
    exactly ``last_sequence + 1``, and (when ``base_path`` is given) every file
    exists with the recorded SHA-256.
    """

    if not isinstance(manifest, SignedPublicationManifest):
        raise TypeError("manifest must be a SignedPublicationManifest")

    if manifest.key_id in set(revoked_key_ids):
        raise PublicationManifestError(
            f"publication manifest key {manifest.key_id!r} has been revoked"
        )

    public_key = trusted_keys.get(manifest.key_id)
    if public_key is None:
        raise PublicationManifestError(
            f"publication manifest key {manifest.key_id!r} is not trusted"
        )
    if not isinstance(public_key, Ed25519PublicKey):
        raise TypeError("trusted_keys values must be Ed25519PublicKey instances")
    if _key_id_for_public_key(public_key) != manifest.key_id:
        raise PublicationManifestError(
            f"trusted key {manifest.key_id!r} does not match the public key it maps to"
        )

    try:
        signature = base64.b64decode(manifest.signature, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PublicationManifestError(
            "publication manifest signature is not valid base64"
        ) from exc

    try:
        public_key.verify(
            signature,
            _canonical_json(_manifest_payload(manifest)).encode("utf-8"),
        )
    except InvalidSignature as exc:
        raise PublicationManifestError(
            "publication manifest signature does not match its payload or public key"
        ) from exc

    if manifest.city_id != city_id:
        raise PublicationManifestError(
            f"publication manifest is for city {manifest.city_id!r}, expected {city_id!r}"
        )
    if manifest.stream != stream:
        raise PublicationManifestError(
            f"publication manifest is for stream {manifest.stream!r}, expected {stream!r}"
        )

    expected_sequence = last_sequence + 1
    if manifest.sequence != expected_sequence:
        raise PublicationManifestError(
            f"publication manifest sequence {manifest.sequence} is not the expected "
            f"{expected_sequence} (last accepted sequence was {last_sequence})"
        )

    if base_path is not None:
        root = Path(base_path)
        for file_entry in manifest.files:
            file_path = root / file_entry.path
            if not file_path.is_file():
                raise PublicationManifestError(
                    f"publication file is missing: {file_entry.path}"
                )
            actual = _sha256_file(file_path)
            if actual != file_entry.sha256:
                raise PublicationManifestError(
                    f"publication checksum mismatch for {file_entry.path}: "
                    f"expected {file_entry.sha256}, got {actual}"
                )


class KeyRing:
    """Plain in-memory set of publication keys with revocations.

    No storage or persistence is provided; callers own how a ring is saved.
    """

    def __init__(self) -> None:
        self._keys: dict[str, Ed25519PublicKey] = {}
        self._revocations: dict[str, dict[str, Any]] = {}

    def add_key(self, public_key: Ed25519PublicKey) -> str:
        """Add ``public_key`` and return its key id."""

        if not isinstance(public_key, Ed25519PublicKey):
            raise TypeError("public_key must be an Ed25519PublicKey")
        key_id = _key_id_for_public_key(public_key)
        self._keys[key_id] = public_key
        self._revocations.pop(key_id, None)
        return key_id

    def revoke_key(self, key_id: str, *, reason: str, at: datetime) -> None:
        """Revoke ``key_id`` with a reason and a timezone-aware time."""

        if key_id not in self._keys:
            raise KeyError(f"unknown key id {key_id!r}")
        cleaned = reason.strip()
        if not cleaned:
            raise ValueError("a revocation reason is required")
        _require_timezone(at)
        self._revocations[key_id] = {
            "reason": cleaned,
            "at": at.astimezone(UTC),
        }

    def active_keys(self) -> dict[str, Ed25519PublicKey]:
        """Return a copy of the trusted keys that are not revoked."""

        return {
            key_id: public_key
            for key_id, public_key in self._keys.items()
            if key_id not in self._revocations
        }

    def revoked_key_ids(self) -> tuple[str, ...]:
        """Return the revoked key ids in insertion order."""

        return tuple(self._revocations)

    def revocations(self) -> dict[str, dict[str, Any]]:
        """Return a copy of the revocation records (reason and time)."""

        return {
            key_id: dict(record) for key_id, record in self._revocations.items()
        }


__all__ = [
    "PUBLICATION_MANIFEST_FORMAT",
    "KeyRing",
    "PublicationFile",
    "PublicationManifestError",
    "SignedPublicationManifest",
    "sign_manifest",
    "verify_manifest",
]
