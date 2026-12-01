"""Контроллер: повтор неудавшейся записи, обрыв микрофона, Esc только в своём окне, отмена правки.

Фикстура controller — из test_fix_network_stalls: настоящий Controller, подменённые
микрофон, вставка, клавиши и сеть.
"""

import threading

from test_fix_network_stalls import _dictate, _run_until, controller  # noqa: F401  (фикстура)


def test_failed_recording_can_be_retried(controller, monkeypatch):
    c, A = controller, controller._test.A
    calls = []

    def flaky(*_a, **_k):
        calls.append(1)
        if len(calls) == 1:
            raise A.stt.SttError("Слишком много запросов")
        return "второй раз получилось"

    monkeypatch.setattr(A.stt, "transcribe", flaky)
    _dictate(c)
    _run_until(c, lambda: not c._busy)
    assert c._failed_audio is not None and c.retry_action.isVisible()
    assert c._test.inserted == []
    c.retry_failed()
    _run_until(c, lambda: c._test.inserted)
    assert c._test.inserted == ["второй раз получилось"]
    assert c._failed_audio is None and not c.retry_action.isVisible()


def test_mic_lost_mid_dictation_still_transcribes(controller, monkeypatch):
    c, A = controller, controller._test.A
    monkeypatch.setattr(A.stt, "transcribe", lambda *a, **k: "сказанное до обрыва")
    c.requestStart.emit()
    c._test.qapp.processEvents()
    c.recorder.error = "Unanticipated host error"          # гарнитуру выдернули
    c.requestFinish.emit()
    _run_until(c, lambda: c._test.inserted)
    assert c._test.inserted == ["сказанное до обрыва"]


def test_esc_in_another_window_does_not_drop_processing(controller, monkeypatch):
    c, A = controller, controller._test.A
    release = threading.Event()
    monkeypatch.setattr(A.stt, "transcribe", lambda *a, **k: release.wait(5) and "текст")
    _dictate(c)
    c._target_window = 111                                   # диктовали в окно 111
    monkeypatch.setattr(A.selection, "foreground_window", lambda: 222)
    c._cancel_pressed()                                      # Esc в чужом окне
    assert c._busy and c._job is not None
    monkeypatch.setattr(A.selection, "foreground_window", lambda: 111)
    c._cancel_pressed()                                      # Esc там, куда диктовали
    assert not c._busy and c._job is None
    release.set()
    _run_until(c, lambda: c.history.items(), 3)
    assert c._test.inserted == []


def test_rewrite_can_be_cancelled_and_late_answer_is_ignored(controller, monkeypatch):
    c, A = controller, controller._test.A
    release = threading.Event()
    monkeypatch.setattr(A.polish, "edit", lambda *a, **k: release.wait(5) and "переписано")
    monkeypatch.setattr(A.selection, "focus_window", lambda hwnd: True)
    c._selection = "исходный текст"
    c._run_edit("Короче", 200.0)
    assert c._busy and c._job is not None and c._job.edit
    c._cancel_pressed()
    assert not c._busy and c._job is None
    release.set()
    _run_until(c, lambda: False, 0.5)
    assert c._test.inserted == []
