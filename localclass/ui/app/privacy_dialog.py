"""Экран прозрачности: что видит преподаватель и что хранится на компьютере (текст — localclass/privacy.py)."""
from __future__ import annotations

from PySide6.QtWidgets import QDialog, QHBoxLayout, QTextBrowser, QVBoxLayout

from ...privacy import TITLE, notice_html
from .widgets import button, label


class PrivacyDialog(QDialog):
    def __init__(self, node, parent=None):
        super().__init__(parent)
        self.setWindowTitle(TITLE)
        self.setModal(True)
        self.resize(720, 640)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(12)
        lay.addWidget(label(TITLE, "h2", wrap=True))
        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(False)
        self.view.setHtml(notice_html(node.paths, node.limits))
        lay.addWidget(self.view, 1)
        lay.addWidget(label("Этот текст всегда можно открыть снова: «Настройки» → «Что хранится на этом компьютере».",
                            "muted", wrap=True))
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button("Понятно", "primaryButton", self.accept, min_height=40))
        lay.addLayout(row)
