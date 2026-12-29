"""Тесты интерфейса (Qt в offscreen-режиме): экран входа, роли, лента ссылок, сброс после завершения урока."""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Qt требует системные библиотеки (libEGL, libGL, libxkbcommon). Там, где их нет — например, на голом
# CI-раннере, — тесты интерфейса пропускаются, а не роняют весь прогон.
try:
    from PySide6.QtWidgets import QApplication
except ImportError as e:   # noqa: BLE001
    pytest.skip(f"Qt недоступен в этом окружении: {e}", allow_module_level=True)

from localclass.config import NodeConfig, Settings   # noqa: E402
from localclass.core.node import Node                # noqa: E402
from localclass.testing.harness import free_port     # noqa: E402
from localclass.ui.app.bridge import Bridge          # noqa: E402
from localclass.ui.app.main_window import (ROLE_STUDENT, ROLE_TEACHER, TAB_CHAT, TAB_FILES,   # noqa: E402
                                           TAB_SESSION, MainWindow)
from localclass.ui.app.style import DARK, LIGHT, qss   # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(qss("light"))
    yield app


@pytest.fixture
def gui(qapp, tmp_path):
    made = []

    def make(label: str = "A", discovery_port: int | None = None):
        cfg = NodeConfig(data_dir=tmp_path / label, device_label=label, listen_port=free_port(),
                         discovery_port=discovery_port or free_port(), dev_mode=True, enable_discovery=False)
        settings = Settings.load(cfg.data_dir / "config" / "settings.json")
        settings.enable_mdns = False
        settings.display_name = label
        node = Node(cfg, settings)
        bridge = Bridge(node)
        bridge.start()
        win = MainWindow(bridge)
        win.resize(1280, 820)
        win.show()
        made.append((bridge, win))
        return node, bridge, win
    yield make
    for bridge, win in made:
        win.shutdown()
        win.close()
        win.deleteLater()
    from PySide6.QtCore import QEvent
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)


def pump(app, seconds: float = 0.6) -> None:
    """Прокрутить цикл событий Qt, дав ядру в своём потоке закончить работу."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def wait_for(app, cond, timeout: float = 10.0, msg: str = "условие не выполнено") -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError(f"timeout: {msg}")


def test_login_screen_requires_name_and_shows_cards(qapp, gui):
    node, bridge, win = gui("A")
    pump(qapp)
    assert win.session_stack.currentIndex() == 0
    assert not win.tabs.isTabEnabled(TAB_CHAT) and not win.tabs.isTabEnabled(TAB_FILES)

    win.login_page.name_edit.setText("")
    win.login_page.create_session()
    pump(qapp, 0.4)
    assert node.session_id is None, "без имени урок создаваться не должен"

    win.login_page.name_edit.setText("Иван")      # имя заполнено — подключение разрешено
    node.store.seen_session("sid-x", "Робототехника", "QW45-ZZ", "Пётр", 4)
    win.login_page.refresh()
    pump(qapp, 0.3)
    card = win.login_page._cards["sid-x"]
    assert card.title.text() == "Робототехника"
    assert "Пётр" in card.subtitle.text() and "4" in card.subtitle.text()
    assert card.join_btn.text() == "Присоединиться" and card.join_btn.isEnabled()
    card.join_btn.click()
    assert card.join_btn.text() == "Подключение…" and not card.join_btn.isEnabled(), "защита от повторного клика"


def test_stale_card_disappears(qapp, gui):
    node, bridge, win = gui("A")
    pump(qapp)
    node.store.seen_session("sid-x", "Урок", "QW45-ZZ", "Пётр", 1)
    win.login_page.refresh()
    assert "sid-x" in win.login_page._cards
    node.store.db.execute("UPDATE seen_sessions SET last_seen=last_seen-30")
    win.login_page.refresh()
    assert not win.login_page._cards, "карточка старше TTL должна исчезнуть"


def test_create_lesson_switches_screen_and_roles(qapp, gui):
    node, bridge, win = gui("T")
    pump(qapp)
    win.login_page.btn_teacher.click()
    assert win.login_page.stack.currentIndex() == ROLE_TEACHER
    win.login_page.name_edit.setText("Мария")
    win.login_page.topic_edit.setText("Алгоритмы")
    win.login_page.create_pin.setText("4242")
    win.login_page.create_session()
    wait_for(qapp, lambda: node.session_id is not None, msg="урок не создался")
    pump(qapp, 0.4)

    assert win.session_stack.currentIndex() == 1
    assert win.tabs.isTabEnabled(TAB_CHAT) and win.tabs.isTabEnabled(TAB_FILES)
    assert node.is_teacher and "преподаватель" in win.active_page.role_pill.text()
    assert win.active_page.code.text() == node.current_session()["code"]
    assert not win.active_page.close_btn.isHidden() and win.active_page.pin_card.isHidden()
    # isHidden() — явное скрытие виджета, не зависит от того, какая вкладка сейчас открыта
    assert not win.announce_cb.isHidden() and not win.btn_new_channel.isHidden(), "объявления и каналы — преподавателю"
    # QR не занимает экран: только кнопка, карточка компактная
    assert not any(w.__class__.__name__ == "QRWidget" for w in win.active_page.findChildren(object))


def test_student_sees_pin_card_and_no_teacher_controls(qapp, gui):
    node, bridge, win = gui("S")
    pump(qapp)
    win.login_page.name_edit.setText("Пётр")
    win.login_page.create_session()
    # ждём, пока применятся оба события создания урока (SESSION_CREATED и USER_JOINED)
    wait_for(qapp, lambda: (node.store.member(node.session_id, node.device_id) or {}).get("role") == "teacher",
             msg="роль преподавателя не применилась")
    # понижаем себя до ученика, как будто подключились к чужому уроку
    node.store.db.execute("UPDATE members SET role='student' WHERE session_id=? AND device_id=?",
                          (node.session_id, node.device_id))
    node.store.db.execute("UPDATE sessions SET teacher_id='', teacher_public_key='' WHERE session_id=?",
                          (node.session_id,))
    node.store.db.execute("DELETE FROM teachers WHERE session_id=?", (node.session_id,))   # роль — из списка преподавателей
    win.tabs.setCurrentIndex(TAB_SESSION)
    win.refresh_all()
    pump(qapp, 0.3)
    assert node.role == "student"
    assert not win.active_page.pin_card.isHidden(), "ученику показываем поле PIN для входа как преподаватель"
    assert not win.active_page.leave_btn.isHidden() and win.active_page.close_btn.isHidden()
    win.tabs.setCurrentIndex(TAB_CHAT)
    pump(qapp, 0.2)
    assert win.announce_cb.isHidden() and win.btn_new_channel.isHidden()


def test_links_feed_collects_urls_from_chat(qapp, gui):
    node, bridge, win = gui("A")
    pump(qapp)
    win.login_page.name_edit.setText("Мария")
    win.login_page.create_session()
    wait_for(qapp, lambda: node.session_id is not None)
    win.tabs.setCurrentIndex(TAB_CHAT)
    win.msg_input.setPlainText("Задание тут https://docs.python.org/3/ и ещё https://example.org/x")
    win.send_message()
    wait_for(qapp, lambda: len(win._link_cards) >= 2, msg="ссылки из чата не попали в ленту")
    urls = {c.url for c in win._link_cards}
    assert "https://docs.python.org/3/" in urls and "https://example.org/x" in urls
    assert win.links_empty.isHidden()
    card = win._link_cards[0]
    assert card.url and hasattr(card, "open") and hasattr(card, "copy")


def test_files_tab_has_no_file_id_column_and_hides_transfers(qapp, gui, tmp_path):
    node, bridge, win = gui("A")
    pump(qapp)
    win.login_page.name_edit.setText("Мария")
    win.login_page.create_session()
    wait_for(qapp, lambda: node.session_id is not None)
    win.tabs.setCurrentIndex(TAB_FILES)
    pump(qapp, 0.3)
    headers = [win.files_table.horizontalHeaderItem(i).text() for i in range(win.files_table.columnCount())]
    assert headers[:3] == ["Имя файла", "Размер", "Кто выложил"]
    assert "file_id" not in " ".join(headers).lower()
    assert not win.transfers_box.isVisible(), "очередь скрыта, пока нет активных передач"

    f = tmp_path / "Домашка №3.zip"
    f.write_bytes(b"x" * 100_000)
    win.share_file(str(f))
    wait_for(qapp, lambda: win.files_table.rowCount() == 1, msg="файл не появился в таблице")
    from PySide6.QtCore import Qt
    assert win.files_table.item(0, 0).data(Qt.UserRole), "file_id хранится в данных строки"
    assert win.files_table.item(0, 0).text() == "Домашка №3.zip"


def test_close_lesson_returns_to_login(qapp, gui):
    node, bridge, win = gui("A")
    pump(qapp)
    win.login_page.name_edit.setText("Мария")
    win.login_page.create_session()
    wait_for(qapp, lambda: node.session_id is not None)
    sid = node.session_id
    win.tabs.setCurrentIndex(TAB_CHAT)
    bridge.call(node.close_session())
    wait_for(qapp, lambda: node.session_id is None, msg="урок не завершился")
    pump(qapp, 0.5)
    assert win.session_stack.currentIndex() == 0
    assert win.tabs.currentIndex() == TAB_SESSION
    assert not win.tabs.isTabEnabled(TAB_CHAT) and not win.tabs.isTabEnabled(TAB_FILES)
    assert node.store.is_session_closed(sid)
    assert sid not in win.login_page._cards


def test_theme_switch_applies_stylesheet(qapp, gui):
    node, bridge, win = gui("A")
    pump(qapp)
    win.apply_theme("dark")
    assert node.settings.theme == "dark"
    assert DARK["bg"] in QApplication.instance().styleSheet()
    win.apply_theme("light")
    assert node.settings.theme == "light"
    assert LIGHT["bg"] in QApplication.instance().styleSheet()


# ---------------------------------------------------------------- требования v1.3


def test_role_switch_hides_create_block_from_student(qapp, gui):
    """Блок «Создать урок» не виден ученику: он живёт на отдельной странице переключателя."""
    node, bridge, win = gui("A")
    pump(qapp)
    lp = win.login_page
    assert lp.stack.currentIndex() == ROLE_STUDENT, "по умолчанию активен экран ученика"
    assert lp.btn_student.isChecked() and not lp.btn_teacher.isChecked()
    teacher_page = lp.stack.widget(ROLE_TEACHER)
    assert lp.stack.currentWidget() is not teacher_page, "поля создания урока скрыты от ученика"
    assert lp.code_edit.isVisibleTo(lp) and lp.code_btn.isVisibleTo(lp), "вход по коду доступен ученику"

    lp.btn_teacher.click()
    assert lp.stack.currentIndex() == ROLE_TEACHER
    student_page = lp.stack.widget(ROLE_STUDENT)
    assert lp.stack.currentWidget() is not student_page
    assert lp.topic_edit.isVisibleTo(teacher_page) and lp.create_pin.isVisibleTo(teacher_page)
    assert lp.create_btn.text() == "Начать урок"


def test_more_options_block_is_plain_widget_toggled_by_setvisible(qapp, gui):
    """Вместо кастомного спойлера — обычный QWidget, видимость через setVisible."""
    node, bridge, win = gui("A")
    pump(qapp)
    lp = win.login_page
    assert lp.more_box.isHidden(), "блок скрыт по умолчанию"
    lp.more_btn.click()
    assert not lp.more_box.isHidden() and lp.more_box.isVisibleTo(lp)
    lp.more_btn.click()
    assert lp.more_box.isHidden()


def test_every_tab_is_scrollable(qapp, gui):
    """Каждая вкладка верхнего уровня обёрнута в QScrollArea без рамки (ТЗ v1.3, 1.4)."""
    from PySide6.QtWidgets import QFrame, QScrollArea
    node, bridge, win = gui("A")
    pump(qapp)
    for i in range(win.tabs.count()):
        page = win.tabs.widget(i)
        assert isinstance(page, QScrollArea), f"вкладка «{win.tabs.tabText(i)}» без прокрутки"
        assert page.widgetResizable()
        assert page.frameShape() == QFrame.NoFrame


def test_no_fixed_sizes_in_ui_sources():
    """Запрет жёстких размеров и абсолютных координат в UI-слое (ТЗ v1.3, 1.2)."""
    import pathlib
    import re as _re
    banned = _re.compile(r"\.(setGeometry|setFixedWidth|setFixedHeight|setFixedSize|move)\(")
    ui_dir = pathlib.Path(__file__).resolve().parent.parent / "localclass" / "ui"
    offenders = []
    for path in ui_dir.rglob("*.py"):
        for num, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if banned.search(line) and "self.move(" not in line:   # move допустим только для тоста
                offenders.append(f"{path.name}:{num}: {line.strip()}")
    assert not offenders, "жёсткие размеры/координаты: " + "; ".join(offenders)


def test_chat_input_row_proportions(qapp, gui):
    """Скрепка квадратная 40×40, «Отправить» не меньше 100×40, поле ввода растягивается (ТЗ v1.3, 4.1)."""
    node, bridge, win = gui("A")
    pump(qapp)
    win.login_page.name_edit.setText("Мария")
    win.login_page.btn_teacher.click()
    win.login_page.create_session()
    wait_for(qapp, lambda: node.session_id is not None)
    win.tabs.setCurrentIndex(TAB_CHAT)
    pump(qapp, 0.4)
    assert win.attach_btn.minimumWidth() >= 40 and win.attach_btn.minimumHeight() >= 40
    assert abs(win.attach_btn.width() - win.attach_btn.height()) <= 6, "скрепка близка к квадрату"
    assert win.send_btn.minimumWidth() >= 100 and win.send_btn.minimumHeight() >= 40
    # поле ввода — единственный растягивающийся элемент строки ввода
    layout = win.msg_input.parentWidget().layout()
    found = None
    for i in range(layout.count()):
        item = layout.itemAt(i)
        inner = item.layout()
        if inner and any(inner.itemAt(j).widget() is win.msg_input for j in range(inner.count())):
            found = inner
            break
    assert found is not None, "строка ввода не найдена"
    stretches = {found.itemAt(j).widget(): found.stretch(j) for j in range(found.count())
                 if found.itemAt(j).widget() is not None}
    assert stretches[win.msg_input] == 1, "поле ввода растягивается"
    assert stretches[win.attach_btn] == 0 and stretches[win.send_btn] == 0, "кнопки фиксированной ширины"
    links_panel = win.links_area.parentWidget()
    assert links_panel.minimumWidth() >= 220, "минимальная ширина ленты ссылок — 220 px"


def test_download_button_switches_to_open_after_receive(qapp, gui, tmp_path):
    """Кнопка действия: [⬇ Скачать] для чужого файла и [📂 Открыть] для уже лежащего локально."""
    node, bridge, win = gui("A")
    pump(qapp)
    win.login_page.name_edit.setText("Мария")
    win.login_page.btn_teacher.click()
    win.login_page.create_session()
    wait_for(qapp, lambda: node.session_id is not None)
    f = tmp_path / "конспект.pdf"
    f.write_bytes(b"x" * 2048)
    win.share_file(str(f))
    wait_for(qapp, lambda: win.files_table.rowCount() == 1)
    pump(qapp, 0.3)
    holder = win.files_table.cellWidget(0, 3)
    btn = holder.findChildren(type(win.send_btn))[0]
    assert "Открыть" in btn.text(), "свой файл уже лежит локально — предлагаем открыть папку"

    foreign = {"file_id": "fid-2", "session_id": node.session_id, "owner_id": "деврайс-другого-узла",
               "channel": "general", "filename": "чужой.zip", "size": 1024, "chunk_size": 1024,
               "chunk_count": 1, "full_sha256": "x" * 64, "lamport": 1, "timestamp": time.time(),
               "local_path": None, "deleted": 0, "owner_name": "Пётр"}
    widget = win._file_action_widget(foreign, None)
    btn2 = widget.findChildren(type(win.send_btn))[0]
    assert "Скачать" in btn2.text() or "нет в сети" in btn2.text()

    active = {"transfer_id": "t1", "status": "active", "chunk_count": 4, "received_chunks": "03"}
    widget3 = win._file_action_widget(foreign, active)
    from PySide6.QtWidgets import QProgressBar
    assert widget3.findChildren(QProgressBar), "во время загрузки показываем прогресс"


def test_downloads_dir_defaults_to_user_downloads(tmp_path, monkeypatch):
    """Принятые файлы по умолчанию идут в Downloads/LocalClass (ТЗ v1.3, 3.2).

    Путь считает сама default_downloads_dir: на Windows — из реестра, на Linux — из XDG_DOWNLOAD_DIR,
    поэтому тест сверяется с ней, а не с захардкоженным путём.
    """
    import sys as _sys

    from localclass.config import NodeConfig, Settings, default_downloads_dir
    from localclass.core.node import Node
    from localclass.testing.harness import free_port
    if _sys.platform != "win32":                       # на Linux подменяем системную папку загрузок
        monkeypatch.setenv("XDG_DOWNLOAD_DIR", str(tmp_path / "Загрузки"))
        (tmp_path / "Загрузки").mkdir()
    expected = default_downloads_dir()
    cfg = NodeConfig(data_dir=tmp_path / "node", device_label="", listen_port=free_port(),
                     discovery_port=free_port(), dev_mode=False, enable_discovery=False)
    settings = Settings.load(cfg.data_dir / "config" / "settings.json")
    settings.enable_mdns = False
    node = Node(cfg, settings)
    try:
        assert node.paths.files == expected
        assert node.paths.files.name == "LocalClass"
        assert node.paths.files.parent.name.lower() in ("downloads", "загрузки")
        node.set_download_dir(str(tmp_path / "своя"))
        assert node.paths.files == tmp_path / "своя"
        node.set_download_dir("")      # «По умолчанию» снова ведёт в системные «Загрузки»
        assert node.paths.files == expected
    finally:
        node.store.close()


def test_privacy_notice_shown_once(qapp, gui):
    """Экран «что хранится на компьютере» — при первом запуске; после «Понятно» больше не показывается."""
    node, bridge, win = gui("A")
    wait_for(qapp, lambda: getattr(win, "privacy_dialog", None) is not None and win.privacy_dialog.isVisible(),
             msg="экран прозрачности не показан при первом запуске")
    text = win.privacy_dialog.view.toPlainText()
    assert "зашифровано" in text and "кто, кому и когда" in text and "без текста сообщений" in text and str(node.paths.root) in text
    win.privacy_dialog.accept()
    pump(qapp, 0.2)
    from localclass.config import Settings
    from localclass.privacy import NOTICE_VERSION
    assert Settings.load(node.paths.settings_file).privacy_notice_seen == NOTICE_VERSION


def test_sidebar_keeps_drafts_and_recipient(qapp, gui):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QListWidgetItem
    from localclass.ui.app.main_window import TAB_LINKS

    node, bridge, win = gui("Учитель")
    pump(qapp)
    win.login_page.create_session()
    wait_for(qapp, lambda: win.channel_list.count() == 1)
    win.on_channel_selected(win.channel_list.item(0))
    assert win.channel_list.item(0).text() == "Общий чат"
    win.msg_input.setPlainText("общий черновик")
    peer = QListWidgetItem("Участник")
    peer.setData(Qt.UserRole, "student")
    win.open_dm(peer)
    assert not win.msg_input.toPlainText()
    win.msg_input.setPlainText("только лично")
    win.refresh_channels()
    assert win.dm_peer == "student" and win.channel.startswith("dm:")
    assert win.channel_list.currentRow() == -1
    win.nav[TAB_FILES].click()
    assert win.tabs.currentIndex() == TAB_FILES
    win.nav[TAB_LINKS].click()
    assert win.tabs.currentIndex() == TAB_CHAT and win.links_panel.isVisible()
    win.on_channel_selected(win.channel_list.item(0))
    assert win.dm_peer is None and win.channel == "general"
    assert win.msg_input.toPlainText() == "общий черновик"
    win.open_dm(peer)
    assert win.msg_input.toPlainText() == "только лично"
    assert "Лично" in win.recipient.text()
    bridge.call(node.close_session())
    wait_for(qapp, lambda: not node.session_id and not win.msg_input.toPlainText())
    assert not win._drafts


def test_window_close_keeps_core_alive(qapp, gui, monkeypatch):
    from PySide6.QtWidgets import QSystemTrayIcon

    node, bridge, win = gui("Тест")
    pump(qapp)
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    win.close()
    assert win.isMinimized() and node.started and win.timer.isActive()
    win.restore_window()
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    win.close()
    assert win.isHidden() and node.started and win.timer.isActive()
    win.restore_window()
    assert win.isVisible() and not win.isMinimized()
    win.request_exit()
    assert not node.started and not win.timer.isActive()


def test_theme_follows_system_unless_overridden(qapp, gui, monkeypatch):
    from localclass.ui.app import style

    node, bridge, win = gui("Тест")
    assert win.theme_box.currentData() == "system"
    monkeypatch.setattr(style, "resolved_theme", lambda t: "dark" if t == "system" else t)
    win._system_theme_changed(None)
    assert DARK["bg"] in qapp.styleSheet()
    win.apply_theme("light")
    win._system_theme_changed(None)
    assert LIGHT["bg"] in qapp.styleSheet()


def test_exit_cancel_preserves_lesson(qapp, gui):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox

    node, bridge, win = gui("Тьютор")
    pump(qapp)
    win.privacy_dialog.accept()
    win.login_page.create_session()
    wait_for(qapp, lambda: win.channel_list.count() == 1)
    sid = node.session_id

    def choose(text):
        box = qapp.activeModalWidget()
        assert isinstance(box, QMessageBox)
        next(btn for btn in box.buttons() if btn.text() == text).click()

    QTimer.singleShot(0, lambda: choose("Отмена"))
    win.request_exit()
    assert node.started and win.timer.isActive() and node.session_id == sid
    QTimer.singleShot(0, lambda: choose("Выйти из приложения"))
    win.request_exit()
    assert not node.started and not win.timer.isActive()


def test_navigation_buttons_participants_and_links(qapp, gui):
    from localclass.ui.app.main_window import TAB_LINKS

    node, bridge, win = gui("Учитель")
    pump(qapp)
    win.privacy_dialog.accept()
    win.login_page.create_session()
    wait_for(qapp, lambda: win.channel_list.count() == 1)
    win.resize(1024, 768)
    win.nav[TAB_CHAT].click()
    pump(qapp, 0.3)
    for idx in (TAB_CHAT, TAB_FILES):
        btn = win.nav[idx]
        assert btn.isVisible() and not btn.icon().isNull() and btn.text()
        assert btn.height() >= 40
    assert win.nav[TAB_CHAT].isChecked()
    assert win.member_list.parentWidget() is win.sidebar
    assert win.member_list.y() > win.nav[TAB_FILES].y()
    assert win.links_panel.isVisible() and win.links_panel.parentWidget() is win.chat_split
    assert win.chat_split.indexOf(win.links_panel) == 1
    win.msg_input.setPlainText("тест")
    win.hide_links.click()
    assert not win.links_panel.isVisible() and win.nav[TAB_LINKS].isVisible()
    assert not Settings.load(node.paths.settings_file).show_links_panel
    win.nav[TAB_LINKS].click()
    assert win.links_panel.isVisible() and win.msg_input.toPlainText() == "тест"
    assert Settings.load(node.paths.settings_file).show_links_panel
    for text in ("Одна строка", "Первая строка\nВторая строка"):
        win.msg_input.setPlainText(text)
        pump(qapp, 0.1)
        centers = [w.geometry().center().y() for w in (win.attach_btn, win.msg_input, win.send_btn)]
        assert max(centers) == min(centers), centers
    win.nav[TAB_FILES].click()
    assert win.nav[TAB_FILES].isChecked() and win.tabs.currentIndex() == TAB_FILES
    win.resize(819, 614)
    win.nav[TAB_CHAT].click()
    pump(qapp, 0.3)
    assert not win.links_panel.isVisible() and win.nav[TAB_LINKS].isVisible()
    win.nav[TAB_LINKS].click()
    assert win.links_panel.isVisible() and win.links_panel.parentWidget() is win.links_page
    win.nav[TAB_CHAT].click()
    win.resize(1366, 768)
    pump(qapp, 0.3)
    assert win.links_panel.isVisible() and win.links_panel.parentWidget() is win.chat_split
    assert win.send_btn.isVisible() and win.member_list.isVisible()


def test_quick_link_remove_one_restore_and_avatar(qapp, gui):
    node, bridge, win = gui("Мира")
    pump(qapp)
    win.privacy_dialog.accept()
    win.login_page.create_session()
    wait_for(qapp, lambda: win.channel_list.count() == 1)
    win.nav[TAB_CHAT].click()
    url = "https://example.invalid/a"
    other = "https://example.invalid/b"
    win.msg_input.setPlainText(f"{url} {other}")
    win.send_message()
    wait_for(qapp, lambda: len(win._link_cards) == 2)
    avatar = win._avatars[node.device_id]
    assert avatar in win.member_list.item(0).text()
    assert avatar in win.messages_view.toPlainText()
    next(card for card in win._link_cards if card.url == url).quick_btn.click()
    wait_for(qapp, lambda: [card.url for card in win._link_cards] == [other])
    assert url in win.messages_view.toPlainText()
    win.refresh_links()
    assert len(win._link_cards) == 1
    win.removed_links.click()
    assert [card.url for card in win._link_cards] == [url]
    win._link_cards[0].quick_btn.click()
    wait_for(qapp, lambda: len(win._link_cards) == 2)
    assert win.removed_links.isHidden()


def test_avatars_unique_and_repeatable():
    from localclass.ui.app.main_window import lesson_avatars
    ids = [str(i) for i in range(80)]
    icons = lesson_avatars("class", ids)
    assert len(set(icons.values())) == len(ids)
    assert icons == lesson_avatars("class", ids)
    assert icons["1"] == lesson_avatars("class", ids[:4])["1"]
