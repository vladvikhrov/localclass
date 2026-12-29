"""Права преподавателя проверяет каждый узел (docs/SECURITY_DESIGN.md, П4).

Ученик здесь — «изменённый клиент»: он зовёт emit() напрямую, минуя проверки Node, то есть рассылает
подписанные своим ключом команды преподавателя. Ни один узел не должен их выполнить.
"""
from pathlib import Path

import pytest

from localclass.core.events import Event, EventType, new_id, sign_event
from localclass.core.identity import Identity
from localclass.core.node import MAX_CLAIMS_PER_DEVICE, PermissionDenied
from localclass.core.store import Store


async def lesson(cluster, labels=("A", "B", "C"), pin="4826"):
    c = await cluster(list(labels))
    s = await c.nodes["A"].create_session("Урок", 60, pin)
    c.session_id = s["session_id"]
    await c.join_all()
    await c.connect_all()
    for a, b in zip(labels, labels[1:]):
        await c.wait_connected(a, b)
    await c.wait_consistent()
    return c


async def test_student_cannot_issue_teacher_commands(cluster):
    c = await lesson(cluster)
    a, b, cc = c.nodes["A"], c.nodes["B"], c.nodes["C"]
    await b.emit(EventType.USER_JOINED, b._joined_payload("teacher"))            # «я преподаватель»
    await b.emit(EventType.CHANNEL_CREATED, {"channel": "взлом", "title": "Взлом"})
    await b.emit(EventType.CHANNEL_CLOSED, {"channel": "general"})
    await b.emit(EventType.PERMISSIONS_UPDATED, {"device_id": a.device_id, "blocked": True, "role": "student"})
    await b.emit(EventType.TEACHER_GRANT, {"device_id": cc.device_id})
    await b.emit(EventType.SESSION_CLOSED, {"reason": "teacher"})
    await c.wait_consistent()
    for n in (a, b, cc):   # и у самого «взломщика» его команды не применились
        assert n.session_id == c.session_id, n.display_name
        assert not n.store.is_session_closed(c.session_id)
        assert [ch["name"] for ch in n.store.channels(c.session_id)] == ["general"]
        assert not n.store.member(c.session_id, a.device_id)["blocked"]
        roles = {m["device_id"]: m["role"] for m in n.store.members(c.session_id)}
        assert roles == {a.device_id: "teacher", b.device_id: "student", cc.device_id: "student"}
    assert not b.is_teacher and not cc.is_teacher
    held = [r for r in a.eventlog.records if "нет прав преподавателя" in r["text"]]
    assert len(held) == 5 and all(r["category"] == "security" for r in held)


async def test_student_cannot_delete_others_or_announce(cluster):
    c = await lesson(cluster, ("A", "B"))
    a, b = c.nodes["A"], c.nodes["B"]
    t = await a.send_message("сообщение преподавателя")
    mine = await b.send_message("моё сообщение")
    await b.emit(EventType.MESSAGE_DELETED, {"message_id": t.payload["message_id"]})
    await b.emit(EventType.MESSAGE_DELETED, {"message_id": mine.payload["message_id"]})   # своё — можно
    await b.emit(EventType.MESSAGE_CREATED, {"message_id": new_id(), "channel": "general", "text": "ВНИМАНИЕ",
                                             "kind": "announcement"})
    await c.wait_consistent()
    for n in (a, b):
        msgs = {m["text"]: m["kind"] for m in n.store.messages(c.session_id, "general")}
        assert msgs == {"сообщение преподавателя": "message", "ВНИМАНИЕ": "message"}


async def test_forged_session_created_does_not_rewrite_lesson(cluster):
    """Ученик рассылает SESSION_CREATED того же урока (с ключом преподавателя в payload) — длительность 1 с."""
    c = await lesson(cluster, ("A", "B"))
    a, b = c.nodes["A"], c.nodes["B"]
    real = a.current_session()
    await b.emit(EventType.SESSION_CREATED, {"name": "Захвачено", "code": real["code"], "duration": 1,
                                             "created_at": 0, "teacher_public_key": real["teacher_public_key"]})
    await c.wait_consistent()
    for n in (a, b):
        s = n.store.get_session(c.session_id)
        assert s["name"] == "Урок" and s["duration"] == 3600 and n.session_id == c.session_id


async def test_pin_hash_not_broadcast(cluster):
    c = await lesson(cluster, ("A", "B"))
    created = [e for e in c.nodes["B"].store.events(c.session_id) if e.type == EventType.SESSION_CREATED]
    assert created and "teacher_pin_hash" not in created[0].payload
    assert c.nodes["B"].current_session()["teacher_pin_hash"] == ""       # у ученика хеша нет
    assert c.nodes["A"].current_session()["teacher_pin_hash"]             # у создателя — есть


async def test_second_laptop_gets_role_via_teacher(cluster):
    c = await lesson(cluster, ("A", "B", "T"))
    a, b, t = c.nodes["A"], c.nodes["B"], c.nodes["T"]
    with pytest.raises(PermissionDenied, match="неверный PIN"):
        await t.claim_teacher("0000")
    assert await t.claim_teacher("4826")
    await c.wait_consistent()
    for n in (a, b, t):
        assert n.store.is_teacher(c.session_id, t.device_id)
        assert n.store.member(c.session_id, t.device_id)["role"] == "teacher"
    grant = [e for e in b.store.events(c.session_id) if e.type == EventType.TEACHER_GRANT]
    assert len(grant) == 1 and grant[0].device_id == a.device_id   # выдал создатель урока, своим ключом
    await t.create_channel("домашка", "Домашка")
    await c.wait_consistent()
    assert "домашка" in [ch["name"] for ch in b.store.channels(c.session_id)]


async def test_pin_attempts_are_limited(cluster):
    c = await lesson(cluster, ("A", "B"))
    b = c.nodes["B"]
    for _ in range(MAX_CLAIMS_PER_DEVICE):
        with pytest.raises(PermissionDenied, match="неверный PIN"):
            await b.claim_teacher("1357")
    with pytest.raises(PermissionDenied, match="слишком много"):
        await b.claim_teacher("4826")          # даже верный PIN после исчерпания попыток
    assert not b.is_teacher


async def test_claim_waits_for_teacher_to_come_online(cluster):
    """Основной ноутбук преподавателя не в сети — PIN запоминается и проверяется, когда он появится."""
    c = await lesson(cluster, ("A", "B", "T"))
    a, t = c.nodes["A"], c.nodes["T"]
    c.partition("A", "T")
    await c.wait_until(lambda: not t.pin_is_known(), 10)
    assert await t.claim_teacher("4826") is False and not t.is_teacher
    c.partition("A", "T", on=False)
    await c.wait_until(lambda: t.is_teacher, 30)


async def test_teacher_grants_role_manually(cluster):
    c = await lesson(cluster, ("A", "B"))
    a, b = c.nodes["A"], c.nodes["B"]
    with pytest.raises(PermissionDenied):
        await b.grant_teacher(b.device_id)
    await a.grant_teacher(b.device_id)
    await c.wait_until(lambda: b.is_teacher, 10)


def test_commands_arriving_before_grant_apply_later(tmp_path: Path):
    """Команда второго ноутбука пришла раньше TEACHER_GRANT (или раньше SESSION_CREATED) — применится потом."""
    teacher = Identity.load_or_create(tmp_path / "t" / "device.key")
    second = Identity.load_or_create(tmp_path / "s" / "device.key")
    s = Store(tmp_path / "db", "observer")
    seq = {teacher.device_id: 0, second.device_id: 0}

    def ev(author: Identity, etype: str, payload: dict, lamport: int) -> Event:
        seq[author.device_id] += 1
        e = Event(event_id=new_id(), device_id=author.device_id, device_seq=seq[author.device_id], lamport=lamport,
                  timestamp=1.0, type=etype, payload=payload, session_id="S")
        sign_event(e, author)
        return e

    created = ev(teacher, EventType.SESSION_CREATED, {"name": "Урок", "code": "AAAA-BB", "duration": 3600,
                                                      "created_at": 0, "teacher_public_key": teacher.public_key_b64}, 1)
    grant = ev(teacher, EventType.TEACHER_GRANT, {"device_id": second.device_id}, 2)
    channel = ev(second, EventType.CHANNEL_CREATED, {"channel": "домашка", "title": "Домашка"}, 3)
    s.insert_remote_event(channel)
    assert s.is_held(channel.event_id) and [ch["name"] for ch in s.channels("S")] == []
    s.insert_remote_event(grant)            # грант раньше SESSION_CREATED — тоже ждёт
    assert s.is_held(grant.event_id)
    s.insert_remote_event(created)
    assert not s.is_held(grant.event_id) and not s.is_held(channel.event_id)
    assert [ch["name"] for ch in s.channels("S")] == ["general", "домашка"]
    assert s.is_teacher("S", teacher.device_id) and s.is_teacher("S", second.device_id)


async def test_quick_link_visibility_teacher_only_sync_restart(cluster):
    from localclass.core.events import quick_link_key
    c = await lesson(cluster)
    host, pupil, third = c.nodes.values()
    sid = c.session_id
    url = "https://example.invalid/a"
    other = "https://example.invalid/b"
    await pupil.send_message(f"{url} {other}")
    await host.send_link(url, "Материал")
    await c.wait_consistent()
    key = quick_link_key(sid, url)
    with pytest.raises(PermissionDenied):
        await pupil.set_quick_link(url, False, sid)
    await pupil.emit(EventType.LINK_VISIBILITY, {"key": key, "visible": False})
    await c.wait_consistent()
    assert all(not n.store.removed_quick_links(sid) for n in c.nodes.values())
    await c.stop("C")
    event = await host.set_quick_link(url, False, sid)
    assert url not in str(event.payload)
    await c.start("C")
    await c.connect_all()
    await c.wait_consistent()
    for n in c.nodes.values():
        assert n.store.removed_quick_links(sid) == {key}
        assert n.store.messages(sid, "general")[0]["text"] == f"{url} {other}"
        assert n.store.links(sid)[0]["url"] == url
    await host.set_quick_link(url, True, sid)
    await c.wait_consistent()
    assert all(not n.store.removed_quick_links(sid) for n in c.nodes.values())
