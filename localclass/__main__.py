"""GUI-точка входа: `python -m localclass` (или LocalClass.exe). Аргументы те же, что у localclass.node."""
from __future__ import annotations

import os
import sys

# High-DPI должен быть включён ДО создания QApplication и до импорта Qt-модулей (ТЗ v1.3, 1.1):
# на ноутбуках с масштабом 125 %/150 % иначе получаются обрезанные подписи и наложения.
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")


def main(argv: list[str] | None = None) -> int:
    from .node import build_parser, make_node
    args = build_parser().parse_args(argv)
    import hashlib
    from pathlib import Path
    from .config import default_data_dir
    from PySide6.QtCore import QLockFile
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QMessageBox

    from .ui.app.bridge import Bridge
    from .ui.app.main_window import MainWindow
    from .ui.app.style import qss, set_icon_dir

    # масштабирование экрана 125 %/150 % на ноутбуках: округляем геометрию, иконки — под DPI
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("LocalClass")
    app.setApplicationDisplayName("LocalClass")
    app.setQuitOnLastWindowClosed(True)
    app.setStyle("Fusion")
    # Claim the profile before opening SQLite, including when restoring a hidden window.
    root = Path(args.data or default_data_dir()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    name = "localclass-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:24]
    lock = QLockFile(str(root / "window.lock"))
    if not lock.tryLock(0):
        client = QLocalSocket()
        client.connectToServer(name)
        if client.waitForConnected(1000):
            client.disconnectFromServer()
            return 0
        QMessageBox.warning(None, "LocalClass", "Профиль занят. Откройте LocalClass через системную панель.")
        return 1
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.UserAccessOption)
    QLocalServer.removeServer(name)
    server.listen(name)
    node = make_node(args)
    set_icon_dir(node.paths.root / "icons")    # иконки стрелок рисуются рядом с данными узла
    app.setStyleSheet(qss(node.settings.theme))

    bridge = Bridge(node)
    try:
        bridge.start()
    except RuntimeError as e:
        QMessageBox.critical(None, "LocalClass", f"Не удалось запустить узел:\n{e}\n\n"
                             "Возможно, порт занят другим экземпляром LocalClass. Измените порт (--port) "
                             "или закройте другой экземпляр.")
        return 1
    win = MainWindow(bridge)
    def restore():
        while server.hasPendingConnections():
            client = server.nextPendingConnection()
            client.close()
            client.deleteLater()
        win.restore_window()

    server.newConnection.connect(restore)
    win.show()
    if args.create_session:
        bridge.call(node.create_session(args.create_session), lambda _: win.on_session_created({"code": ""}),
                    lambda m: win.toast.show_message(m, "error"))
    elif args.join_code:
        bridge.call(node.join_by_code(args.join_code), lambda _: win.on_joined(),
                    lambda m: win.toast.show_message(m, "error"))
    code = app.exec()
    win.shutdown()
    server.close()
    lock.unlock()
    return code


if __name__ == "__main__":
    sys.exit(main())
