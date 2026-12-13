from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from townlight_core.audit.checkpoint import generate_keypair
from townlight_core.connectors.signed_manifest import (
    PUBLICATION_MANIFEST_FORMAT,
    KeyRing,
    PublicationFile,
    PublicationManifestError,
    SignedPublicationManifest,
    sign_manifest,
    verify_manifest,
)

CREATED_AT = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _signed(private_key: Ed25519PrivateKey, **overrides: object) -> SignedPublicationManifest:
    kwargs: dict[str, object] = {
        "city_id": "longmont",
        "stream": "meetings",
        "revision": "rev-1",
        "sequence": 1,
        "files": [PublicationFile(path="index.html", sha256=_sha256(b"<html></html>"))],
        "private_key": private_key,
        "created_at": CREATED_AT,
    }
    kwargs.update(overrides)
    return sign_manifest(**kwargs)


def _verify(
    manifest: SignedPublicationManifest,
    trusted_keys: dict,
    **overrides: object,
) -> None:
    kwargs: dict[str, object] = {
        "city_id": "longmont",
        "stream": "meetings",
        "last_sequence": 0,
    }
    kwargs.update(overrides)
    verify_manifest(manifest, trusted_keys, **kwargs)


def test_sign_and_verify_round_trip() -> None:
    private_key, public_key = generate_keypair()
    manifest = _signed(private_key)

    assert manifest.format == PUBLICATION_MANIFEST_FORMAT
    assert manifest.sequence == 1
    assert manifest.key_id == hashlib.sha256(
        public_key.public_bytes_raw()
    ).hexdigest()[:16]

    _verify(manifest, {manifest.key_id: public_key})


def test_bad_signature_is_refused() -> None:
    private_key, public_key = generate_keypair()
    manifest = _signed(private_key)

    tampered = manifest.model_copy(
        update={"signature": base64.b64encode(b"not-a-signature").decode("ascii")}
    )
    with pytest.raises(PublicationManifestError, match="signature"):
        _verify(tampered, {manifest.key_id: public_key})


def test_tampered_payload_is_refused() -> None:
    private_key, public_key = generate_keypair()
    manifest = _signed(private_key)

    tampered = manifest.model_copy(update={"revision": "rev-2"})
    with pytest.raises(PublicationManifestError, match="signature"):
        _verify(tampered, {manifest.key_id: public_key})


def test_unknown_key_id_is_refused() -> None:
    private_key, _ = generate_keypair()
    _, other_public = generate_keypair()
    manifest = _signed(private_key)

    with pytest.raises(PublicationManifestError, match="not trusted"):
        _verify(manifest, {"0123456789abcdef": other_public})


def test_revoked_key_id_is_refused() -> None:
    private_key, public_key = generate_keypair()
    manifest = _signed(private_key)

    with pytest.raises(PublicationManifestError, match="revoked"):
        _verify(
            manifest,
            {manifest.key_id: public_key},
            revoked_key_ids=[manifest.key_id],
        )


def test_wrong_city_is_refused() -> None:
    private_key, public_key = generate_keypair()
    manifest = _signed(private_key, city_id="boulder")

    with pytest.raises(PublicationManifestError, match="city"):
        _verify(manifest, {manifest.key_id: public_key})


def test_wrong_stream_is_refused() -> None:
    private_key, public_key = generate_keypair()
    manifest = _signed(private_key, stream="agendas")

    with pytest.raises(PublicationManifestError, match="stream"):
        _verify(manifest, {manifest.key_id: public_key})


def test_out_of_sequence_manifest_is_refused() -> None:
    private_key, public_key = generate_keypair()
    manifest = _signed(private_key, sequence=2)

    with pytest.raises(PublicationManifestError, match="sequence"):
        _verify(manifest, {manifest.key_id: public_key}, last_sequence=0)


def test_file_hash_mismatch_is_refused(tmp_path) -> None:
    private_key, public_key = generate_keypair()
    (tmp_path / "index.html").write_bytes(b"changed after signing")
    manifest = _signed(private_key)

    with pytest.raises(PublicationManifestError, match="checksum mismatch"):
        _verify(manifest, {manifest.key_id: public_key}, base_path=tmp_path)


def test_matching_files_on_disk_verify(tmp_path) -> None:
    private_key, public_key = generate_keypair()
    payload = b"<html>portal</html>"
    (tmp_path / "index.html").write_bytes(payload)
    manifest = _signed(
        private_key,
        files=[PublicationFile(path="index.html", sha256=_sha256(payload))],
    )

    _verify(manifest, {manifest.key_id: public_key}, base_path=tmp_path)


def test_key_rotation_old_key_revoked_new_key_accepted() -> None:
    old_private, old_public = generate_keypair()
    new_private, new_public = generate_keypair()

    ring = KeyRing()
    old_id = ring.add_key(old_public)
    new_id = ring.add_key(new_public)
    ring.revoke_key(old_id, reason="rotated out", at=CREATED_AT + timedelta(days=1))

    assert old_id not in ring.active_keys()
    assert new_id in ring.active_keys()
    assert ring.revocations()[old_id]["reason"] == "rotated out"

    old_manifest = _signed(old_private, sequence=1)
    with pytest.raises(PublicationManifestError, match="revoked"):
        _verify(
            old_manifest,
            ring.active_keys(),
            last_sequence=0,
            revoked_key_ids=ring.revoked_key_ids(),
        )

    new_manifest = _signed(new_private, sequence=2)
    _verify(
        new_manifest,
        ring.active_keys(),
        last_sequence=1,
        revoked_key_ids=ring.revoked_key_ids(),
    )


def test_replay_of_old_sequence_is_refused() -> None:
    private_key, public_key = generate_keypair()
    trusted = {_signed(private_key).key_id: public_key}

    first = _signed(private_key, sequence=1)
    _verify(first, trusted, last_sequence=0)

    second = _signed(private_key, sequence=2)
    _verify(second, trusted, last_sequence=1)

    replay = _signed(private_key, sequence=1)
    with pytest.raises(PublicationManifestError, match="sequence"):
        _verify(replay, trusted, last_sequence=2)


def test_sign_manifest_hashes_files_from_base_path(tmp_path) -> None:
    private_key, public_key = generate_keypair()
    (tmp_path / "index.html").write_bytes(b"<html></html>")

    manifest = sign_manifest(
        city_id="longmont",
        stream="meetings",
        revision="rev-1",
        sequence=1,
        files=["index.html"],
        private_key=private_key,
        created_at=CREATED_AT,
        base_path=tmp_path,
    )

    assert manifest.files[0].sha256 == _sha256(b"<html></html>")
    _verify(manifest, {manifest.key_id: public_key}, base_path=tmp_path)


def test_naive_created_at_is_refused_by_manifest_model() -> None:
    with pytest.raises(ValidationError, match="time zone"):
        SignedPublicationManifest(
            city_id="longmont",
            stream="meetings",
            revision="rev-1",
            sequence=1,
            created_at=datetime(2026, 12, 3, 12, 0),
            files=[PublicationFile(path="index.html", sha256=_sha256(b"<html></html>"))],
            key_id="0123456789abcdef",
            signature="",
        )


def test_naive_created_at_is_refused_by_sign_manifest() -> None:
    private_key, _ = generate_keypair()

    with pytest.raises(ValueError, match="time zone"):
        _signed(private_key, created_at=datetime(2026, 12, 3, 12, 0))


def test_same_instant_in_two_zones_signs_identical_bytes() -> None:
    private_key, _ = generate_keypair()
    instant = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    in_utc = _signed(private_key, created_at=instant)
    in_plus_five = _signed(
        private_key, created_at=instant.astimezone(timezone(timedelta(hours=5)))
    )

    assert in_utc.created_at == in_plus_five.created_at
    assert in_utc.signature == in_plus_five.signature


def test_key_ring_revoking_unknown_key_raises() -> None:
    ring = KeyRing()
    with pytest.raises(KeyError):
        ring.revoke_key("0123456789abcdef", reason="nope", at=CREATED_AT)
