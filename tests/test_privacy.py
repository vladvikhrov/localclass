"""Приватность: журналы без текста, удаление затирает содержимое, срок хранения, выгрузка журналов
(docs/SECURITY_DESIGN.md, docs/PRIVACY.md)."""
import zipfile
from pathlib import Path

import pytest

from localclass.core.events import Event, EventType, new_id, sign_event
from localclass.core.node import PermissionDenied
from localclass.core.store import Store
from localclass.logs import AUDIT_FILE, prune_logs, scrub_event_logs


def db_dump(node) -> str:
    """Всё текстовое содержимое базы узла — чтобы искать утечки независимо от схемы."""
    db = node.store.db
    out = []
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for row in db.execute(f"SELECT * FROM {table}").fetchall():
            out.extend(str(v) for v in tuple(row))
    return "\n".join(out)


async def lesson(cluster, labels):
    c = await cluster(labels)
    await c.create_session(labels[0])
    await c.join_all()
    await c.connect_all()
    for a, b in zip(labels, labels[1:]):
        await c.wait_connected(a, b)
    await c.wait_consistent()   # ключи для личных сообщений приходят в USER_JOINED
    return c


async def test_event_log_has_no_message_text(cluster):
    c = await cluster(["A", "B"])
    await c.create_session("A")
    await c.join_all()
    await c.connect("A", "B")
    await c.wait_connected("A", "B")
    await c.wait_consistent()
    a, b = c.nodes["A"], c.nodes["B"]
    await a.send_message("секрет в общем канале")
    await a.send_message("секрет в личке", to=b.device_id)
    await a.send_link("https://example.com/секретная-ссылка")
    await c.wait_consistent()
    for n in (a, b):
        texts = [r["text"] for r in n.eventlog.records]
        assert any("→ #general: сообщение" in t for t in texts)
        assert any("личное сообщение" in t for t in texts)
        assert any("→ #general: ссылка" in t for t in texts)
        files = "".join(p.read_text("utf-8") for p in n.paths.logs.glob("events-*.log"))
        for leaked in ("секрет", "example.com", b.device_id):
            assert leaked not in "\n".join(texts) and leaked not in files


def test_scrub_old_event_logs(tmp_path):
    dm = "dm:" + "a" * 64 + ":" + "b" * 64
    old = [
        "2026-10-01 10:00:00,000 MESSAGE_CREATED [chat] Вася → #general: пароль от wifi: 12345",
        f"2026-10-01 10:00:01,000 MESSAGE_CREATED [chat] Вася → #{dm}: личное: не говори никому",
        "2026-10-01 10:00:02,000 LINK_CREATED [chat] Петя поделился ссылкой https://example.com/x",
        "2026-10-01 10:00:03,000 USER_JOINED [session] Петя: USER_JOINED Петя",
    ]
    f = tmp_path / "events-2026-10-01.log"
    f.write_text("\n".join(old) + "\n", encoding="utf-8")
    untouched = tmp_path / "events-2026-10-02.log"
    untouched.write_text(old[3] + "\n", encoding="utf-8")
    assert scrub_event_logs(tmp_path) == 3
    assert f.read_text("utf-8").splitlines() == [
        "2026-10-01 10:00:00,000 MESSAGE_CREATED [chat] Вася → #general: сообщение",
        "2026-10-01 10:00:01,000 MESSAGE_CREATED [chat] Вася: личное сообщение",
        "2026-10-01 10:00:02,000 LINK_CREATED [chat] Петя: ссылка",
        old[3],
    ]
    assert untouched.read_text("utf-8") == old[3] + "\n"
    assert scrub_event_logs(tmp_path) == 0


async def test_deleted_message_and_link_wiped_everywhere(cluster):
    """«Удалить» стирает текст и URL из базы всех узлов, в том числе из журнала событий, который уходит по sync."""
    c = await lesson(cluster, ["A", "B"])
    a, b = c.nodes["A"], c.nodes["B"]
    m = await b.send_message("удали меня срочно")
    lk = await b.send_link("https://example.com/удалить-ссылку", "заголовок-для-удаления")
    await c.wait_consistent()
    assert "удали меня срочно" in db_dump(a)
    await a.delete_message(m.payload["message_id"])   # A — преподаватель
    await a.emit(EventType.LINK_DELETED, {"link_id": lk.payload["link_id"]})
    await c.wait_consistent()
    for n in (a, b):
        dump = db_dump(n)
        for leaked in ("удали меня срочно", "example.com", "заголовок-для-удаления"):
            assert leaked not in dump, (n.display_name, leaked)
        assert n.store.messages(c.session_id, "general") == []


def ev(dev, seq, lamport, typ, payload, sid="S"):
    return Event(event_id=f"{dev}-{seq}", device_id=dev, device_seq=seq, lamport=lamport, timestamp=0,
                 type=typ, payload=payload, session_id=sid)


def test_delete_arriving_before_message_keeps_no_text(tmp_path: Path):
    s = Store(tmp_path / "db", "me")
    s.insert_remote_event(ev("A", 2, 10, EventType.MESSAGE_DELETED, {"message_id": "m1"}))
    s.insert_remote_event(ev("A", 1, 9, EventType.MESSAGE_CREATED, {"message_id": "m1", "channel": "general",
                                                                     "text": "zombie"}))
    assert s.db.execute("SELECT text FROM messages WHERE message_id='m1'").fetchone()[0] == ""
    assert "zombie" not in s.get_event("A-1").payload.get("text", "")
    assert s.vector("S") == {"A": 2}   # событие не выброшено — вектор синхронизации цел


def test_old_deleted_messages_wiped_on_upgrade(tmp_path: Path):
    s = Store(tmp_path / "db", "me")
    s.insert_remote_event(ev("A", 1, 1, EventType.MESSAGE_CREATED, {"message_id": "m1", "channel": "general",
                                                                     "text": "старый секрет"}))
    s.db.execute("UPDATE messages SET deleted=1")   # так удаляла версия 1.3.1: текст оставался
    s.close()
    s = Store(tmp_path / "db", "me")
    assert s.db.execute("SELECT text FROM messages").fetchone()[0] == ""
    assert s.get_event("A-1").payload["text"] == ""


async def test_search_does_not_find_other_peoples_dm(cluster):
    c = await lesson(cluster, ["A", "B", "C"])
    a, b, cc = c.nodes["A"], c.nodes["B"], c.nodes["C"]
    await a.send_message("личное-слово", to=b.device_id)
    await c.wait_consistent()
    for n in (a, b):
        assert [m["text"] for m in n.store.search_messages(c.session_id, "личное-слово")] == ["личное-слово"]
    assert cc.store.search_messages(c.session_id, "личное-слово") == []
    with pytest.raises(PermissionDenied):   # URL в личке ушёл бы открытым текстом
        await a.send_link("https://example.com/x", channel=f"dm:{':'.join(sorted([a.device_id, b.device_id]))}")


async def test_dm_readable_only_by_two(cluster):
    """Личное сообщение доходит до адресата и отправителя, а у третьего узла лежит только шифротекст."""
    c = await lesson(cluster, ["A", "B", "C"])
    a, b, cc = c.nodes["A"], c.nodes["B"], c.nodes["C"]
    dm = f"dm:{':'.join(sorted([a.device_id, b.device_id]))}"
    await a.send_message("только-для-B", to=b.device_id)
    await b.send_message("ответ-для-A", to=a.device_id)
    await c.wait_consistent()
    for n in (a, b):
        assert sorted(c.messages(n.display_name, dm)) == ["ответ-для-A", "только-для-B"]
    assert "только-для-B" not in db_dump(cc) and "ответ-для-A" not in db_dump(cc)
    assert cc.store.messages(c.session_id, dm) == []
    # C хранит и пересылает событие (вектор синхронизации цел), но внутри — шифротекст
    evs = [e for e in cc.store.events(c.session_id) if e.type == EventType.MESSAGE_CREATED]
    assert len(evs) == 2 and all("enc" in e.payload and "text" not in e.payload for e in evs)


async def test_dm_reaches_offline_recipient_through_third_node(cluster):
    """B офлайн; A пишет B и уходит; B получает сообщение от C — расшифровать C его не может, но доставляет."""
    c = await lesson(cluster, ["A", "B", "C"])
    a, b = c.nodes["A"], c.nodes["B"]
    c.partition("B", "A")
    c.partition("B", "C")
    await a.send_message("пока-тебя-не-было", to=b.device_id)
    await c.wait_consistent(["A", "C"])
    c.partition("A", "C")
    c.partition("B", "C", on=False)
    dm = f"dm:{':'.join(sorted([a.device_id, b.device_id]))}"
    await c.wait_until(lambda: c.messages("B", dm) == ["пока-тебя-не-было"], 30)


async def test_deleted_dm_wipes_ciphertext(cluster):
    c = await lesson(cluster, ["A", "B", "C"])
    a, b, cc = c.nodes["A"], c.nodes["B"], c.nodes["C"]
    m = await a.send_message("удалю-личное", to=b.device_id)
    await c.wait_consistent()
    await a.delete_message(m.payload["message_id"])
    await c.wait_consistent()
    for n in (a, b, cc):
        e = n.store.get_event(m.event_id)
        assert e.payload.get("enc") == "" and e.payload.get("redacted") is True


def test_signature_covers_content_but_survives_redaction():
    from localclass.core.events import verify_event
    from localclass.core.identity import Identity
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    me = Identity(Ed25519PrivateKey.generate())
    e = Event(event_id="e1", device_id=me.device_id, device_seq=1, lamport=1, timestamp=1.5,
              type=EventType.MESSAGE_CREATED, payload={"message_id": "m1", "channel": "general", "text": "привет"},
              session_id="S")
    sign_event(e, me)
    assert verify_event(Event.from_dict(e.to_dict())) is None
    e.payload["text"] = "подмена"
    assert verify_event(e) == "содержимое не совпадает с подписанным"
    e.payload.update(text="", redacted=True)       # так затирает удаление
    assert verify_event(e) is None
    e.payload["channel"] = "task"                  # всё, кроме содержимого, подписано напрямую
    assert verify_event(e) == "подпись не сходится"


async def test_forged_events_rejected(cluster):
    """Событие от чужого имени, без подписи или с подменённым текстом не принимается ни gossip, ни sync."""
    c = await lesson(cluster, ["A", "B"])
    a, b = c.nodes["A"], c.nodes["B"]
    real = await a.send_message("настоящее")
    await c.wait_consistent()
    base = real.to_dict()

    def forged(**changes) -> Event:
        d = dict(base, event_id=new_id(), device_seq=999, **changes)
        return Event.from_dict(d)

    tampered = forged(payload=dict(base["payload"], text="подменённое", message_id=new_id()))
    unsigned = forged(payload={"message_id": new_id(), "channel": "general", "text": "без подписи"})
    unsigned.sig = unsigned.pk = ""
    # «преподаватель закрывает урок» от имени A, но подписано ключом B
    impostor = Event(event_id=new_id(), device_id=a.device_id, device_seq=999, lamport=999, timestamp=0.0,
                     type=EventType.SESSION_CLOSED, payload={"reason": "teacher"}, session_id=c.session_id)
    sign_event(impostor, b.identity)
    for ev in (tampered, unsigned, impostor):
        assert not await b.apply_remote_event(ev, a.device_id), ev.payload
        assert b.store.get_event(ev.event_id) is None
    assert b.session_id == c.session_id
    assert c.messages("B") == ["настоящее"]


def test_prune_logs_by_date_in_name(tmp_path: Path):
    for name in ("2026-09-01.log", "events-2026-09-01.log", "2026-09-19.log", "events-2026-10-19.log",
                 AUDIT_FILE, "notes.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    assert prune_logs(tmp_path, 30, today="2026-10-19") == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "2026-09-19.log", AUDIT_FILE, "events-2026-10-19.log", "notes.txt"]
    assert prune_logs(tmp_path, 0, today="2026-10-19") == 0


async def test_export_logs_only_on_command_and_audited(cluster, tmp_path):
    c = await cluster(["A"])
    a = c.nodes["A"]
    await a.create_session("Урок", 60)
    assert not (a.paths.logs / AUDIT_FILE).exists()   # сами по себе журналы никуда не выгружаются
    r = await a.export_logs(tmp_path / "out")
    with zipfile.ZipFile(r["path"]) as zf:
        names = zf.namelist()
    assert names and all(n.endswith(".log") for n in names) and len(names) == r["files"]
    audit = (a.paths.logs / AUDIT_FILE).read_text("utf-8")
    assert "LOGS_EXPORTED" in audit and a.device_id[:16] in audit and r["path"] in audit
    assert any(rec["type"] == "LOGS_EXPORTED" for rec in a.eventlog.records)
