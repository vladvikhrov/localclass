"""Шифрование соединений (docs/SECURITY_DESIGN.md, П3): на проводе нет открытого текста, подмена рвёт канал."""
import asyncio
import os

from localclass.net.protocol import MsgType, make_packet
from localclass.net.transport import FRAME_JSON, Channel, ConnectionClosed
from localclass.files.transfer import _send_json


class Tap:
    """TCP-прокси между узлами: записывает весь трафик и по запросу портит байт."""

    def __init__(self, target_port: int):
        self.target_port = target_port
        self.captured = bytearray()
        self.corrupt_next = False
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._on_client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _pipe(self, reader, writer) -> None:
        try:
            while data := await reader.read(65536):
                self.captured += data
                if self.corrupt_next and len(data) > 8:
                    self.corrupt_next = False
                    data = data[:-1] + bytes([data[-1] ^ 0x01])
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _on_client(self, reader, writer) -> None:
        up_r, up_w = await asyncio.open_connection("127.0.0.1", self.target_port)
        await asyncio.gather(self._pipe(reader, up_w), self._pipe(up_r, writer))

    def close(self) -> None:
        if self.server:
            self.server.close()


async def tapped_pair(cluster):
    c = await cluster(["A", "B"])
    await c.create_session("A")
    await c.join_all()
    tap = Tap(c.ports["B"])
    port = await tap.start()
    await c.nodes["A"].mesh.connect("127.0.0.1", port)
    await c.wait_connected("A", "B")
    await c.wait_consistent()
    return c, tap


async def test_wire_has_no_plaintext(cluster):
    c, tap = await tapped_pair(cluster)
    try:
        a, b = c.nodes["A"], c.nodes["B"]
        await a.send_message("секрет-на-проводе")
        await b.send_message("ответ-на-проводе", to=a.device_id)
        await c.wait_until(lambda: "секрет-на-проводе" in c.messages("B"), 10)
        wire = bytes(tap.captured)
        assert b"HELLO" in wire          # рукопожатие открыто — так и задумано
        for secret in ("секрет-на-проводе", "ответ-на-проводе", "MESSAGE_CREATED", "SYNC_REQUEST"):
            assert secret.encode() not in wire, secret
    finally:
        tap.close()


async def test_tampered_frame_closes_connection(cluster):
    c, tap = await tapped_pair(cluster)
    try:
        a = c.nodes["A"]
        closed = asyncio.Event()
        a.bus.subscribe(lambda t, d: closed.set() if t == "peer.disconnected" else None)
        tap.corrupt_next = True
        await a.send_message("x" * 200)
        await asyncio.wait_for(closed.wait(), 10)
        await c.wait_until(lambda: "x" * 200 in c.messages("B"), 30)   # после переподключения sync дотащит
    finally:
        tap.close()


async def test_file_request_without_handshake_is_refused(cluster):
    """FILE_RESUME без рукопожатия (как в v1) не отдаёт ни манифест, ни данные."""
    c = await cluster(["A"])
    await c.create_session("A")
    r, w = await asyncio.open_connection("127.0.0.1", c.ports["A"])
    ch = Channel(r, w)
    await _send_json(ch, make_packet(MsgType.FILE_RESUME, "x" * 64, {"file_id": "f", "session_id": c.session_id}))
    try:
        frame = await asyncio.wait_for(ch.read_frame(1 << 20), 5)
    except ConnectionClosed:
        frame = b""
    assert not frame.startswith(FRAME_JSON)
    await ch.close()


async def test_channel_rejects_replay_and_reorder():
    key_ab, key_ba = os.urandom(32), os.urandom(32)

    class W:
        def __init__(self): self.buf = bytearray()
        def write(self, d): self.buf += d
        async def drain(self): pass
        def close(self): pass
        async def wait_closed(self): pass

    w = W()
    tx = Channel(None, w)
    tx.secure(key_ab, key_ba)
    for m in (b"one", b"two"):
        await tx.write_frame(m)
    frames, buf = [], bytes(w.buf)
    while buf:
        n = int.from_bytes(buf[:4], "big")
        frames.append(buf[:4 + n])
        buf = buf[4 + n:]

    async def receive(*raw: bytes) -> list[bytes]:
        r = asyncio.StreamReader()
        for f in raw:
            r.feed_data(f)
        r.feed_eof()
        rx = Channel(r, W())
        rx.secure(key_ba, key_ab)
        out = []
        try:
            for _ in raw:
                out.append(await rx.read_frame(100))
        except ConnectionClosed:
            out.append(b"<closed>")
        return out

    assert await receive(*frames) == [b"one", b"two"]
    assert await receive(frames[1], frames[0]) == [b"<closed>"]          # перестановка
    assert await receive(frames[0], frames[0]) == [b"one", b"<closed>"]  # повтор
