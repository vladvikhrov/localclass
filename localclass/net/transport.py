"""Транспорт: length-prefix framing (4 байта big-endian + payload), TCP через asyncio (ТЗ 7.2).

Строковые разделители запрещены. Тот же фрейминг используется файловым соединением, где первый байт
полезной нагрузки — тип фрейма: 0x00 JSON-пакет, 0x01 бинарный чанк.

Channel — соединение после рукопожатия: каждый фрейм шифруется ChaCha20-Poly1305 ключом своего направления,
nonce — счётчик фреймов. Подмена, повтор, перестановка или потеря фрейма ломают тег → соединение закрывается.
"""
from __future__ import annotations

import asyncio
import struct
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from .protocol import ProtocolError, decode_packet, encode_packet

HEADER = struct.Struct("!I")
FRAME_JSON = b"\x00"
FRAME_BINARY = b"\x01"


class ConnectionClosed(Exception):
    pass


async def read_frame(reader: asyncio.StreamReader, max_size: int) -> bytes:
    try:
        head = await reader.readexactly(HEADER.size)
    except (asyncio.IncompleteReadError, ConnectionError, OSError) as e:
        raise ConnectionClosed(str(e)) from e
    (length,) = HEADER.unpack(head)
    if length > max_size:
        raise ProtocolError(f"фрейм {length} байт превышает лимит {max_size}")
    try:
        return await reader.readexactly(length)
    except (asyncio.IncompleteReadError, ConnectionError, OSError) as e:
        raise ConnectionClosed(str(e)) from e


async def write_frame(writer: asyncio.StreamWriter, data: bytes) -> None:
    try:
        writer.write(HEADER.pack(len(data)) + data)
        await writer.drain()   # backpressure: ждём, пока буфер сокета не освободится
    except (ConnectionError, OSError, RuntimeError) as e:
        raise ConnectionClosed(str(e)) from e


TAG_SIZE = 16


class _Direction:
    def __init__(self, key: bytes):
        self.aead = ChaCha20Poly1305(key)
        self.counter = 0

    def nonce(self) -> bytes:
        if self.counter >= 2 ** 64 - 1:
            raise ConnectionClosed("исчерпан счётчик фреймов")
        n = b"\0\0\0\0" + self.counter.to_bytes(8, "big")
        self.counter += 1
        return n


class Channel:
    """Фреймы поверх TCP; после secure() — зашифрованные."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self._tx: _Direction | None = None
        self._rx: _Direction | None = None

    @property
    def encrypted(self) -> bool:
        return self._tx is not None

    def secure(self, tx_key: bytes, rx_key: bytes) -> None:
        self._tx, self._rx = _Direction(tx_key), _Direction(rx_key)

    async def read_frame(self, max_size: int) -> bytes:
        if self._rx is None:
            return await read_frame(self.reader, max_size)
        data = await read_frame(self.reader, max_size + TAG_SIZE)
        try:
            return self._rx.aead.decrypt(self._rx.nonce(), data, None)
        except InvalidTag as e:
            raise ConnectionClosed("фрейм не прошёл проверку подлинности") from e

    async def write_frame(self, data: bytes) -> None:
        if self._tx is not None:
            # шифрование и запись без await между ними: порядок фреймов совпадает с порядком nonce
            data = self._tx.aead.encrypt(self._tx.nonce(), data, None)
        await write_frame(self.writer, data)

    async def close(self) -> None:
        await close_writer(self.writer)


async def read_packet(ch: Channel, max_size: int) -> dict[str, Any]:
    return decode_packet(await ch.read_frame(max_size))


async def write_packet(ch: Channel, packet: dict[str, Any]) -> None:
    await ch.write_frame(encode_packet(packet))


async def close_writer(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), timeout=2)
    except Exception:  # noqa: BLE001
        pass
