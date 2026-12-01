"""Доработки к выпуску: Raw Input на процесс, буфер обмена, прыжок, фокус панелей.

python -m pytest tests/test_prod_input_clipboard.py — ничего не регистрирует в Windows,
буфер обмена, SendInput и запуск программ подменены.
"""

import threading
import time
from types import SimpleNamespace

import pytest

from shepot import hotkeys, inserter, jump, selection
from shepot.hotkeys import RawInputHub, parse_binding
from shepot.i18n import t


# ----------------------------------------------------- общий приёмник Raw Input

def _hub():
    calls = []

    def register(keyboard, mouse, was_keyboard, was_mouse):
        calls.append((keyboard, mouse))
        return True

    return RawInputHub(register=register), calls


def test_hub_registers_on_first_and_removes_on_last():
    hub, calls = _hub()
    assert hub.subscribe(1, True, True, lambda *_: None)
    assert hub.subscribe(2, True, False, lambda *_: None)
    assert calls == [(True, True)]               # второй ничего не меняет
    hub.unsubscribe(1)
    assert calls[-1] == (True, False)            # мышь больше никому не нужна, клавиатура — да
    hub.unsubscribe(2)
    assert calls[-1] == (False, False) and hub.active == (False, False)


def test_hub_dispatches_to_every_interested_subscriber():
    hub, _ = _hub()
    got = {1: [], 2: [], 3: []}
    hub.subscribe(1, True, True, lambda *e: got[1].append(e))
    hub.subscribe(2, True, False, lambda *e: got[2].append(e))
    hub.subscribe(3, False, True, lambda *e: got[3].append(e))
    hub.dispatch("key", 0xA3, True)
    hub.dispatch("mouse", 0x0100)
    assert got[1] == [("key", 0xA3, True), ("mouse", 0x0100)]
    assert got[2] == [("key", 0xA3, True)]
    assert got[3] == [("mouse", 0x0100)]


def test_hub_failed_registration_does_not_count_subscriber():
    hub = RawInputHub(register=lambda *_a: False)
    assert hub.subscribe(1, True, True, lambda *_: None) is False
    assert hub.active == (False, False)
    hub.dispatch("key", 1, True)                 # подписчика нет — и не падает


def test_dispatch_not_blocked_while_subscribe_registers():
    # register ждёт поток приёмника; тот в это время раздаёт события
    got, finished = [], []
    hub = None

    def register(*_a):
        worker = threading.Thread(target=lambda: (hub.dispatch("key", 1, True), finished.append(1)))
        worker.start()
        worker.join(2)
        return True

    hub = RawInputHub(register=register)
    hub.subscribe(1, False, True, lambda *e: got.append(e))      # только мышь
    finished.clear()
    began = time.monotonic()
    assert hub.subscribe(2, True, False, lambda *e: got.append(e)) is True
    assert finished == [1] and time.monotonic() - began < 1
    assert hub.active == (True, True)
    hub.dispatch("key", 2, True)
    assert got == [("key", 2, True)]             # новый подписчик получает события после регистрации


def test_failed_subscribe_keeps_view_and_active_consistent():
    results = iter([True, False])
    hub = RawInputHub(register=lambda *_a: next(results))
    got = []
    assert hub.subscribe(1, False, True, lambda *e: got.append(1))
    assert hub.subscribe(2, True, False, lambda *e: got.append(2)) is False
    assert hub.active == (False, True)
    hub.dispatch("key", 1, True)
    hub.dispatch("mouse", 0x0001)
    assert got == [1]


def test_register_timeout_cancels_command(monkeypatch):
    rt = hotkeys._RawThread.__new__(hotkeys._RawThread)
    rt._commands = hotkeys.queue.Queue()
    rt._thread_id = 0
    rt.REGISTER_TIMEOUT = 0.01
    applied = []
    rt._apply = lambda *a: applied.append(a) or True
    monkeypatch.setattr(hotkeys, "user32", SimpleNamespace(PostThreadMessageW=lambda *_a: 1))
    assert rt.register(True, False, False, False) is False   # поток занят — не дождались
    rt._run_commands()                                        # освободился позже
    assert applied == []                                      # отменённая команда не выполнилась


def test_raw_devices_need_mouse_only_when_useful():
    reg = parse_binding("ctrl+space")
    key = parse_binding("right ctrl")
    mouse = parse_binding("mouse forward")
    assert hotkeys.raw_devices([reg]) == (False, False)
    assert hotkeys.raw_devices([key]) == (True, True)       # мышь — для Ctrl+щелчок
    assert hotkeys.raw_devices([mouse]) == (False, True)
    assert hotkeys.raw_devices([reg, mouse]) == (False, True)


def _raw_thread(hdevice, monkeypatch):
    hub, _ = _hub()
    got = []
    hub.subscribe(1, True, True, lambda *e: got.append(e))
    rt = hotkeys._RawThread.__new__(hotkeys._RawThread)
    rt._hub = hub
    rt._raw = hotkeys.RAWINPUT()
    rt._raw.header.dwType = hotkeys.RIM_TYPEKEYBOARD
    rt._raw.header.hDevice = hdevice
    rt._raw.data.keyboard.VKey = 0x11
    rt._raw.data.keyboard.Flags = 0                       # левый Ctrl, нажат
    monkeypatch.setattr(hotkeys, "user32", SimpleNamespace(
        GetRawInputData=lambda *_a: hotkeys.ctypes.sizeof(hotkeys.RAWINPUT)))
    return rt, hub, got


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=1_000_000)
    monkeypatch.setattr(hotkeys, "_tick_ms", lambda: state.now)
    monkeypatch.setattr(hotkeys, "_own_spans", [])
    return state


def test_foreign_synthetic_input_passes(monkeypatch, clock):
    # PowerToys/AutoHotkey/экранная клавиатура: hDevice == 0, но Шёпот ничего не слал
    rt, _hub_, got = _raw_thread(None, monkeypatch)
    rt._on_input(1)
    assert got == [("key", 0xA2, True)]


def test_own_synthetic_input_is_ignored(monkeypatch, clock):
    rt, _hub_, got = _raw_thread(None, monkeypatch)
    with hotkeys.own_input():
        rt._on_input(1)                                     # пришло, пока шлём
    clock.now += 10
    rt._on_input(1, clock.now - 5)                          # метка внутри окна + запас
    clock.now += 5_000
    rt._on_input(1, clock.now - 5_000)                      # разобрано поздно, но метка — наша
    assert got == []
    rt._on_input(1, clock.now)                              # после окна — снова человек
    assert got == [("key", 0xA2, True)]


def test_own_input_window_ends_after_slack(clock):
    start = clock.now
    with hotkeys.own_input():
        clock.now += 30
    clock.now += hotkeys.OWN_INPUT_SLACK_MS
    assert hotkeys.is_own_input()
    clock.now += 1
    assert not hotkeys.is_own_input()
    assert not hotkeys.is_own_input(start - 1)             # и до начала — не наше
    hotkeys.mark_own_input(0.2)
    clock.now += 150
    assert hotkeys.is_own_input()


def test_own_input_survives_tick_wraparound(monkeypatch):
    monkeypatch.setattr(hotkeys, "_own_spans", [])
    base = 0x1_0000_0000 + 20                               # 64-битный счётчик только что перешёл 2^32
    monkeypatch.setattr(hotkeys, "_tick_ms", lambda: base)
    hotkeys.mark_own_input(0.1)
    assert hotkeys.is_own_input(base & 0xFFFFFFFF)
    assert not hotkeys.is_own_input(0xFFFFFFF0)             # 36 мс до начала окна


def test_ghost_alt_mask_is_ignored(monkeypatch, clock):
    rt, _hub_, got = _raw_thread(None, monkeypatch)
    rt._raw.data.keyboard.VKey = hotkeys.VK_GHOST_MASK
    rt._on_input(1)
    assert got == []


def test_inserter_send_marks_own_input(monkeypatch, clock):
    seen = []

    def send_input(count, *_a):
        seen.append(hotkeys.is_own_input())
        return count

    monkeypatch.setattr(inserter, "_u32", SimpleNamespace(SendInput=send_input))
    inserter._send([inserter._unicode_event(0x41, False)])
    assert seen == [True]
    clock.now += hotkeys.OWN_INPUT_SLACK_MS + 1
    assert not hotkeys.is_own_input()


def test_synthetic_input_allowed_for_live_rigs(monkeypatch, clock):
    rt, hub, got = _raw_thread(None, monkeypatch)
    hub.allow_synthetic = True
    with hotkeys.own_input():
        rt._on_input(1)
    assert got == [("key", 0xA2, True)]


def test_real_device_input_passes(monkeypatch):
    rt, _hub_, got = _raw_thread(0x1234, monkeypatch)
    rt._on_input(1)
    assert got == [("key", 0xA2, True)]


# -------------------------------------------------------- «грязный» модификатор

@pytest.fixture
def manager():
    events = []
    mgr = hotkeys.HotkeyManager(lambda: events.append("press"), lambda: events.append("release"),
                                lambda: events.append("cancel"))
    mgr._bindings = {"main": parse_binding("left ctrl")}
    mgr._mode = "toggle"
    mgr.events = events
    return mgr


def test_lone_modifier_fires(manager):
    manager._raw_key(0xA2, True)
    manager._raw_mouse(0x0000)                   # движение мыши ничего не портит
    manager._raw_key(0xA2, False)
    assert manager.events == ["press"]


@pytest.mark.parametrize("flags", [0x0001, 0x0004, 0x0010, 0x0040, 0x0100, 0x0400, 0x0800])
def test_click_or_wheel_makes_modifier_dirty(manager, flags):
    manager._raw_key(0xA2, True)
    manager._raw_mouse(flags)                    # Ctrl+щелчок / Ctrl+колесо
    manager._raw_key(0xA2, False)
    assert manager.events == []


def test_button_release_alone_keeps_modifier_clean(manager):
    manager._raw_key(0xA2, True)
    manager._raw_mouse(0x0002)                   # отпускание левой: нажата была до Ctrl
    manager._raw_key(0xA2, False)
    assert manager.events == ["press"]


def test_click_cancels_push_to_talk(manager):
    manager._mode = "ptt"
    manager._raw_key(0xA2, True)
    assert manager.events == ["press"]
    manager._raw_mouse(0x0001)
    manager._raw_key(0xA2, False)
    assert manager.events == ["press", "cancel"]


# ----------------------------------------------------------------- буфер обмена

@pytest.fixture
def board(monkeypatch):
    state = SimpleNamespace(data="исходный", seq=10, sent=0, logs=[])

    def write(text):
        state.data, state.seq = text, state.seq + 1

    monkeypatch.setattr(inserter, "clipboard_seq", lambda: state.seq)
    monkeypatch.setattr(inserter, "get_clipboard_snapshot", lambda: state.data)
    monkeypatch.setattr(inserter, "set_clipboard_text", write)
    monkeypatch.setattr(inserter, "restore_clipboard_snapshot", write)
    monkeypatch.setattr(inserter, "_blocked_by_uipi", lambda: False)
    monkeypatch.setattr(inserter, "_release_modifiers", lambda: None)
    monkeypatch.setattr(inserter, "send_paste", lambda: setattr(state, "sent", state.sent + 1))
    monkeypatch.setattr(inserter, "_log", lambda m: state.logs.append(m))
    monkeypatch.setattr(inserter.time, "sleep", lambda _s: None)
    yield state
    with inserter.clipboard_lock:
        inserter.cancel_pending_restore()


def test_restore_only_if_sequence_unchanged(board):
    assert inserter.restore_if_unchanged("старое", board.seq) is True
    assert board.data == "старое"
    seq = board.seq
    board.data, board.seq = "человек скопировал", seq + 1
    assert inserter.restore_if_unchanged("старое", seq) is False
    assert board.data == "человек скопировал"


def test_delayed_restore_returns_original(board):
    assert inserter.insert("текст", restore_delay=0.01)
    assert board.data == "текст"
    for _ in range(200):
        if board.data == "исходный":
            break
        threading.Event().wait(0.005)
    assert board.data == "исходный"


def test_user_copy_before_restore_is_kept(board):
    assert inserter.insert("текст", restore_delay=60)
    board.data, board.seq = "своё", board.seq + 1          # человек скопировал своё
    inserter.flush_pending_restore()
    assert board.data == "своё"


def test_second_insert_carries_original_snapshot(board):
    assert inserter.insert("первый", restore_delay=60)
    assert inserter.insert("второй", restore_delay=60)
    pending = inserter._pending
    assert pending is not None and pending.snapshot == "исходный"
    inserter.flush_pending_restore()
    assert board.data == "исходный"


def test_cancelled_restore_does_nothing(board):
    assert inserter.insert("первый", restore_delay=60)
    pending = inserter._pending
    with inserter.clipboard_lock:
        inserter.cancel_pending_restore()
    inserter._finish_restore(pending)
    assert board.data == "первый"


def test_memory_formats_exclude_handles():
    for fmt in (2, 3, 9, 14, 0x80, 0x82, 0x83, 0x8E, 0x200, 0x2FF, 0x300, 0x3FF):
        assert not inserter._is_memory_format(fmt)
    for fmt in (1, 7, 8, 13, 15, 16, 0xC123):
        assert inserter._is_memory_format(fmt)


# ------------------------------------------------------------ выделение (grab)

@pytest.fixture
def desk(monkeypatch):
    state = SimpleNamespace(app="notepad.exe", board="старый", seq=1, copies="", sent=[],
                            bump_on_read=False)

    def fake_send(events):
        state.sent.append([e.ki.wVk for e in events])
        if state.copies:
            state.board, state.seq = state.copies, state.seq + 1

    def read_text():
        if state.bump_on_read:                   # человек скопировал, пока мы читали
            state.board, state.seq = "чужое", state.seq + 1
        return state.board

    monkeypatch.setattr(selection, "foreground_app", lambda: state.app)
    monkeypatch.setattr(selection, "_is_elevated_foreground", lambda: False)
    monkeypatch.setattr(selection, "focused_selection", lambda trim_padding=False: None)
    monkeypatch.setattr(selection, "_u32", SimpleNamespace(
        GetClipboardSequenceNumber=lambda: state.seq, GetAsyncKeyState=lambda vk: 0))
    monkeypatch.setattr(selection.inserter, "_send", fake_send)
    monkeypatch.setattr(selection.inserter, "get_clipboard_text", read_text)
    monkeypatch.setattr(selection.inserter, "take_snapshot_carrying", lambda: (state.board, None))
    monkeypatch.setattr(selection.inserter, "restore_clipboard_snapshot",
                        lambda snap: setattr(state, "board", snap))
    return state


@pytest.mark.parametrize("app", ["excel.exe", "sublime_text.exe", "notepad++.exe"])
def test_no_probe_ctrl_c_in_line_copying_apps(desk, app):
    desk.app = app
    desk.copies = "ячейка"
    assert selection.grab(wait_copy=0.05) is None
    assert desk.sent == [] and selection.last["way"] == "uia-only"


def test_ctrl_c_allowed_list():
    assert selection.ctrl_c_allowed("notepad.exe")
    for app in ("excel.exe", "sublime_text.exe", "notepad++.exe", "windowsterminal.exe", "code.exe", ""):
        assert not selection.ctrl_c_allowed(app)


def test_grab_does_not_overwrite_users_new_copy(desk):
    desk.copies = "выделено"
    desk.bump_on_read = True
    assert selection.grab(wait_copy=0.2) == "чужое"
    assert desk.board == "чужое"                 # снимок не вернули поверх


@pytest.mark.parametrize("exit_way", ["no_selection", "send_failed", "ctrl_released"])
def test_grab_without_selection_keeps_pending_restore(board, monkeypatch, exit_way):
    # диктовку начали сразу после вставки: в буфере ещё наш текст, возврат ждёт
    assert inserter.insert("вставлено", restore_delay=60)
    due = inserter._pending.due
    held = set()
    keys = {}
    if exit_way == "send_failed":
        monkeypatch.setattr(inserter, "_send", lambda _e: (_ for _ in ()).throw(OSError("UIPI")))
    else:
        monkeypatch.setattr(inserter, "_send", lambda _e: None)          # окно ничего не копирует
    if exit_way == "ctrl_released":
        held = {selection.VK_CONTROL}
    monkeypatch.setattr(selection, "_u32", SimpleNamespace(
        GetClipboardSequenceNumber=lambda: board.seq, GetAsyncKeyState=lambda vk: keys.get(vk, 0)))
    with inserter.clipboard_lock:
        assert selection._copy_selection(held, 0.01, None) is None
    pending = inserter._pending
    assert pending is not None and pending.snapshot == "исходный"
    assert abs(pending.due - due) < 0.5                     # прежний срок, не новый
    inserter.flush_pending_restore()
    assert board.data == "исходный"


def test_grab_with_selection_returns_original(board, monkeypatch):
    assert inserter.insert("вставлено", restore_delay=60)

    def copy(_events):
        board.data, board.seq = "выделено", board.seq + 1

    monkeypatch.setattr(inserter, "_send", copy)
    monkeypatch.setattr(inserter, "get_clipboard_text", lambda: board.data)
    monkeypatch.setattr(selection, "_u32", SimpleNamespace(
        GetClipboardSequenceNumber=lambda: board.seq, GetAsyncKeyState=lambda vk: 0))
    with inserter.clipboard_lock:
        assert selection._copy_selection(set(), 0.2, None) == "выделено"
    assert inserter._pending is None and board.data == "исходный"


# ---------------------------------------------------------------------- прыжок

def test_safe_url_only_http():
    assert jump.safe_url("http://localhost:5173") == "http://localhost:5173"
    assert jump.safe_url("https://example.com/x") == "https://example.com/x"
    for bad in ("file:///C:/Windows/System32/calc.exe", "C:\\evil.exe", "ms-settings:", "javascript:alert(1)",
                "http://", ""):
        assert jump.safe_url(bad) == ""


def test_jump_toml_url_filtered(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    (folder / ".jump.toml").write_text('url = "file:///C:/Windows/notepad.exe"\napp = "run.bat"\n',
                                       encoding="utf-8")
    project = jump.load_project(folder, {})
    assert project.url == "" and "web" not in project.available


def test_safe_app_needs_consent_and_stays_inside(tmp_path):
    folder = tmp_path / "repo"
    (folder / "dist").mkdir(parents=True)
    (folder / "dist" / "app.exe").write_bytes(b"")
    (folder / "run.bat").write_text("echo", encoding="utf-8")
    (tmp_path / "outside.exe").write_bytes(b"")
    assert jump.safe_app(folder, "dist/app.exe") is None                  # по умолчанию выключено
    assert jump.safe_app(folder, "dist/app.exe", allow=True) == (folder / "dist" / "app.exe").resolve()
    assert jump.safe_app(folder, "../outside.exe", allow=True) is None
    assert jump.safe_app(folder, str(tmp_path / "outside.exe"), allow=True) is None
    assert jump.safe_app(folder, "run.bat", allow=True) is None


def test_launch_does_not_start_app_by_default(tmp_path, monkeypatch):
    folder = tmp_path / "repo"
    folder.mkdir()
    (folder / "app.exe").write_bytes(b"")
    started = []
    monkeypatch.setattr(jump, "tools", lambda: {})
    monkeypatch.setattr(jump, "find_open", lambda _p: (0, 0))
    monkeypatch.setattr(jump.os, "startfile", lambda p: started.append(p), raising=False)
    project = jump.Project(path=folder, name="repo", app="app.exe", url="file:///x")
    plan = jump.launch(project, {"web": True})
    assert started == [] and not plan.app and not plan.web


def test_tools_searched_once_without_freezing(monkeypatch):
    calls = []
    release = threading.Event()

    def slow_codex():
        calls.append(1)
        release.wait(5)
        return "codex.exe"

    monkeypatch.setattr(jump, "_tools", {})
    monkeypatch.setattr(jump, "_tools_lock", threading.Lock())
    monkeypatch.setattr(jump, "_tools_fast", threading.Event())
    monkeypatch.setattr(jump, "_tools_done", threading.Event())
    monkeypatch.setattr(jump, "_codex_path", slow_codex)
    monkeypatch.setattr(jump.shutil, "which", lambda name: name + ".exe")
    worker = threading.Thread(target=jump.tools)
    worker.start()
    while not calls:
        time.sleep(0.005)
    began = time.monotonic()
    second = jump.tools()                        # поиск уже идёт: не ждём codex
    assert time.monotonic() - began < 1
    assert second["git"] == "git.exe" and second["codex"] is None
    release.set()
    worker.join(5)
    assert jump.tools()["codex"] == "codex.exe"
    assert len(calls) == 1


# -------------------------------------------------------------- фокус панелей

@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_edit_panel_retries_then_asks_for_click(qapp, monkeypatch):
    from shepot import edit_panel
    panel = edit_panel.EditPanel()
    forced = []
    monkeypatch.setattr(selection, "foreground_window", lambda: 0)
    monkeypatch.setattr(selection, "force_foreground", lambda hwnd: forced.append(hwnd))
    monkeypatch.setattr(edit_panel.QTimer, "singleShot", lambda _ms, fn: fn())
    panel.isVisible = lambda: True
    panel._check_focus(retry=True)
    assert forced == [int(panel.winId())]        # одна повторная попытка
    assert panel._focus_lost
    assert panel.hint.text() == t("Щёлкните по панели")
    chosen = []
    panel.chosen.connect(lambda *a: chosen.append(a))
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    panel.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_1, Qt.NoModifier, "1"))
    assert panel._closing is None                # цифра не выбрала стиль


def test_edit_panel_focus_ok_without_retry(qapp, monkeypatch):
    from shepot import edit_panel
    panel = edit_panel.EditPanel()
    forced = []
    monkeypatch.setattr(selection, "foreground_window", lambda: int(panel.winId()))
    monkeypatch.setattr(selection, "force_foreground", lambda hwnd: forced.append(hwnd))
    panel.isVisible = lambda: True
    panel._check_focus(retry=True)
    assert forced == [] and not panel._focus_lost


def test_jump_panel_ignores_digits_until_click(qapp, monkeypatch):
    from shepot import jump_panel
    panel = jump_panel.JumpPanel()
    monkeypatch.setattr(selection, "foreground_window", lambda: 0)
    monkeypatch.setattr(selection, "force_foreground", lambda hwnd: None)
    monkeypatch.setattr(jump_panel.QTimer, "singleShot", lambda _ms, fn: fn())
    panel.isVisible = lambda: True
    panel._check_focus(retry=True)
    assert panel._focus_lost
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    event = QKeyEvent(QEvent.KeyPress, Qt.Key_1, Qt.AltModifier, "1")
    assert panel.eventFilter(panel.field, event) is True
