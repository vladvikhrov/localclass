"""Журналирование: два независимых потока (ТЗ 14).

* Application log — технический (`logging`, файл logs/YYYY-MM-DD.log, категории через имена логгеров
  localclass.net / files / chat / session / security).
* Event log — что произошло в приложении (файл logs/events-YYYY-MM-DD.log + шина событий для UI).
"""
from __future__ import annotations

import logging
import getpass
import logging.handlers
import os
import re
import time
import zipfile
from collections import deque
from pathlib import Path
from typing import Callable

CATEGORIES = ("net", "files", "chat", "session", "security", "core")


class BusHandler(logging.Handler):
    """Передаёт записи технического лога в шину событий (для вкладки «Логи»)."""

    def __init__(self, publish: Callable[[str, dict], None], ring: int = 5000):
        super().__init__()
        self.publish = publish
        self.records: deque[dict] = deque(maxlen=ring)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            parts = record.name.split(".")
            category = parts[1] if len(parts) > 1 and parts[1] in CATEGORIES else "core"
            item = {
                "ts": record.created,
                "level": record.levelname,
                "category": category,
                "logger": record.name,
                "message": record.getMessage(),
                "peer": getattr(record, "peer", None),
            }
            self.records.append(item)
            self.publish("log.app", item)
        except Exception:  # noqa: BLE001 — логгер не должен ронять приложение
            pass


class DailyFileHandler(logging.Handler):
    """Пишет в logs/<prefix>YYYY-MM-DD.log, файл меняется при смене даты."""

    def __init__(self, directory: Path, prefix: str = ""):
        super().__init__()
        self.directory = directory
        self.prefix = prefix
        self._day = None
        self._fh = None

    def _ensure(self) -> None:
        day = time.strftime("%Y-%m-%d")
        if day != self._day:
            if self._fh:
                self._fh.close()
            self.directory.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.directory / f"{self.prefix}{day}.log", "a", encoding="utf-8")
            self._day = day

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._ensure()
            self._fh.write(self.format(record) + "\n")
            self._fh.flush()
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None
        super().close()


class EventLog:
    """Пользовательский журнал событий приложения."""

    def __init__(self, directory: Path, publish: Callable[[str, dict], None], ring: int = 5000):
        self.publish = publish
        self.records: deque[dict] = deque(maxlen=ring)
        self._handler = DailyFileHandler(directory, prefix="events-")
        self._handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        self._logger = logging.getLogger("localclass.eventlog")
        self._logger.propagate = False
        self._logger.setLevel(logging.INFO)
        self._logger.handlers = [self._handler]

    def write(self, event_type: str, text: str, *, category: str = "chat",
              device_id: str | None = None, event_id: str | None = None, ts: float | None = None) -> None:
        item = {
            "ts": ts or time.time(), "type": event_type, "text": text, "category": category,
            "device_id": device_id, "event_id": event_id,
        }
        self.records.append(item)
        self._logger.info("%s [%s] %s", event_type, category, text)
        self.publish("log.event", item)

    def close(self) -> None:
        self._handler.close()


AUDIT_FILE = "audit.log"


def export_logs(directory: Path, dest_dir: Path, who: str, device_id: str) -> tuple[Path, int]:
    """Выгрузка журналов — только явной командой пользователя, и каждая записывается в audit.log.

    Возвращает путь к zip-архиву и число файлов в нём.
    """
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"LocalClass-logs-{device_id[:8]}-{stamp}.zip"
    names = sorted(p for p in directory.glob("*.log") if p.is_file())
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in names:
            zf.write(path, arcname=path.name)
    try:
        os_user = getpass.getuser()
    except Exception:  # noqa: BLE001 — нет переменных окружения с именем пользователя
        os_user = "?"
    line = (f'{time.strftime("%Y-%m-%d %H:%M:%S")} LOGS_EXPORTED участник="{who}" устройство={device_id[:16]}'
            f' учётная_запись_ОС="{os_user}" файлов={len(names)} куда="{target}"\n')
    with open(directory / AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(line)
    return target, len(names)


_DATED_LOG = re.compile(r"^(?:events-)?(\d{4}-\d{2}-\d{2})\.log$")


def prune_logs(directory: Path, days: int, today: str | None = None) -> int:
    """Удалить журналы (технический и событий) старше days дней. Дата берётся из имени файла.

    Файлы без даты в имени (журнал выгрузок audit.log) не трогаются. Возвращает число удалённых файлов.
    """
    if days <= 0:
        return 0
    today_t = time.mktime(time.strptime(today or time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
    cutoff = time.strftime("%Y-%m-%d", time.localtime(today_t - days * 86400))
    removed = 0
    for path in directory.glob("*.log"):
        m = _DATED_LOG.match(path.name)
        if m and m.group(1) < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


# До 1.4.0 журнал событий писал текст сообщений («Имя → #канал: текст») и URL ссылок.
_LEAKY_LINE = re.compile(r"^(.* MESSAGE_CREATED \[chat\] .*? → #)(\S+?): .*$")
_LEAKY_LINK = re.compile(r"^(.* LINK_CREATED \[chat\] .*?) поделился ссылкой .*$")


def scrub_event_logs(directory: Path) -> int:
    """Вычистить тексты сообщений и URL из старых logs/events-*.log. Возвращает число исправленных строк."""
    fixed = 0
    for path in directory.glob("events-*.log"):
        try:
            lines = path.read_text("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        out, changed = [], 0
        for line in lines:
            clean = line
            m = _LEAKY_LINE.match(line)
            if m:
                ch = m.group(2)
                clean = (m.group(1)[:-len(" → #")] + ": личное сообщение") if ch.startswith("dm:") \
                    else f"{m.group(1)}{ch}: сообщение"
            elif m := _LEAKY_LINK.match(line):
                clean = f"{m.group(1)}: ссылка"
            changed += clean != line
            out.append(clean)
        if changed:
            tmp = path.with_suffix(".tmp")
            try:
                tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
                os.replace(tmp, path)
                fixed += changed
            except OSError:
                pass
    return fixed


def setup_app_logging(directory: Path, publish: Callable[[str, dict], None],
                      level: int = logging.DEBUG, label: str = "") -> BusHandler:
    root = logging.getLogger("localclass")
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    fmt = logging.Formatter(f"%(asctime)s %(levelname)-8s {label}%(name)s: %(message)s")
    fh = DailyFileHandler(directory)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    bus = BusHandler(publish)
    root.addHandler(bus)
    return bus
