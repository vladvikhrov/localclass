"""Криптографическая личность узла (ТЗ 4): Ed25519, device_id = SHA-256(public key), TOFU.

Рядом с ключом подписи лежит X25519-ключ для личных сообщений (dm.key): Ed25519 в cryptography в X25519
не конвертируется, а публикуется ключ в подписанном USER_JOINED — подменить его нельзя.
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey


def fingerprint(public_key_raw: bytes) -> str:
    """device_id / отпечаток: hex SHA-256 от 32 байт публичного ключа."""
    return hashlib.sha256(public_key_raw).hexdigest()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _raw_public(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _write_secret(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


class Identity:
    def __init__(self, private_key: Ed25519PrivateKey, enc_key: X25519PrivateKey | None = None):
        self._priv = private_key
        self.public_key_raw: bytes = _raw_public(private_key)
        self.device_id: str = fingerprint(self.public_key_raw)
        self.enc_key = enc_key or X25519PrivateKey.generate()
        self.enc_public_raw: bytes = _raw_public(self.enc_key)

    @property
    def enc_public_b64(self) -> str:
        return b64(self.enc_public_raw)

    @property
    def public_key_b64(self) -> str:
        return b64(self.public_key_raw)

    @property
    def short_id(self) -> str:
        return self.device_id[:8]

    def sign(self, data: bytes) -> bytes:
        return self._priv.sign(data)

    @staticmethod
    def verify(public_key_raw: bytes, signature: bytes, data: bytes) -> bool:
        try:
            Ed25519PublicKey.from_public_bytes(public_key_raw).verify(signature, data)
            return True
        except (InvalidSignature, ValueError):
            return False

    @classmethod
    def load_or_create(cls, key_file: Path) -> "Identity":
        """Первый запуск — генерируем ключи. Приватные ключи никогда не покидают ПК."""
        return cls(cls._load_key(key_file, Ed25519PrivateKey), cls._load_key(key_file.with_name("dm.key"), X25519PrivateKey))

    @staticmethod
    def _load_key(path: Path, kind):
        if path.exists():
            priv = serialization.load_pem_private_key(path.read_bytes(), password=None)
            if not isinstance(priv, kind):
                raise ValueError(f"{path.name}: неверный тип ключа")
            return priv
        priv = kind.generate()
        _write_secret(path, priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        return priv
