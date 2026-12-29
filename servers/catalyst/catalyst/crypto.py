import base64
import hashlib
import hmac
import json
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.db import models

PREFIX = "enc:v1:"


def _key_bytes() -> bytes:
    raw = settings.FIELD_ENCRYPTION_KEY
    key = bytes.fromhex(raw) if len(raw) == 64 else base64.urlsafe_b64decode(raw)
    if len(key) != 32:
        raise ValueError("FIELD_ENCRYPTION_KEY must decode to 32 bytes (AES-256).")
    return key


def _hmac_key_bytes() -> bytes:
    raw = settings.FIELD_HMAC_KEY
    return bytes.fromhex(raw) if len(raw) == 64 else raw.encode("utf-8")


def hmac_lookup(value: str | None) -> str:
    """Deterministic keyed hash for exact-match lookups and unique constraints."""
    if not value:
        return ""
    normalised = value.strip().lower().encode("utf-8")
    return hmac.new(_hmac_key_bytes(), normalised, hashlib.sha256).hexdigest()


def encrypt_str(plaintext: str, aad: bytes = b"") -> str:
    if plaintext.startswith(PREFIX):
        return plaintext
    nonce = os.urandom(12)
    ct = AESGCM(_key_bytes()).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return PREFIX + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_str(value: str, aad: bytes = b"") -> str:
    if not value.startswith(PREFIX):
        # Legacy unencrypted row before backfill completes.
        return value
    blob = base64.urlsafe_b64decode(value[len(PREFIX):].encode("ascii"))
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(_key_bytes()).decrypt(nonce, ct, aad).decode("utf-8")


class EncryptedTextField(models.TextField):
    """AES-256-GCM encrypted text stored as a prefixed base64 string."""

    def _aad(self) -> bytes:
        return f"{self.model._meta.label_lower}.{self.name}".encode("utf-8") if hasattr(self, "model") else b""

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if value is None or value == "":
            return value
        return encrypt_str(str(value), self._aad())

    def from_db_value(self, value, expression, connection):
        if value is None or value == "":
            return value
        return decrypt_str(value, self._aad())

    def to_python(self, value):
        if value is None or value == "":
            return value
        if isinstance(value, str) and value.startswith(PREFIX):
            return decrypt_str(value, self._aad())
        return value


class EncryptedJSONField(models.TextField):
    """AES-256-GCM encrypted JSON (dicts/lists) stored as a prefixed base64 string."""

    def _aad(self) -> bytes:
        return f"{self.model._meta.label_lower}.{self.name}".encode("utf-8") if hasattr(self, "model") else b""

    def get_prep_value(self, value):
        if value is None:
            return None
        if isinstance(value, str) and value.startswith(PREFIX):
            return value
        encoded = json.dumps(value, separators=(",", ":"), default=str)
        return encrypt_str(encoded, self._aad())

    def from_db_value(self, value, expression, connection):
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            return value
        if value.startswith(PREFIX):
            return json.loads(decrypt_str(value, self._aad()))
        # Legacy plain JSON text before backfill completes.
        return json.loads(value)

    def to_python(self, value):
        if value is None or not isinstance(value, str):
            return value
        if value.startswith(PREFIX):
            return json.loads(decrypt_str(value, self._aad()))
        return json.loads(value)
