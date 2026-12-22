#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

"""Ed25519 release-bundle signing and verification (SEC-01)."""

from __future__ import annotations

import hashlib
import logging

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from django.db import IntegrityError, OperationalError, transaction

from Common.encryption import decrypt_credential, encrypt_credential

logger = logging.getLogger(__name__)


def generate_signing_keypair() -> tuple[str, str]:
    """Generate an Ed25519 keypair, returning ``(encrypted_private_key, public_key_pem)``.

    The private key is encrypted at rest via ``Common.encryption.encrypt_credential``
    and never persisted in plaintext.
    """
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    encrypted_private = encrypt_credential(private_pem)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return encrypted_private, public_pem


def public_key_fingerprint(public_key_pem: str) -> str:
    """Return canonical lowercase SHA-256 hex digest of the Ed25519 public key PEM."""
    if not isinstance(public_key_pem, str) or not public_key_pem:
        raise ValueError("public_key_pem must be a non-empty string")
    return hashlib.sha256(public_key_pem.encode("utf-8")).hexdigest()


def sign_manifest_bytes(encrypted_private_key: str, manifest_bytes: bytes) -> bytes:
    """Decrypt the Ed25519 private key and sign the exact ``manifest.json`` bytes."""
    if not isinstance(manifest_bytes, (bytes, bytearray)):
        raise TypeError("manifest_bytes must be bytes")
    private_pem = decrypt_credential(encrypted_private_key)
    loaded = serialization.load_pem_private_key(
        private_pem.encode("utf-8"),
        password=None,
    )
    if not isinstance(loaded, Ed25519PrivateKey):
        raise TypeError("Decrypted signing key is not an Ed25519 private key")
    return loaded.sign(bytes(manifest_bytes))


def verify_manifest_signature(
    public_key_pem: str,
    manifest_bytes: bytes,
    signature_bytes: bytes,
) -> bool:
    """Verify an Ed25519 signature over the exact ``manifest.json`` bytes."""
    try:
        if not public_key_pem or not isinstance(manifest_bytes, (bytes, bytearray)):
            return False
        if not isinstance(signature_bytes, (bytes, bytearray)) or len(signature_bytes) != 64:
            return False
        loaded = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
        if not isinstance(loaded, Ed25519PublicKey):
            return False
        loaded.verify(bytes(signature_bytes), bytes(manifest_bytes))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def get_or_create_signing_state():
    """Return the singleton ``DecisionReleaseState`` row (pk=1), creating it atomically if absent."""
    from PipelineManager.models import DecisionReleaseState

    existing = DecisionReleaseState.objects.filter(pk=1).first()
    if existing is not None:
        return existing

    encrypted_private, public_pem = generate_signing_keypair()
    fp = public_key_fingerprint(public_pem)
    for attempt in range(8):
        try:
            with transaction.atomic():
                state, _created = DecisionReleaseState.objects.get_or_create(
                    pk=1,
                    defaults={
                        "encrypted_private_key": encrypted_private,
                        "public_key": public_pem,
                        "public_key_sha256": fp,
                        "current_release_seq": 0,
                    },
                )
                return state
        except (IntegrityError, OperationalError):
            existing = DecisionReleaseState.objects.filter(pk=1).first()
            if existing is not None:
                return existing
            if attempt == 7:
                raise
    return DecisionReleaseState.objects.get(pk=1)
