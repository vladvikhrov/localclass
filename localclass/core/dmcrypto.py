"""Сквозное шифрование личных сообщений (docs/SECURITY_DESIGN.md, П1).

Личное сообщение остаётся обычным событием журнала: его пересылают все узлы урока (иначе в векторе
синхронизации появится дыра и пропадёт доставка офлайн-адресату), но прочитать его могут только двое.

Схема: текст шифруется случайным ключом сообщения (ChaCha20-Poly1305), а ключ сообщения оборачивается
для получателя и для отправителя: X25519(эфемерный ключ, ключ участника) → HKDF-SHA256 → ChaCha20-Poly1305.
Отправитель тоже в списке: его лента строится из того же журнала. AAD связывает шифротекст с message_id,
отправителем и получателем — вставить его в другое событие нельзя.
"""
from __future__ import annotations

import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .identity import b64, unb64

ALG = "x25519-hkdf-sha256-chacha20poly1305-v1"
_ZERO_NONCE = bytes(12)   # ключ обёртки уникален для пары (эфемерный ключ, участник) — нулевой nonce безопасен


def _aad(message_id: str, sender: str, to: str) -> bytes:
    return f"localclass-dm-v1|{message_id}|{sender}|{to}".encode()


def _kek(shared: bytes, eph_pub: bytes, member_pub: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"localclass-dm-kek-v1" + eph_pub + member_pub).derive(shared)


def seal(text: str, message_id: str, sender: str, to: str, keys: dict[str, str]) -> dict[str, Any]:
    """keys — {device_id: X25519 public key (b64)} всех, кто должен прочитать (получатель и отправитель)."""
    aad = _aad(message_id, sender, to)
    ck = ChaCha20Poly1305.generate_key()
    nonce = os.urandom(12)
    ct = ChaCha20Poly1305(ck).encrypt(nonce, json.dumps({"text": text}, ensure_ascii=False).encode(), aad)
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    wrapped = {}
    for device_id, pub_b64 in keys.items():
        pub = unb64(pub_b64)
        kek = _kek(eph.exchange(X25519PublicKey.from_public_bytes(pub)), eph_pub, pub)
        wrapped[device_id] = b64(ChaCha20Poly1305(kek).encrypt(_ZERO_NONCE, ck, aad))
    return {"alg": ALG, "eph": b64(eph_pub), "nonce": b64(nonce), "keys": wrapped, "ct": b64(ct)}


def open_sealed(enc: Any, message_id: str, sender: str, to: str, my_id: str,
                my_key: X25519PrivateKey) -> str | None:
    """Текст сообщения или None (сообщение не нам, повреждено или подменено)."""
    try:
        if not isinstance(enc, dict) or enc.get("alg") != ALG or my_id not in enc.get("keys", {}):
            return None
        aad = _aad(message_id, sender, to)
        eph_pub = unb64(enc["eph"])
        my_pub = my_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        kek = _kek(my_key.exchange(X25519PublicKey.from_public_bytes(eph_pub)), eph_pub, my_pub)
        ck = ChaCha20Poly1305(kek).decrypt(_ZERO_NONCE, unb64(enc["keys"][my_id]), aad)
        body = json.loads(ChaCha20Poly1305(ck).decrypt(unb64(enc["nonce"]), unb64(enc["ct"]), aad))
        return str(body["text"])
    except (InvalidTag, ValueError, KeyError, TypeError):
        return None
