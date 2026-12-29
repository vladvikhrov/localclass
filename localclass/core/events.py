"""Модель события (ТЗ 8). Событие — единственный объект, передаваемый между узлами (кроме содержимого файлов).

Событие подписывает автор (Ed25519, docs/SECURITY_DESIGN.md П0): узлы пересылают чужие события, и без подписи
любой мог бы написать от чужого имени. Содержимое (текст, URL, шифротекст личного сообщения) подписывается
через content_hash, а не напрямую: удаление затирает содержимое в журнале, и подпись должна это пережить.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .identity import Identity, b64, fingerprint, unb64

EVENT_VERSION = 1


class EventType:
    MESSAGE_CREATED = "MESSAGE_CREATED"
    MESSAGE_DELETED = "MESSAGE_DELETED"
    LINK_VISIBILITY = "LINK_VISIBILITY"
    LINK_CREATED = "LINK_CREATED"
    LINK_DELETED = "LINK_DELETED"
    FILE_OFFERED = "FILE_OFFERED"
    FILE_COMPLETED = "FILE_COMPLETED"
    FILE_FAILED = "FILE_FAILED"
    FILE_DELETED = "FILE_DELETED"
    USER_JOINED = "USER_JOINED"
    USER_LEFT = "USER_LEFT"
    PEER_CONNECTED = "PEER_CONNECTED"        # локальные (не реплицируются), только журнал событий
    PEER_DISCONNECTED = "PEER_DISCONNECTED"
    CHANNEL_CREATED = "CHANNEL_CREATED"
    CHANNEL_CLOSED = "CHANNEL_CLOSED"
    SESSION_CREATED = "SESSION_CREATED"
    SESSION_CLOSED = "SESSION_CLOSED"
    PERMISSIONS_UPDATED = "PERMISSIONS_UPDATED"
    TEACHER_GRANT = "TEACHER_GRANT"          # преподаватель выдаёт права второму ноутбуку (после проверки PIN)

    # Поля-содержимое: затираются при удалении, в подпись входят через content_hash
    CONTENT_FIELDS = {MESSAGE_CREATED: ("text", "enc"), LINK_CREATED: ("url", "title")}

    LOCAL_ONLY = {PEER_CONNECTED, PEER_DISCONNECTED}
    KNOWN = {
        MESSAGE_CREATED, MESSAGE_DELETED, LINK_CREATED, LINK_DELETED, LINK_VISIBILITY, FILE_OFFERED, FILE_COMPLETED,
        FILE_FAILED, FILE_DELETED, USER_JOINED, USER_LEFT, CHANNEL_CREATED, CHANNEL_CLOSED,
        SESSION_CREATED, SESSION_CLOSED, PERMISSIONS_UPDATED, TEACHER_GRANT,
    }


def quick_link_key(session_id: str, url: str) -> str:
    """Один ключ для всех повторов адреса в уроке, без копии URL в командах."""
    return hashlib.sha256(f"{session_id}\0{url}".encode()).hexdigest()


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Event:
    event_id: str
    device_id: str
    device_seq: int
    lamport: int
    timestamp: float          # только для показа человеку; в логике не участвует
    type: str
    payload: dict[str, Any]
    session_id: str
    version: int = EVENT_VERSION
    extra: dict[str, Any] = field(default_factory=dict)  # неизвестные поля — сохраняем, не падаем
    pk: str = ""              # публичный ключ автора (b64); device_id == SHA-256(pk)
    sig: str = ""             # Ed25519 автора над signing_bytes()

    REQUIRED = ("event_id", "device_id", "device_seq", "lamport", "type", "payload", "session_id")

    def to_dict(self) -> dict[str, Any]:
        d = {
            "version": self.version,
            "event_id": self.event_id,
            "device_id": self.device_id,
            "device_seq": self.device_seq,
            "lamport": self.lamport,
            "timestamp": self.timestamp,
            "type": self.type,
            "payload": self.payload,
            "session_id": self.session_id,
        }
        if self.sig:
            d["pk"] = self.pk
            d["sig"] = self.sig
        d.update(self.extra)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Event":
        for k in cls.REQUIRED:
            if k not in d:
                raise ValueError(f"event: отсутствует поле {k}")
        if not isinstance(d["payload"], dict):
            raise ValueError("event: payload должен быть объектом")
        for k in ("device_seq", "lamport"):
            if not isinstance(d[k], int) or isinstance(d[k], bool) or d[k] < 0 or d[k] > 2 ** 53:
                raise ValueError(f"event: некорректное значение {k}")
        known = {"version", "event_id", "device_id", "device_seq", "lamport", "timestamp", "type",
                 "payload", "session_id", "pk", "sig"}
        return cls(
            event_id=str(d["event_id"]),
            device_id=str(d["device_id"]),
            device_seq=int(d["device_seq"]),
            lamport=int(d["lamport"]),
            timestamp=float(d.get("timestamp") or time.time()),
            type=str(d["type"]),
            payload=d["payload"],
            session_id=str(d["session_id"]),
            version=int(d.get("version", EVENT_VERSION)),
            extra={k: v for k, v in d.items() if k not in known},
            pk=str(d.get("pk") or ""),
            sig=str(d.get("sig") or ""),
        )

    @property
    def sort_key(self) -> tuple[int, str, str]:
        """Порядок отображения: (lamport, device_id, event_id) — ТЗ 8.2."""
        return (self.lamport, self.device_id, self.event_id)


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def content_hash(etype: str, payload: dict[str, Any]) -> str:
    fields = EventType.CONTENT_FIELDS.get(etype, ())
    return hashlib.sha256(_canonical({f: payload[f] for f in fields if f in payload})).hexdigest()


def signing_bytes(ev: Event) -> bytes:
    content = EventType.CONTENT_FIELDS.get(ev.type, ())
    payload = {k: v for k, v in ev.payload.items() if k not in content and k != "redacted"}
    return b"localclass-event-v1\0" + _canonical({
        "version": ev.version, "event_id": ev.event_id, "device_id": ev.device_id, "device_seq": ev.device_seq,
        "lamport": ev.lamport, "timestamp": ev.timestamp, "type": ev.type, "session_id": ev.session_id,
        "payload": payload,
    })


def sign_event(ev: Event, identity: Identity) -> None:
    if ev.type in EventType.CONTENT_FIELDS:
        ev.payload["content_hash"] = content_hash(ev.type, ev.payload)
    ev.pk = identity.public_key_b64
    ev.sig = b64(identity.sign(signing_bytes(ev)))


def verify_event(ev: Event) -> str | None:
    """None — событие подлинное; иначе причина отказа."""
    if not ev.sig or not ev.pk:
        return "событие без подписи"
    try:
        pk, sig = unb64(ev.pk), unb64(ev.sig)
    except ValueError:
        return "некорректная подпись"
    if len(pk) != 32 or fingerprint(pk) != ev.device_id:
        return "ключ не принадлежит автору"
    if not Identity.verify(pk, sig, signing_bytes(ev)):
        return "подпись не сходится"
    if ev.type in EventType.CONTENT_FIELDS and not ev.payload.get("redacted"):
        if ev.payload.get("content_hash") != content_hash(ev.type, ev.payload):
            return "содержимое не совпадает с подписанным"
    return None
