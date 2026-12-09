"""Контроллер приложения: горячая клавиша → запись → текст → вставка."""

from __future__ import annotations

import sys
import threading
import time
import winsound
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QRectF, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction, QActionGroup, QColor, QDesktopServices, QIcon, QPainter, QPixmap,
)
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

import os

from . import (
    audio, clipshot, errlog, ghost, hotkeys, inserter, island_place, jump, learn, polish, providers,
    claude_reply, context, live, logo, selection, stats, stt, updates,
)
from .config import Config
from .history import History
from .history_ui import HistoryDialog
from .stats_ui import StatsDialog
from .hotkeys import HotkeyManager
from . import claude_bridge, ios
from .claude_island import ClaudeIsland
from .edit_panel import EditPanel
from .jump_panel import JumpPanel
from .hud import Hud
from .i18n import language, set_language, t
from .settings_ui import SettingsDialog, mode_labels, tone_labels

APP_TITLE = "Шёпот"

# когда сверять вставленный текст с окном: через 20 с и через минуту, плюс при
# следующем нажатии горячей клавиши; дольше 10 минут вставку не помним
LEARN_CHECKS_MS = (20_000, 60_000)
LEARN_WINDOW_S = 600

IDLE_COLOR = QColor(76, 155, 255)       # курсор знака: ждёт
ACTIVE_COLOR = QColor(255, 159, 10)     # пишет — оранжевый, как лампа острова
BUSY_COLOR = QColor(255, 214, 10)       # обрабатывает

# Сколько ждать сервер, прежде чем сдаться: SDK сам ждёт до 120 с на запрос и
# повторяет его, то есть зависшая сеть держала бы Шёпот минутами. Длинной записи
# распознавание честно нужно дольше, поэтому запас растёт с её длиной.
PROCESS_BASE_S = 30.0
PROCESS_PER_AUDIO_S = 0.5


def process_deadline(seconds: float) -> float:
    return PROCESS_BASE_S + PROCESS_PER_AUDIO_S * max(0.0, seconds)


JOB_THREADS = {"shepot-pipeline", "shepot-insert", "shepot-edit", "shepot-claude-reply"}


class _Job:
    """Одна диктовка в обработке. Брошенная (Esc, дедлайн) — её поздний результат не вставляется."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.transcript: str | None = None        # распознано; чистка ещё может идти
        self.abandoned = False
        self.raw_delivered = False                # по дедлайну вставлен сырой текст
        self.edit = False                         # правка выделенного, а не диктовка
        self.wav: bytes | None = None             # запись — чтобы повторить, если сервер не ответил


def make_icon(color: QColor) -> QIcon:
    """Знак Шёпота для трея; курсор окрашен по состоянию."""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    logo.draw(painter, QRectF(0, 0, 64, 64), caret=color)
    painter.end()
    return QIcon(pixmap)


def _log_edit(info: dict) -> None:
    """Журнал поиска выделения: какое окно, каким способом, сколько символов. Сам текст не пишем."""
    try:
        from .config import CONFIG_DIR
        path = CONFIG_DIR / "edit.log"
        if path.exists() and path.stat().st_size > 64_000:
            path.unlink()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{stamp} {info}\n")
    except Exception:
        pass


def _beep(frequency: int, duration: int) -> None:
    threading.Thread(
        target=lambda: _safe_beep(frequency, duration), daemon=True
    ).start()


def _safe_beep(frequency: int, duration: int) -> None:
    try:
        winsound.Beep(frequency, duration)
    except RuntimeError:
        pass


class Controller(QObject):
    # сигналы приходят из потоков keyboard/записи — Qt сам ставит их в очередь
    requestStart = Signal()
    internalError = Signal()                  # упал поток задачи — не оставлять «обработку» навсегда
    mainThreadError = Signal()                # исключение в слоте Qt
    requestFinish = Signal()
    requestCancel = Signal()
    levelChanged = Signal(float)
    resultReady = Signal(str, float)
    jobDone = Signal(object, str)             # _Job, готовый текст
    jobFailed = Signal(object, str)           # _Job, сообщение
    jobPolishFailed = Signal(object, str)     # _Job, сообщение
    inserted = Signal(bool)
    failed = Signal(str)
    polishFailed = Signal(str)
    insertFailed = Signal(str)
    selectionFound = Signal(str)
    editReady = Signal(str)
    termsLearned = Signal(list)
    requestJump = Signal()
    requestReply = Signal()
    replySent = Signal(str)
    replyFailed = Signal(str)
    jumpStep = Signal(str)
    jumpDone = Signal(int)

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        self.cfg = Config()
        set_language(self.cfg.get("ui_language"))
        island_place.PLACE.bind(self.cfg)          # остров помнит, куда его перетащили
        self.history = History(int(self.cfg.get("history_limit")))
        self.stats = stats.Stats(history_items=self.history.items())
        self.hud = Hud()
        self.hud.keep_ear = bool(self.cfg.get("hud"))
        QTimer.singleShot(0, self.hud.rest)        # остров прилип к краю — ушко видно сразу
        self.recorder = audio.Recorder(
            on_level=self.levelChanged.emit,
            on_auto_stop=self.requestFinish.emit,
        )
        self.hotkeys = HotkeyManager(
            on_press=self.requestStart.emit,
            on_release=self.requestFinish.emit,
            on_cancel=self.requestCancel.emit,
        )
        self._busy = False
        self._job: _Job | None = None              # диктовка, которую сейчас обрабатываем
        # голосовая правка: выделение забирается в фоне, пока человек говорит
        self._selection: str | None = None
        self._selection_ready = threading.Event()
        self._selection_ready.set()
        self._job_is_edit = False
        self._polish_warning = ""                  # чистка не удалась: покажем после вставки
        self._failed_audio: tuple[bytes, float] | None = None   # запись, которая не распозналась
        self._deliver_to_clipboard = False                       # повтор из меню: результат — в буфер
        self._target_window = 0
        self._target_is_terminal = False
        self._target_app = ""
        # одна диктовка: распознавание на лету и контекст окна (ждём, пока прочитается)
        self._live: live.LiveTranscriber | None = None
        self._ctx: tuple[dict, threading.Event] = ({"ctx": context.WindowContext()}, threading.Event())
        self._stopped_at = 0.0
        # голосовой ответ Claude Code: кому отвечаем в этой записи и в обработке
        self._reply = None
        self._job_reply = None
        self.reply_keys = HotkeyManager(
            on_press=self.requestReply.emit,
            on_release=self.requestFinish.emit,
            on_cancel=self.requestCancel.emit,
        )
        self.requestReply.connect(self.start_reply)
        self.replySent.connect(self._reply_sent)
        self.replyFailed.connect(self._reply_failed)
        self._last_insert: tuple[int, str, float] | None = None
        self.edit_panel = EditPanel()
        self._settings_dialog: SettingsDialog | None = None
        self._history_dialog: HistoryDialog | None = None
        self._stats_dialog: StatsDialog | None = None

        # прыжок в проект: своя клавиша, отдельная от диктовки
        self.jump_keys = HotkeyManager(
            on_press=self.requestJump.emit, on_release=lambda: None, on_cancel=lambda: None,
        )
        self.jump_panel = JumpPanel()
        self.jump_panel.chosen.connect(self._jump_to)
        self.jump_panel.optionsChanged.connect(self._jump_options)
        self.jump_panel.pinToggled.connect(self._jump_pin)
        self.requestJump.connect(self.open_jump)
        self.jumpStep.connect(self._jump_progress)
        self.jumpDone.connect(self._jump_finished)
        self._jumping: dict | None = None
        jump.warm_tools()                      # codex ищется около секунды — заранее
        self.ghost = ghost.Ghost(parent=self, dictation_hud=self.hud)

        self.clipshot = clipshot.Watcher(self.cfg, parent=self)
        self.clipshot.captured.connect(self._report_screenshot)

        self.requestStart.connect(self.start_dictation)
        self.requestFinish.connect(self.finish_dictation)
        self.requestCancel.connect(self._cancel_pressed)
        self.levelChanged.connect(self.hud.set_level)
        self.resultReady.connect(self._deliver)
        self.jobDone.connect(self._job_done)
        self.jobFailed.connect(self._job_failed)
        self.jobPolishFailed.connect(self._job_polish_failed)
        self.inserted.connect(self._report_insertion)
        self.failed.connect(self._show_error)
        self.polishFailed.connect(self._polish_failed)
        self.insertFailed.connect(self._insert_failed)
        self.selectionFound.connect(self._open_edit_panel)
        self.editReady.connect(self._deliver_edit)
        self.termsLearned.connect(self._remember_terms)
        self.edit_panel.chosen.connect(self._run_edit)
        self.edit_panel.cancelled.connect(self._edit_cancelled)

        self.internalError.connect(self._recover)
        self.mainThreadError.connect(lambda: self._recover(only_without_job=True))
        self._chain_excepthooks()

        self.tray = QSystemTrayIcon(make_icon(IDLE_COLOR))
        self.tray.activated.connect(self._tray_activated)
        self._build_menu()
        self.tray.show()

        self._apply_hotkeys(announce=False)
        self.clipshot.set_enabled(bool(self.cfg.get("clipshot")))
        self.ghost.set_enabled(bool(self.cfg.get("ghost")))
        # остров сессий Claude Code: мост слушает хуки на 127.0.0.1
        self.claude_bridge = claude_bridge.Bridge()
        self.claude_island = ClaudeIsland(self.claude_bridge, self.hud)
        self.ghost.claude_island = self.claude_island
        if not self.claude_bridge.start():
            _log_edit({"claude_bridge": self.claude_bridge.error})
        self._sync_claude_island()
        self.updates = updates.Checker(parent=self)
        self.updates.found.connect(self._update_found)
        self.updates.set_enabled(bool(self.cfg.get("check_updates")))
        self._warm_up()
        # первый запуск: без ключа диктовать нечем — сразу открываем настройки
        QTimer.singleShot(500, self._prompt_for_key_if_needed)

    def _prompt_for_key_if_needed(self) -> None:
        if providers.missing_key(self.cfg) is None:
            return
        self.tray.showMessage(
            t(APP_TITLE),
            t("Вставьте ключ API, и можно диктовать."),
            QSystemTrayIcon.Information,
            5000,
        )
        self.open_settings(focus_keys=True)

    # ------------------------------------------------------------------ трей
    def _build_menu(self) -> None:
        menu = QMenu()

        # пункт появляется, только когда на GitHub есть версия новее
        self.update_action = QAction("", menu)
        self.update_action.setVisible(False)
        self.update_action.triggered.connect(self._open_update)
        menu.addAction(self.update_action)
        if getattr(self, "_update_version", ""):           # меню собирают заново при смене языка
            self.update_action.setText(t("Скачать версию {version}", version=self._update_version))
            self.update_action.setVisible(True)
        else:
            self._update_url = updates.RELEASES_URL

        self.dictate_action = QAction(t("Начать диктовку"), menu)
        self.dictate_action.triggered.connect(self.toggle_dictation)
        menu.addAction(self.dictate_action)

        self.clipshot_action = QAction(t("Скриншоты в терминал"), menu, checkable=True)
        self.clipshot_action.setChecked(bool(self.cfg.get("clipshot")))
        self.clipshot_action.setToolTip(
            t("Win+Shift+S — и Ctrl+V вставит путь к снимку вместо картинки")
        )
        self.clipshot_action.toggled.connect(self.set_clipshot)
        menu.addAction(self.clipshot_action)

        self.retry_action = QAction(t("Повторить распознавание"), menu)
        self.retry_action.setToolTip(t("Отправить ещё раз запись, которая не распозналась"))
        self.retry_action.setVisible(self._failed_audio is not None)
        self.retry_action.triggered.connect(self.retry_failed)
        menu.addAction(self.retry_action)

        self.jump_action = QAction(t("Прыжок в проект…"), menu)
        self.jump_action.triggered.connect(self.open_jump)
        menu.addAction(self.jump_action)
        menu.addSeparator()

        mode_menu = menu.addMenu(t("Режим"))
        self._mode_group = QActionGroup(menu)
        self._mode_group.setExclusive(True)
        for value, label in mode_labels():
            action = QAction(label, menu, checkable=True)
            action.setData(value)
            action.setChecked(self.cfg.get("mode") == value)
            action.triggered.connect(lambda _c, v=value: self._set("mode", v))
            self._mode_group.addAction(action)
            mode_menu.addAction(action)

        tone_menu = menu.addMenu(t("Тон"))
        self._tone_group = QActionGroup(menu)
        self._tone_group.setExclusive(True)
        for value, label in tone_labels():
            action = QAction(label, menu, checkable=True)
            action.setData(value)
            action.setChecked(self.cfg.get("tone") == value)
            action.triggered.connect(lambda _c, v=value: self._set("tone", v))
            self._tone_group.addAction(action)
            tone_menu.addAction(action)

        menu.addSeparator()
        stats_action = QAction(t("Статистика…"), menu)
        stats_action.triggered.connect(self.open_stats)
        menu.addAction(stats_action)

        history_action = QAction(t("История…"), menu)
        history_action.triggered.connect(self.open_history)
        menu.addAction(history_action)

        log_action = QAction(t("Журнал ошибок…"), menu)
        log_action.triggered.connect(self.open_error_log)
        menu.addAction(log_action)

        settings_action = QAction(t("Настройки…"), menu)
        settings_action.triggered.connect(lambda: self.open_settings())
        menu.addAction(settings_action)

        menu.addSeparator()
        quit_action = QAction(t("Выход"), menu)
        quit_action.triggered.connect(self.quit)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self._menu = menu
        self._menu_language = language()
        self._update_tooltip()

    def _update_tooltip(self) -> None:
        mode = dict(mode_labels()).get(self.cfg.get("mode"), "")
        self.tray.setToolTip(
            f"{t(APP_TITLE)}\n{self._hotkey_hint()}\n{mode}"
        )

    def _hotkey_hint(self) -> str:
        start = hotkeys.display(self.cfg.get("hotkey"))
        if self.cfg.get("hotkey_mode") == "pair":
            return t("{start} — начать, {stop} — вставить", start=start,
                     stop=hotkeys.display(self.cfg.get('hotkey_stop')))
        if self.cfg.get("hotkey_mode") == "ptt":
            return t("держать {start} — диктовка", start=start)
        return t("{start} — диктовка", start=start)

    def _tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_dictation()

    def _set(self, key: str, value) -> None:
        self.cfg.set(key, value)
        if not self.cfg.save():
            self._show_error(t("Настройка не сохранилась: файл занят другой программой. Подробности в журнале ошибок"))
        self._update_tooltip()

    # ------------------------------------------------------------ скриншоты
    def set_clipshot(self, enabled: bool) -> None:
        """Тумблер: перехват картинок из буфера включается сразу, без перезапуска."""
        enabled = bool(enabled)
        changed = enabled != self.clipshot.enabled
        self.clipshot.set_enabled(enabled)
        self._set("clipshot", enabled)
        if self.clipshot_action.isChecked() != enabled:
            # пришли из настроек, а не из меню — галочку правим молча
            self.clipshot_action.blockSignals(True)
            self.clipshot_action.setChecked(enabled)
            self.clipshot_action.blockSignals(False)
        if changed and self.cfg.get("hud"):
            message = t("Скриншоты в терминал") if enabled else t("Перехват скриншотов выключен")
            self.hud.show_state("done", message, hide_after=1.4)

    def _update_found(self, version: str, url: str) -> None:
        self._update_url, self._update_version = url, version
        self.update_action.setText(t("Скачать версию {version}", version=version))
        self.update_action.setVisible(True)
        if self.cfg.get("update_notified") != version:        # всплывашка — один раз на версию
            self.cfg.set("update_notified", version)
            self.cfg.save()
            self.tray.showMessage(t(APP_TITLE), t("Вышла версия {version}. Скачать — в меню значка.", version=version),
                                  QSystemTrayIcon.Information, 6000)

    def _open_update(self) -> None:
        QDesktopServices.openUrl(QUrl(self._update_url))

    def _report_screenshot(self, _path: str) -> None:
        if self.cfg.get("hud"):
            self.hud.show_state("done", t("Скрин → путь в буфере"), hide_after=1.2)
        if self.cfg.get("play_sounds"):
            _beep(1180, 45)

    # ----------------------------------------------------------- горячие клавиши
    def _apply_hotkeys(self, announce: bool = True) -> bool:
        try:
            self.hotkeys.apply(
                self.cfg.get("hotkey"),
                self.cfg.get("hotkey_mode"),
                self.cfg.get("cancel_key"),
                self.cfg.get("hotkey_stop") or "",
            )
        except Exception as exc:
            if announce:
                QMessageBox.warning(
                    None, t(APP_TITLE), t("Не удалось назначить горячую клавишу: {error}", error=exc)
                )
            return False
        finally:
            self._apply_jump_key(announce)
            self._apply_reply_key(announce)
        self._update_tooltip()
        return True

    def _apply_jump_key(self, announce: bool) -> None:
        if not self.cfg.get("jump"):
            self.jump_keys.stop()
            return
        key = self.cfg.get("jump_hotkey") or "win+j"
        try:
            self.jump_keys.apply(key, "ptt", "")
        except Exception as exc:
            _log_edit({"jump_hotkey": str(exc)})
            if announce:
                QMessageBox.warning(None, t(APP_TITLE), t("Не удалось назначить клавишу прыжка: {error}", error=exc))
            return
        self.jump_action.setText(t("Прыжок в проект…") + "\t" + hotkeys.display(key))

    def _apply_reply_key(self, announce: bool) -> None:
        if not self.cfg.get("claude_reply"):
            self.reply_keys.stop()
            return
        key = self.cfg.get("claude_reply_hotkey") or "ctrl+alt+space"
        try:
            self.reply_keys.apply(key, "toggle", self.cfg.get("cancel_key"))
        except Exception as exc:
            _log_edit({"claude_reply_hotkey": str(exc)})
            if announce:
                QMessageBox.warning(None, t(APP_TITLE), t("Не удалось назначить клавишу ответа Claude: {error}", error=exc))

    def _notify_keys_stopped(self) -> None:
        self.hotkeys.notify_stopped()
        self.reply_keys.notify_stopped()

    # ------------------------------------------------------- ответ Claude Code
    def start_reply(self) -> None:
        """Клавиша ответа: диктовка уйдёт не в активное окно, а в терминал сессии Claude Code."""
        if self._busy or self.recorder.is_recording or self.edit_panel.isVisible():
            self.reply_keys.notify_stopped()
            return
        target = self.claude_bridge.reply_target()
        if target is None:
            self.reply_keys.notify_stopped()
            if self.cfg.get("hud"):
                self.hud.show_state("error", t("Нет сессии Claude Code для ответа"), hide_after=2.2)
            return
        self._reply = target
        self.start_dictation()
        if not self.recorder.is_recording:
            self._reply = None
            self.reply_keys.notify_stopped()

    # ------------------------------------------------------------ прыжок
    def open_jump(self) -> None:
        if self.jump_panel.isVisible():
            self.jump_panel.close_panel()          # повторное нажатие закрывает
            return
        root = Path(self.cfg.get("jump_root") or str(jump.default_root()))
        projects = jump.scan(root, self.cfg.get("jump_recent") or {}, self.cfg.get("jump_pinned") or [])
        if not projects:
            self._show_error(t("Нет проектов в папке {folder}", folder=root))
            return
        self.jump_panel.open(projects, self.cfg.get("jump_options") or {},
                             self.cfg.get("jump_pinned") or [], root.name)

    def _jump_options(self, key: str, options: dict) -> None:
        saved = dict(self.cfg.get("jump_options") or {})
        saved[key] = options
        self._set("jump_options", saved)

    def _jump_pin(self, key: str) -> None:
        pinned = list(self.cfg.get("jump_pinned") or [])
        if key in pinned:
            pinned.remove(key)
        else:
            pinned.append(key)
        self._set("jump_pinned", pinned)

    def _jump_to(self, project, options: dict, terminal_only: bool) -> None:
        try:
            plan = jump.start(project, options, terminal_only,
                              on_step=self.jumpStep.emit, on_done=self.jumpDone.emit)
        except OSError as exc:
            self._show_error(t("Не открылось: {error}", error=exc))
            return
        recent = dict(self.cfg.get("jump_recent") or {})
        recent[str(project.path)] = time.time()
        # помним последние 30 проектов
        self._set("jump_recent", dict(sorted(recent.items(), key=lambda kv: kv[1])[-30:]))
        self._jumping = {"project": project, "plan": plan, "done": set()}
        self._jump_progress()

    def _jump_progress(self, part: str = "") -> None:
        state = self._jumping
        if not state or not self.cfg.get("hud"):
            return
        if part:
            state["done"].add(part)
        names = {"code": "VS Code", "terminal": t("терминал")}
        steps = [names[p] + (" ✓" if p in state["done"] else " …") for p in state["plan"].parts]
        if state["plan"].web:
            steps.append(t("браузер") + " ✓")
        message = " · ".join([state["project"].name] + steps)
        self.hud.show_state("processing", message)

    def _jump_finished(self, count: int) -> None:
        state, self._jumping = self._jumping, None
        if not state or not self.cfg.get("hud"):
            return
        plan, project = state["plan"], state["project"]
        if not plan.parts:
            text = f"{project.name} · " + (t("ничего не отмечено") if not plan.web else t("браузер"))
        elif "reuse" in (plan.editor, plan.terminal) and "new" not in (plan.editor, plan.terminal):
            text = f"{project.name} · " + t("переключился")
        elif count < len(plan.parts):
            text = f"{project.name} · " + t("открываю дольше обычного")
        else:
            text = f"{project.name} · " + (t("1 окно готово") if count == 1 else t("{count} окна готовы", count=count))
        self.hud.show_state("done", text, hide_after=2.4, hint=project.branch)

    # ------------------------------------------------------------------ поток
    def toggle_dictation(self) -> None:
        if self.recorder.is_recording:
            self.finish_dictation()
        else:
            self.start_dictation()

    def start_dictation(self) -> None:
        self._check_learning()                        # до новой вставки сверяем прошлую
        if self.edit_panel.isVisible():
            self.edit_panel.cancel()                  # повторное нажатие закрывает панель правки
            self._notify_keys_stopped()               # запись не началась
            return
        if self._busy or self.recorder.is_recording:
            if self._busy and not self.recorder.is_recording:
                self._notify_keys_stopped()
                msg = t("Ещё обрабатываю предыдущую запись")
                if self.cfg.get("hud"):
                    self.hud.show_state("processing", msg)
                else:
                    self.tray.showMessage(t(APP_TITLE), msg, QSystemTrayIcon.Information, 1500)
            return
        if providers.missing_key(self.cfg) is not None:
            self._notify_keys_stopped()
            self._show_error(t("Не указан ключ API — откройте настройки"))
            self._prompt_for_key_if_needed()
            return
        # окно, в котором человек работал: в него вернём фокус и вставим правку
        self._target_window = selection.foreground_window()
        self._target_app = selection.foreground_app()
        self._target_is_terminal = selection.is_terminal(self._target_app)
        self._begin_live()                            # до записи: иначе первые блоки пройдут мимо
        started = self.recorder.start(
            device_index=self.cfg.get("input_device"),
            max_seconds=float(self.cfg.get("max_seconds")),
        )
        if not started:
            self._drop_live()
            self._notify_keys_stopped()
            self._show_error(t("Микрофон недоступен: {error}", error=self.recorder.error))
            return
        self.tray.setIcon(make_icon(ACTIVE_COLOR))
        if self.cfg.get("play_sounds"):
            _beep(880, 55)
        if self.cfg.get("hud"):
            self.hud.show_state("listening", f"→ {self._reply.name}" if self._reply else "")
        # Запись идёт сразу, чтобы не потерять первые слова. Параллельно смотрим,
        # нет ли выделения: если есть — это не диктовка, а правка, запись отменяем.
        self._selection = None
        self._selection_ready.set()
        if self.cfg.get("voice_edit") and self._reply is None:
            self._selection_ready.clear()
            threading.Thread(target=self._grab_selection, daemon=True,
                             name="shepot-selection").start()

    def _begin_live(self) -> None:
        """Контекст окна читается в фоне; длинная запись распознаётся кусками по ходу."""
        snapshot = _Snapshot(self.cfg.as_dict())
        holder, ready = {"ctx": context.WindowContext()}, threading.Event()
        self._ctx = (holder, ready)
        if snapshot.get("window_context") and self._reply is None:   # ответ Claude — не в это окно
            app, hwnd = self._target_app, self._target_window

            def grab() -> None:
                try:
                    holder["ctx"] = context.capture(app, hwnd)
                except Exception:
                    pass
                finally:
                    ready.set()

            threading.Thread(target=grab, daemon=True, name="shepot-context").start()
        else:
            ready.set()

        self._live = None
        if snapshot.get("live_transcribe"):
            base = stt.build_hint(snapshot)

            def transcribe(wav: bytes, previous: str) -> str:
                ready.wait(1.0)
                return stt.transcribe(wav, snapshot,
                                      hint=context.stt_hint(base, holder["ctx"], previous))

            self._live = live.LiveTranscriber(transcribe)
        self.recorder.on_block = self._live.feed if self._live else None

    def _drop_live(self) -> None:
        self.recorder.on_block = None
        current, self._live = self._live, None
        if current is not None:
            current.cancel()

    def _grab_selection(self) -> None:
        try:
            text = selection.grab(before_send=lambda: self.hotkeys.ignore_other_keys(0.5))
        except Exception as exc:
            text = None
            selection.last["error"] = repr(exc)
        self._selection = text
        self._selection_ready.set()
        _log_edit(selection.last)
        if text:
            self.selectionFound.emit(text)

    def _open_edit_panel(self, text: str) -> None:
        if self.recorder.is_recording:
            self.recorder.cancel()
            self._notify_keys_stopped()
        self._drop_live()
        self._job = None                              # короткое удержание уже ушло в _process — он отступит
        self._busy = False
        self.tray.setIcon(make_icon(IDLE_COLOR))
        anchor = self.hud.capsule_anchor()
        width = self.hud.hand_over()
        self.edit_panel.open(text, anchor, width)

    def _run_edit(self, instruction: str, width: float) -> None:
        source = self._selection
        if not source:
            return
        self._busy = True
        self.tray.setIcon(make_icon(BUSY_COLOR))
        if self.cfg.get("hud"):
            self.hud.show_state("processing", t("Переписываю"), from_width=width)
        snapshot = _Snapshot(self.cfg.as_dict())
        # правка — такая же задача, как диктовка: Esc её бросает, дедлайн не даёт висеть минутами
        job = self._job = _Job(max(5.0, len(source) / 60))
        job.edit = True
        QTimer.singleShot(int(process_deadline(job.seconds) * 1000), lambda: self._job_timeout(job))

        def work() -> None:
            try:
                text = polish.edit(source, instruction, snapshot)
            except Exception as exc:                  # сеть, ключ, отказ модели
                if not job.abandoned:
                    self.jobFailed.emit(job, t("Не переписал: {error}", error=exc))
                return
            if not job.abandoned:
                self.editReady.emit(text)

        threading.Thread(target=work, daemon=True, name="shepot-edit").start()

    def _deliver_edit(self, text: str) -> None:
        job = self._job
        if job is None or not job.edit or job.abandoned:
            return                                    # Esc или дедлайн уже бросили эту правку
        self._job = None
        self._busy = False
        self.tray.setIcon(make_icon(IDLE_COLOR))
        self._job_is_edit = True
        self.history.add(text, "edit", 0.0)
        target = self._target_window
        method = self.cfg.get("insert_method")
        restore = bool(self.cfg.get("restore_clipboard"))
        delay = float(self.cfg.get("restore_delay"))

        def deliver() -> None:
            # панель забрала фокус — возвращаем его окну, где осталось выделение
            try:
                if not selection.focus_window(target):
                    inserter.set_clipboard_text(text)
                    self.inserted.emit(False)
                    return
            except Exception as exc:                  # буфер занят и т.п.
                self.insertFailed.emit(str(exc))
                return
            try:
                ok = inserter.insert(text, method=method,
                                     restore_clipboard=restore, restore_delay=delay)
            except Exception as exc:
                self.insertFailed.emit(str(exc))
                return
            if ok:
                self.stats.record(stats.count_words(text), app=self._target_app, edit=True)
            self.inserted.emit(ok)

        threading.Thread(target=deliver, daemon=True, name="shepot-insert").start()

    def _edit_cancelled(self) -> None:
        selection.focus_window(self._target_window)

    def finish_dictation(self) -> None:
        if not self.recorder.is_recording:
            return
        wav = self.recorder.stop()
        self._stopped_at = time.monotonic()
        self.recorder.on_block = None
        live_job, self._live = self._live, None
        self._job_reply, self._reply = self._reply, None
        self._notify_keys_stopped()
        self.tray.setIcon(make_icon(BUSY_COLOR))
        if self.cfg.get("play_sounds"):
            _beep(660, 55)

        error = self.recorder.error
        seconds = _wav_seconds(wav) if wav else 0.0
        if error and seconds < float(self.cfg.get("min_seconds")):
            if live_job is not None:
                live_job.cancel()
            self._show_error(t("Микрофон недоступен: {error}", error=error))
            return
        if error:
            # микрофон отключили посреди речи — распознаём то, что успели записать
            errlog.record("mic", f"input lost after {seconds:.1f} s: {error}")
            if live_job is not None:
                live_job.cancel()
                live_job = None
            self._polish_warning = t("микрофон отключился, распознано записанное до обрыва")

        if seconds < float(self.cfg.get("min_seconds")):
            if live_job is not None:
                live_job.cancel()
            self.tray.setIcon(make_icon(IDLE_COLOR))
            if self._selection_ready.is_set() and not self._selection:
                self.hud.hide_now()                   # иначе остров вот-вот уступит место панели
            return

        self._busy = True
        if self.cfg.get("hud"):
            self.hud.show_state("processing")
        job = self._job = _Job(seconds)
        job.wav = wav
        QTimer.singleShot(int(process_deadline(seconds) * 1000), lambda: self._job_timeout(job))
        threading.Thread(
            target=self._process, args=(wav, seconds, live_job, self._ctx, job), daemon=True,
            name="shepot-pipeline",
        ).start()

    def cancel_dictation(self) -> None:
        if not self.recorder.is_recording:
            return
        self.recorder.cancel()
        self._drop_live()
        self._reply = None
        self._notify_keys_stopped()
        self.tray.setIcon(make_icon(IDLE_COLOR))
        self.hud.hide_now()

    def _cancel_pressed(self) -> None:
        """Esc: во время записи — отмена записи; во время обработки — бросить ожидание сервера."""
        if self.recorder.is_recording:
            self.cancel_dictation()
            return
        job = self._job
        if job is None or not self._busy:
            return
        # Esc читается глобально: в другом окне он закрывает чужую подсказку, а не нашу обработку
        foreground = selection.foreground_window()
        if not job.edit and foreground and self._target_window and foreground != self._target_window:
            return
        self._abandon(job)
        errlog.record("cancel", f"processing cancelled by user after stage={'polish' if job.transcript else 'stt'}")
        if self.cfg.get("hud"):
            self.hud.show_state("done", t("Отменено"), hide_after=1.2)

    def _abandon(self, job: _Job) -> None:
        job.abandoned = True
        if self._job is job:
            self._job = None
            self._busy = False
            self._polish_warning = ""
            self._job_reply = None
            self.tray.setIcon(make_icon(IDLE_COLOR))

    def _job_timeout(self, job: _Job) -> None:
        """Сервер молчит дольше дедлайна: распознанное вставляем без чистки, иначе честно сдаёмся."""
        if job is not self._job or job.abandoned:
            return
        limit = round(process_deadline(job.seconds))
        if job.edit:
            errlog.record("timeout", f"rewrite gave no answer in {limit} s")
            self._abandon(job)
            self._show_error(t("Сервер не ответил за {seconds} с — попробуйте ещё раз", seconds=limit))
            return
        transcript = job.transcript
        if transcript is not None and transcript.strip():
            errlog.record("timeout", f"polish gave no answer in {limit} s; raw transcript inserted")
            job.abandoned = True
            job.raw_delivered = True
            self._job = None
            self._polish_warning = t("нет ответа за {seconds} с", seconds=limit)
            self._deliver(transcript, job.seconds)
            return
        errlog.record("timeout", f"speech recognition gave no answer in {limit} s")
        self._abandon(job)
        self._show_error(t("Сервер не ответил за {seconds} с — попробуйте ещё раз", seconds=limit))
        if job.wav:
            self._failed_audio = (job.wav, job.seconds)
            self.retry_action.setVisible(True)

    def _job_done(self, job: _Job, text: str) -> None:
        if job.abandoned or job is not self._job:
            # поздний ответ: не вставляем, но и не теряем (сырой по дедлайну уже в истории)
            if text.strip() and not job.raw_delivered:
                self.history.add(text, self.cfg.get("mode"), job.seconds)
            return
        self._job = None
        self._deliver(text, job.seconds)

    def _job_failed(self, job: _Job, message: str) -> None:
        if job.abandoned or job is not self._job:
            return
        self._job = None
        self._show_error(message)
        if self._failed_audio is not None and not job.edit:
            self.retry_action.setVisible(True)
            if self.cfg.get("hud"):
                self.hud.show_state("error", message, hide_after=5.0,
                                    hint=t("Запись сохранена: «Повторить распознавание» в меню значка"))

    def retry_failed(self) -> None:
        """Отправляет ещё раз запись, которая не распозналась (сеть, 429, дедлайн)."""
        failed = self._failed_audio
        if failed is None or self._busy or self.recorder.is_recording:
            return
        wav, seconds = failed
        self._failed_audio = None
        self.retry_action.setVisible(False)
        self._selection = None
        self._selection_ready.set()
        self._job_reply = None
        self._target_window = 0               # повтор запускают из меню трея: прежнее окно уже не активно
        self._deliver_to_clipboard = True     # поэтому текст — в буфер, а не Ctrl+V куда попало
        self._stopped_at = time.monotonic()
        self._busy = True
        self.tray.setIcon(make_icon(BUSY_COLOR))
        if self.cfg.get("hud"):
            self.hud.show_state("processing")
        ready = threading.Event()
        ready.set()
        ctx = ({"ctx": context.WindowContext()}, ready)
        job = self._job = _Job(seconds)
        job.wav = wav
        QTimer.singleShot(int(process_deadline(seconds) * 1000), lambda: self._job_timeout(job))
        threading.Thread(target=self._process, args=(wav, seconds, None, ctx, job), daemon=True,
                         name="shepot-pipeline").start()

    def _job_polish_failed(self, job: _Job, message: str) -> None:
        if job.abandoned or job is not self._job:
            return
        self._polish_failed(message)

    def _process(self, wav: bytes, seconds: float, live_job, ctx, job: _Job | None = None) -> None:
        if job is None:
            job = self._job = _Job(seconds)
        snapshot = _Snapshot(self.cfg.as_dict())
        self._selection_ready.wait(4.0)               # очень короткая запись: выделение ещё в пути
        if self._selection:
            if live_job is not None:
                live_job.cancel()
            return                                    # это была правка: ею занимается панель
        self._job_is_edit = False
        holder, ready = ctx
        try:
            # куски уже распознаны по ходу речи; не вышло или запись короткая — целиком
            transcript = live_job.finish() if live_job is not None else None
            ready.wait(1.0)
            window = holder["ctx"]
            if transcript is None:
                hint = context.stt_hint(stt.build_hint(snapshot), window)
                transcript = stt.transcribe(wav, snapshot, hint=hint)
            transcript = learn.apply(transcript, snapshot.get("replacements") or {})
        except stt.SttError as exc:
            self._failed_audio = (wav, seconds)       # запись не теряем: её можно отправить ещё раз
            self.jobFailed.emit(job, str(exc))
            return
        except Exception as exc:                      # не роняем трей из-за сети
            errlog.exception("pipeline", exc)
            self._failed_audio = (wav, seconds)
            self.jobFailed.emit(job, t("Непредвиденная ошибка: {error}", error=exc))
            return
        job.transcript = transcript                   # дедлайн во время чистки вставит хотя бы это
        try:
            text = polish.polish(transcript, snapshot, context.polish_note(window))
        except Exception as exc:                      # чистка не удалась — не теряем распознанное
            text = transcript
            self.jobPolishFailed.emit(job, str(exc))
        self.jobDone.emit(job, text)

    # ------------------------------------------------------------- результат
    def _deliver(self, text: str, seconds: float) -> None:
        self._busy = False
        self.tray.setIcon(make_icon(IDLE_COLOR))

        if not text.strip():
            self._polish_warning = ""
            if self.cfg.get("hud"):
                self.hud.show_state("done", t("Ничего не распознано"), hide_after=1.6)
            return

        reply = self._job_reply
        self.history.add(text, "claude" if reply else self.cfg.get("mode"), seconds)
        if reply is not None:
            self._polish_warning = ""                 # ответ Claude: предупреждение не копим до следующей диктовки
            self._send_reply(reply, text, seconds)
            return

        # вставка спит между нажатиями — уводим её с потока интерфейса,
        # иначе индикатор замирает на время доставки
        method = self.cfg.get("insert_method")
        if self._deliver_to_clipboard:
            method, self._deliver_to_clipboard = "clipboard", False
        restore = bool(self.cfg.get("restore_clipboard"))
        delay = float(self.cfg.get("restore_delay"))

        def deliver() -> None:
            try:
                ok = inserter.insert(text, method=method,
                                     restore_clipboard=restore, restore_delay=delay)
            except Exception as exc:
                errlog.exception("insert", exc)
                self.insertFailed.emit(str(exc))
                return
            if ok:
                # запомнить, что и куда вставили: позже сверим с текстом окна
                self._last_insert = (selection.foreground_window(), text, time.monotonic())
                self.stats.record(stats.count_words(text), seconds,
                                  wait=time.monotonic() - self._stopped_at, app=self._target_app)
            self.inserted.emit(ok)

        threading.Thread(target=deliver, daemon=True, name="shepot-insert").start()

    def _send_reply(self, session, text: str, seconds: float) -> None:
        def deliver() -> None:
            try:
                claude_reply.send(session.pid, text)
            except Exception as exc:
                errlog.exception("claude-reply", exc)
                try:
                    inserter.set_clipboard_text(text)    # не потерять продиктованное
                    where = t("Текст в буфере")
                except Exception:
                    where = t("Текст в истории")
                self.replyFailed.emit(t("Не отправил в {session}: {error}.", session=session.name, error=exc)
                                      + " " + where)
                return
            self.claude_bridge.replied(session)
            self.stats.record(stats.count_words(text), seconds,
                              wait=time.monotonic() - self._stopped_at, app="claude code")
            self.replySent.emit(session.name)

        threading.Thread(target=deliver, daemon=True, name="shepot-claude-reply").start()

    def _reply_sent(self, name: str) -> None:
        self._job_reply = None
        if self.cfg.get("hud"):
            self.hud.show_state("done", t("Ответ ушёл: {session}", session=name), hide_after=1.6)

    def _reply_failed(self, message: str) -> None:
        self._job_reply = None
        self._show_error(message)

    # ------------------------------------------------------- обучение словаря
    def _check_learning(self) -> None:
        """Человек поправил вставленный текст? Исправленные термины — в словарь."""
        record = self._last_insert
        if not record or not self.cfg.get("learn_corrections"):
            return
        hwnd, text, at = record
        if time.monotonic() - at > LEARN_WINDOW_S:
            self._last_insert = None
            return
        if selection.foreground_window() != hwnd:
            return                                    # человек в другом окне — читать нечего

        def work() -> None:
            try:
                document = selection.document_text()
            except Exception:
                document = None
            if document:
                pairs = learn.find_correction_pairs(text, document)
                if pairs:
                    self.termsLearned.emit(pairs)

        threading.Thread(target=work, daemon=True, name="shepot-learn").start()

    def _remember_terms(self, pairs: list) -> None:
        old_pairs = dict(self.cfg.get("replacements") or {})
        replacements = learn.remember_pairs(old_pairs, [tuple(p) for p in pairs])
        vocabulary, added = learn.merge(list(self.cfg.get("vocabulary") or []), [p[1] for p in pairs])
        if replacements == old_pairs and not added:
            return                                    # это уже знали
        self.cfg.set("replacements", replacements)
        self._set("vocabulary", vocabulary)
        added = added or [p[1] for p in pairs if old_pairs.get(p[0].lower()) != p[1]]
        quiet = not (self.recorder.is_recording or self._busy or self.edit_panel.isVisible())
        if self.cfg.get("hud") and quiet:
            self.hud.show_state("done", t("Запомнил: {terms}", terms=", ".join(added)), hide_after=2.2)

    def _report_insertion(self, delivered: bool) -> None:
        if delivered and not self._job_is_edit:
            for delay in LEARN_CHECKS_MS:
                QTimer.singleShot(delay, self._check_learning)
        if self.cfg.get("hud"):
            if self._job_is_edit and delivered and self._target_is_terminal:
                # в терминале выделен вывод, заменить его нельзя — текст встал в строку ввода
                self.hud.show_state("done", t("Вставлено в строку ввода"), hide_after=1.8)
            elif self._job_is_edit and delivered:
                self.hud.show_state("done", t("Заменено"), hide_after=1.8, hint=t("Ctrl+Z вернёт"))
            elif self._job_is_edit:
                self.hud.show_state("done", t("Готово, вставьте Ctrl+V"), hide_after=3.0)
            else:
                message = t("Вставлено") if delivered else t("Скопировано в буфер")
                warning, self._polish_warning = self._polish_warning, ""
                if warning:
                    self.hud.show_state("error", t("Чистка не удалась, вставлен сырой текст"),
                                        hide_after=4.0, hint=warning[:80])
                else:
                    self.hud.show_state("done", message, hide_after=1.2)
        self._polish_warning = ""

    def _polish_failed(self, message: str) -> None:
        errlog.record("polish-fallback", message)
        self._polish_warning = message or "?"
        if not self.cfg.get("hud"):
            self.tray.showMessage(t(APP_TITLE), t("Чистка не удалась, вставлен сырой текст"),
                                  QSystemTrayIcon.Warning, 4000)

    def _insert_failed(self, error: str) -> None:
        """Вставка упала с исключением: честно говорим, что текст не вставлен."""
        self._polish_warning = ""
        self._show_error(t("Не вставил: {error}. Текст сохранён в истории", error=error))

    def _chain_excepthooks(self) -> None:
        """Исключение в слоте или потоке не должно оставить остров в «обработке» навсегда."""
        previous, previous_thread = sys.excepthook, threading.excepthook

        def hook(kind, value, tb):
            previous(kind, value, tb)
            self.mainThreadError.emit()

        def thread_hook(args):
            previous_thread(args)
            # только потоки самой диктовки: падение фонового «обучения» не должно бросать
            # исправную текущую задачу
            if args.thread is not None and args.thread.name in JOB_THREADS:
                self.internalError.emit()

        sys.excepthook = hook
        threading.excepthook = thread_hook

    def _recover(self, only_without_job: bool = False) -> None:
        if not self._busy or self.recorder.is_recording:
            return
        if only_without_job and self._job is not None:
            return                    # задача жива и сама дойдёт до результата или дедлайна
        job, self._job = self._job, None
        if job is not None:
            job.abandoned = True
        self._job_reply = None
        self._show_error(t("Внутренняя ошибка — подробности в журнале ошибок"))

    def _show_error(self, message: str) -> None:
        errlog.record("shown", message)
        self._busy = False
        self.tray.setIcon(make_icon(IDLE_COLOR))
        if self.cfg.get("play_sounds"):
            _beep(320, 160)
        if self.cfg.get("hud"):
            self.hud.show_state("error", message, hide_after=4.0)
        else:
            self.tray.showMessage(t(APP_TITLE), message, QSystemTrayIcon.Warning, 4000)

    # ----------------------------------------------------------------- окна
    def open_settings(self, focus_keys: bool = False) -> None:
        if self._settings_dialog is not None and self._settings_dialog.isVisible():
            self._settings_dialog.raise_()
            self._settings_dialog.activateWindow()
            return
        self.cancel_dictation()
        self.hotkeys.stop()                    # чтобы поле записи клавиш не срабатывало
        self.jump_keys.stop()
        self.reply_keys.stop()
        dialog = SettingsDialog(self.cfg, focus_keys=focus_keys)
        self._settings_dialog = dialog
        accepted = dialog.exec()
        self._settings_dialog = None
        self._apply_hotkeys()
        if accepted:
            if set_language(self.cfg.get("ui_language")) != self._menu_language:
                self._build_menu()                     # язык сменился — меню значка заново
                self._apply_jump_key(False)
            self._sync_menu()
            self._warm_up()

    def _warm_up(self) -> None:
        """Заранее открывает соединения и грузит локальную модель."""

        def task() -> None:
            snapshot = _Snapshot(self.cfg.as_dict())
            providers.warm(snapshot)
            stt.preload(snapshot)

        threading.Thread(target=task, daemon=True, name="shepot-warmup").start()

    def _sync_menu(self) -> None:
        for action in self._mode_group.actions():
            action.setChecked(action.data() == self.cfg.get("mode"))
        for action in self._tone_group.actions():
            action.setChecked(action.data() == self.cfg.get("tone"))
        self.set_clipshot(bool(self.cfg.get("clipshot")))
        self.ghost.set_enabled(bool(self.cfg.get("ghost")))
        self.updates.set_enabled(bool(self.cfg.get("check_updates")))
        self._sync_claude_island()
        self.hud.keep_ear = bool(self.cfg.get("hud"))
        self.hud.rest()
        self._update_tooltip()

    def _sync_claude_island(self) -> None:
        self.claude_island.enabled = bool(self.cfg.get("claude_island"))

    def open_stats(self) -> None:
        if self._stats_dialog is not None and self._stats_dialog.isVisible():
            self._stats_dialog.raise_()
            self._stats_dialog.activateWindow()
            return
        ios.set_theme(self.cfg.get("ui_theme") or "dark")
        dialog = StatsDialog(self.stats)
        self._stats_dialog = dialog
        dialog.exec()
        self._stats_dialog = None

    def open_history(self) -> None:
        if self._history_dialog is not None and self._history_dialog.isVisible():
            self._history_dialog.raise_()
            self._history_dialog.activateWindow()
            return
        ios.set_theme(self.cfg.get("ui_theme") or "dark")
        dialog = HistoryDialog(self.history)
        self._history_dialog = dialog
        dialog.exec()
        self._history_dialog = None

    def open_error_log(self) -> None:
        try:
            os.startfile(str(errlog.ensure_file()))
        except OSError as exc:
            self._show_error(t("Не открылось: {error}", error=exc))

    def quit(self) -> None:
        self.clipshot.set_enabled(False)
        self.hotkeys.stop()
        self.jump_keys.stop()
        self.reply_keys.stop()
        self.ghost.stop()                      # помощник вернёт окна непрозрачными
        self.claude_bridge.stop()
        self.recorder.close()
        inserter.flush_pending_restore()       # вышли сразу после вставки — вернуть человеку его буфер
        self.hud.hide_now(completely=True)
        self.tray.hide()
        self.app.quit()


class _Snapshot:
    """Неизменяемый срез настроек на время одной диктовки."""

    def __init__(self, data: dict) -> None:
        self._data = data

    def get(self, key: str, default=None):
        return self._data.get(key, default)


def _wav_seconds(wav: bytes | None) -> float:
    if not wav or len(wav) <= 44:
        return 0.0
    return (len(wav) - 44) / (audio.SAMPLE_WIDTH * audio.RATE)
