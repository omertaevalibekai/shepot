"""Надёжность хранения и фоновых проверок: python -m pytest tests/test_prod_storage.py

Всё пишется во временную папку; настоящий %APPDATA% тест не трогает.
"""

import json
import threading
import time

import pytest
import shiboken6
from PySide6.QtWidgets import QApplication

from shepot import clipshot, config, errlog, history, i18n, settings_ui, stats


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(history, "HISTORY_PATH", tmp_path / "history.json")
    monkeypatch.setattr(errlog, "LOG_PATH", tmp_path / "errors.log")
    return tmp_path


def broken_copies(folder, name):
    return [p for p in folder.iterdir() if p.name.startswith(name + ".broken-")]


# ------------------------------------------------------------- 1. атомарная запись
def test_atomic_write_replaces_whole_file(tmp_path):
    path = tmp_path / "a.json"
    config.atomic_write_text(path, "old")
    config.atomic_write_text(path, "новое")
    assert path.read_text(encoding="utf-8") == "новое"
    assert not (tmp_path / "a.json.tmp").exists()


def test_broken_history_is_set_aside_not_overwritten(home):
    path = home / "history.json"
    path.write_text('[{"text": "обрезан', encoding="utf-8")
    h = history.History()
    assert h.items() == []
    h.add("новая запись", "clean", 1.0)
    [copy] = broken_copies(home, "history.json")
    assert copy.read_text(encoding="utf-8") == '[{"text": "обрезан'
    assert json.loads(path.read_text(encoding="utf-8"))[0]["text"] == "новая запись"
    assert "history.json" in (home / "errors.log").read_text(encoding="utf-8")


def test_broken_stats_is_set_aside(home):
    path = home / "stats.json"
    path.write_text('{"days": {', encoding="utf-8")
    s = stats.Stats(path)
    s.record(5)
    assert len(broken_copies(home, "stats.json")) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["days"]


def test_broken_config_is_set_aside(home):
    (home / "config.json").write_text("{oops", encoding="utf-8")
    cfg = config.Config()
    assert cfg.get("hotkey") == config.DEFAULTS["hotkey"]
    assert len(broken_copies(home, "config.json")) == 1


def test_bom_is_read(home):
    (home / "history.json").write_text('[{"text": "с BOM"}]', encoding="utf-8-sig")
    (home / "config.json").write_text('{"hotkey": "f9"}', encoding="utf-8-sig")
    assert history.History().items()[0]["text"] == "с BOM"
    assert config.Config().get("hotkey") == "f9"
    assert not broken_copies(home, "history.json")


# --------------------------------------------------- 2. Config.save и PermissionError
def test_config_save_retries_permission_error(home, monkeypatch):
    real = config.os.replace
    calls = []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("занято антивирусом")
        real(src, dst)

    monkeypatch.setattr(config.os, "replace", flaky)
    monkeypatch.setattr(config.time, "sleep", lambda s: None)
    cfg = config.Config()
    cfg.set("hotkey", "f8")
    assert cfg.save() is True
    assert len(calls) == 3
    assert json.loads((home / "config.json").read_text(encoding="utf-8"))["hotkey"] == "f8"


def test_config_save_gives_up_with_false(home, monkeypatch):
    def locked(src, dst):
        raise PermissionError("занято")

    monkeypatch.setattr(config.os, "replace", locked)
    monkeypatch.setattr(config.time, "sleep", lambda s: None)
    assert config.Config().save() is False
    assert not (home / "config.json.tmp").exists()
    assert "config.save" in (home / "errors.log").read_text(encoding="utf-8")


# ------------------------------------------- 3. поток проверки переживает виджет
def _wait(predicate, seconds=5.0):
    app = QApplication.instance()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_check_thread_survives_widget_deletion(monkeypatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings_ui.secrets, "stored", lambda name: "")
    monkeypatch.setattr(settings_ui.secrets, "is_from_environment", lambda name: False)
    release = threading.Event()
    finished = threading.Event()

    def slow_checker(key):
        release.wait(5)
        finished.set()
        return True, "ок"

    field = settings_ui.KeyField("openai", slow_checker, "sk-...")
    field.edit.setText("sk-test")
    field._check()
    thread = field._thread
    assert thread.parent() is None
    assert thread in settings_ui._CHECK_THREADS
    shiboken6.delete(field)                       # окно закрыли посреди проверки
    release.set()
    assert finished.wait(5)
    assert _wait(lambda: not settings_ui._CHECK_THREADS)


def test_check_result_reaches_live_widget(monkeypatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings_ui.secrets, "stored", lambda name: "")
    monkeypatch.setattr(settings_ui.secrets, "is_from_environment", lambda name: False)
    field = settings_ui.KeyField("openai", lambda key: (True, "ок"), "sk-...")
    field.edit.setText("sk-test")
    field._check()
    assert _wait(lambda: field.check_button.isEnabled())
    assert _wait(lambda: not settings_ui._CHECK_THREADS)


# --------------------------------------------------------- 5. чистка скриншотов
class _Cfg:
    def __init__(self, folder):
        self.values = {"clipshot_dir": str(folder), "clipshot_keep_days": 7}

    def get(self, key, default=None):
        return self.values.get(key, default)


def test_prune_runs_at_most_hourly(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    calls = []
    monkeypatch.setattr(clipshot, "prune", lambda folder, days: calls.append((folder, days)))
    now = [1000.0]
    monkeypatch.setattr(clipshot.time, "monotonic", lambda: now[0])
    watcher = clipshot.Watcher(_Cfg(tmp_path))
    watcher._maybe_prune()
    watcher._maybe_prune()
    assert len(calls) == 1
    now[0] += clipshot.PRUNE_EVERY_S - 1
    watcher._maybe_prune()
    assert len(calls) == 1
    now[0] += 2
    watcher._maybe_prune()
    assert calls == [(tmp_path, 7), (tmp_path, 7)]


def test_prune_removes_old_shots(tmp_path):
    import os

    old, new = tmp_path / "shot-old.png", tmp_path / "shot-new.png"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    past = time.time() - 10 * 86400
    os.utime(old, (past, past))
    clipshot.prune(tmp_path, 7)
    assert not old.exists() and new.exists()


# ------------------------------------- 4. занятая клавиша прыжка не держит окно
@pytest.fixture
def dialog(home, monkeypatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings_ui.startup, "set_enabled", lambda on: None)
    monkeypatch.setattr(settings_ui.startup, "is_enabled", lambda: False)
    monkeypatch.setattr(settings_ui.secrets, "set_key", lambda name, value: None)
    monkeypatch.setattr(settings_ui.secrets, "stored", lambda name: "")
    monkeypatch.setattr(settings_ui.hotkeys, "try_register", lambda text: None)
    monkeypatch.setattr(settings_ui.claude_hooks, "is_installed", lambda: False)
    monkeypatch.setattr(settings_ui.audio, "list_input_devices", lambda: [(3, "USB mic")])
    i18n.set_language("ru")
    dlg = settings_ui.SettingsDialog(config.Config())
    monkeypatch.setattr(dlg, "_reply_problem", lambda: "занята другой программой")
    monkeypatch.setattr(settings_ui.QMessageBox, "exec", lambda self: 0)
    return dlg, home / "config.json"


def _choose(monkeypatch, label):
    monkeypatch.setattr(settings_ui.QMessageBox, "clickedButton",
                        lambda self: next(b for b in self.buttons() if b.text() == label))


def test_taken_reply_key_can_be_dropped_on_close(dialog, monkeypatch):
    dlg, path = dialog
    _choose(monkeypatch, "Сохранить без этой клавиши")
    dlg._accept()
    assert json.loads(path.read_text(encoding="utf-8"))["claude_reply"] is False


def test_taken_reply_key_back_keeps_window(dialog, monkeypatch):
    dlg, path = dialog
    _choose(monkeypatch, "Вернуться к настройкам")
    dlg._accept()
    assert not path.exists()
    assert dlg._section == "claude"
