"""Окно истории диктовок — вернуть текст, который не вставился.

Оформлено в том же стиле, что и настройки (ios.py): записи сгруппированы
по дням, у каждой — время, режим и кнопка «Скопировать»; поиск по тексту.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from . import i18n, inserter, ios
from .i18n import t

MODE_TITLES = {"clean": "чистовик", "raw": "как есть", "translate": "перевод", "edit": "правка",
               "claude": "ответ Claude"}
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
          "октября", "ноября", "декабря")
MONTHS_EN = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
             "October", "November", "December")
PREVIEW_CHARS = 320


def day_title(day: date, today: date | None = None) -> str:
    today = today or date.today()
    if day == today:
        return t("Сегодня")
    if day == today - timedelta(days=1):
        return t("Вчера")
    if i18n.language() == "en":
        text = f"{MONTHS_EN[day.month - 1]} {day.day}"
    else:
        text = f"{day.day} {MONTHS[day.month - 1]}"
    return text if day.year == today.year else f"{text} {day.year}"


def parse_at(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def group_by_day(items: list[dict], query: str = "") -> list[tuple[date | None, list[dict]]]:
    """Записи (новые сверху) → [(день, записи)]; query отбирает по тексту без учёта регистра."""
    query = query.strip().casefold()
    groups: list[tuple[date | None, list[dict]]] = []
    for entry in items:
        text = entry.get("text", "")
        if query and query not in text.casefold():
            continue
        at = parse_at(entry.get("at", ""))
        day = at.date() if at else None
        if groups and groups[-1][0] == day:
            groups[-1][1].append(entry)
        else:
            groups.append((day, [entry]))
    return groups


def preview_text(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS - 1].rstrip() + "…"


class EntryRow(QFrame):
    """Строка записи: время · режим сверху, текст, кнопка «Скопировать» справа."""

    def __init__(self, entry: dict, on_copy, parent=None) -> None:
        super().__init__(parent)
        self.entry = entry
        self.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 14, 12)
        layout.setSpacing(14)

        col = QVBoxLayout()
        col.setSpacing(4)
        at = parse_at(entry.get("at", ""))
        mode = entry.get("mode", "")
        meta = " · ".join(part for part in (
            at.strftime("%H:%M") if at else "",
            t(MODE_TITLES[mode]) if mode in MODE_TITLES else mode,
        ) if part)
        col.addWidget(ios.label(meta, 8.8, "muted"))
        body = ios.label(preview_text(entry.get("text", "")), 10.5, "ink", wrap=True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setCursor(Qt.IBeamCursor)
        col.addWidget(body)
        layout.addLayout(col, 1)

        self.copy = ios.pill_button(t("Скопировать"), height=28)
        self.copy.clicked.connect(lambda: on_copy(self))
        layout.addWidget(self.copy, 0, Qt.AlignTop)

    def mark_copied(self) -> None:
        self.copy.setText(t("Скопировано"))
        QTimer.singleShot(1400, lambda: self.copy.setText(t("Скопировать")))


class HistoryDialog(QDialog):
    def __init__(self, history, parent=None) -> None:
        super().__init__(parent)
        self.history = history
        th = ios.theme()
        self.setWindowTitle(t("Шёпот — история"))
        self.setMinimumSize(560, 420)
        self.resize(720, 600)
        self.setStyleSheet(f"QDialog {{ background: {th.bg}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        head = QWidget()
        head_layout = QHBoxLayout(head)
        head_layout.setContentsMargins(32, 26, 32, 14)
        head_layout.setSpacing(16)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(ios.label(t("История"), 22, "ink", QFont.Bold, display=True))
        self.lead = ios.label("", 10, "muted")
        titles.addWidget(self.lead)
        head_layout.addLayout(titles, 1)
        self.search = QLineEdit()
        self.search.setPlaceholderText(t("Поиск"))
        self.search.setClearButtonEnabled(True)
        self.search.setFocusPolicy(Qt.ClickFocus)
        self.search.setFixedSize(220, 34)
        self.search.setStyleSheet(
            f"QLineEdit {{ border: 1.5px solid transparent; border-radius: 10px; background: {th.raised};"
            f" padding: 0 12px; font-family: '{ios.FONT}'; font-size: 10.5pt; color: {th.ink}; }}"
            f"QLineEdit:focus {{ border-color: {th.accent}; }}")
        self.search.textChanged.connect(self._reload)
        head_layout.addWidget(self.search, 0, Qt.AlignBottom)
        root.addWidget(head)

        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.NoFrame)
        handle = "rgba(255,255,255,0.18)" if th.dark else "rgba(0,0,0,0.22)"
        self.area.setStyleSheet(
            f"QScrollArea {{ background: {th.bg}; border: 0; }}"
            "QScrollBar:vertical { width: 10px; background: transparent; margin: 6px 2px; }"
            f"QScrollBar::handle:vertical {{ background: {handle}; border-radius: 3px; min-height: 40px; }}"
            "QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page,"
            " QScrollBar::sub-page { height: 0; background: transparent; }")
        root.addWidget(self.area, 1)

        foot = QWidget()
        foot.setObjectName("foot")
        foot.setStyleSheet(f"#foot {{ background: {th.sidebar}; border-top: 1px solid {th.line}; }}")
        foot_layout = QHBoxLayout(foot)
        foot_layout.setContentsMargins(32, 12, 32, 12)
        self.clear_button = ios.pill_button(t("Очистить историю"), height=32)
        self.clear_button.setStyleSheet(self.clear_button.styleSheet().replace(th.link, th.bad[1]))
        self.clear_button.clicked.connect(self._clear)
        foot_layout.addWidget(self.clear_button)
        foot_layout.addStretch(1)
        foot_layout.addWidget(ios.label(t("Хранится только на этом компьютере"), 9, "faint"))
        foot_layout.addSpacing(12)
        done = ios.pill_button(t("Готово"), primary=True, height=32)
        done.setMinimumWidth(96)
        done.clicked.connect(self.accept)
        foot_layout.addWidget(done)
        root.addWidget(foot)

        self._reload()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        ios.dark_title_bar(self, ios.theme().bg)

    # ------------------------------------------------------------------ список
    def _reload(self, *_args) -> None:
        th = ios.theme()
        items = self.history.items()
        query = self.search.text()
        groups = group_by_day(items, query)
        count = len(items)
        self.lead.setText(t("Последние {n} {word}", n=count,
                            word=i18n.plural(count, ("диктовка", "диктовки", "диктовок"),
                                             ("dictation", "dictations")))
                          if count else t("Пока пусто"))
        self.clear_button.setEnabled(bool(count))

        inner = QWidget()
        inner.setObjectName("historyInner")
        inner.setStyleSheet(f"#historyInner {{ background: {th.bg}; }}")
        col = QVBoxLayout(inner)
        col.setContentsMargins(32, 6, 32, 28)
        col.setSpacing(22)
        if not groups:
            col.addStretch(1)
            col.addWidget(self._empty(bool(query) and bool(items)), 0, Qt.AlignHCenter)
            col.addStretch(2)
        for day, entries in groups:
            group = QWidget()
            g_layout = QVBoxLayout(group)
            g_layout.setContentsMargins(0, 0, 0, 0)
            g_layout.setSpacing(8)
            title = ios.label((day_title(day) if day else t("Без даты")).upper(), 8.6, "muted", QFont.DemiBold)
            f = title.font()
            f.setLetterSpacing(QFont.AbsoluteSpacing, 0.6)
            title.setFont(f)
            title.setContentsMargins(16, 0, 0, 0)
            g_layout.addWidget(title)
            card = ios.Card()
            c_layout = QVBoxLayout(card)
            c_layout.setContentsMargins(0, 0, 0, 0)
            c_layout.setSpacing(0)
            for i, entry in enumerate(entries):
                if i:
                    line = QFrame()
                    line.setFixedHeight(1)
                    line.setStyleSheet(f"background: {th.line}; margin-left: 16px;")
                    c_layout.addWidget(line)
                c_layout.addWidget(EntryRow(entry, self._copy))
            g_layout.addWidget(card)
            col.addWidget(group)
        if groups:
            col.addStretch(1)
        self.area.setWidget(inner)

    def _empty(self, nothing_found: bool) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setSpacing(6)
        icon = QLabel("⌕" if nothing_found else "🎙")
        icon.setAlignment(Qt.AlignCenter)
        icon.setFont(ios.font(26))
        icon.setStyleSheet(f"color: {ios.theme().faint}; background: transparent;")
        layout.addWidget(icon)
        title = ios.label(t("Ничего не нашлось") if nothing_found else t("Здесь появятся ваши диктовки"),
                          12, "ink", QFont.DemiBold)
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)
        hint = ios.label(t("Попробуйте другое слово") if nothing_found
                         else t("Если текст не вставился, его можно скопировать отсюда"), 10, "muted")
        hint.setAlignment(Qt.AlignCenter)
        layout.addWidget(hint)
        return box

    # ---------------------------------------------------------------- действия
    def _copy(self, row: EntryRow) -> None:
        text = row.entry.get("text", "")
        if text:
            inserter.set_clipboard_text(text)
            row.mark_copied()

    def _clear(self) -> None:
        answer = QMessageBox.question(
            self, t("Очистить историю"), t("Удалить все записи истории? Это нельзя отменить."),
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer != QMessageBox.Yes:
            return
        self.history.clear()
        self._reload()
