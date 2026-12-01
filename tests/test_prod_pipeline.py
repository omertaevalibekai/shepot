"""Конвейер диктовки: подменённый ответ сети, обрыв микрофона, тихая речь, новые модели.

Без сети и без микрофона: клиенты API и поток PyAudio подменены.
"""

import threading
from types import SimpleNamespace

import pytest

from shepot import audio, live, polish, stt


class Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


PORTAL = "\n  <!DOCTYPE html><html><head><title>Wi-Fi login</title></head><body>…</body></html>"


def test_html_is_recognised_as_a_portal_page():
    assert stt.looks_like_html(PORTAL)
    assert stt.looks_like_html("<html lang=ru>")
    assert not stt.looks_like_html("Привет, <b> это не страница")
    assert not stt.looks_like_html("5 < 7 и всё")
    assert not stt.looks_like_html("")


def _openai_returning(value, seen=None):
    def create(**kwargs):
        if seen is not None:
            seen.update(kwargs)
        return value

    return SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)),
                           chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_stt_rejects_a_portal_page_instead_of_inserting_it(monkeypatch):
    monkeypatch.setattr(stt, "openai_client", lambda: _openai_returning(PORTAL))
    with pytest.raises(stt.SttError, match="Wi-Fi|прокси"):
        stt._transcribe_openai(b"wav", "gpt-4o-transcribe", None, "")


def test_polish_rejects_a_non_json_answer(monkeypatch):
    monkeypatch.setattr(polish, "openai_client", lambda: _openai_returning(PORTAL))
    with pytest.raises(polish.PolishError):
        polish._openai(Cfg(llm_model="gpt-4o-mini"), "system", "текст")


def _completion(text, finish="stop"):
    message = SimpleNamespace(content=text)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)])


def test_truncated_polish_falls_back_to_the_full_transcript(monkeypatch):
    monkeypatch.setattr(polish, "openai_client", lambda: _openai_returning(_completion("обрез", "length")))
    with pytest.raises(polish.PolishError):
        polish._openai(Cfg(llm_model="gpt-4o-mini"), "system", "длинный текст")


@pytest.mark.parametrize("model, has_temperature", [
    ("gpt-4o-mini", True), ("gpt-4.1", True), ("gpt-5-mini", False), ("o4-mini", False),
])
def test_new_models_get_supported_parameters(monkeypatch, model, has_temperature):
    seen = {}
    monkeypatch.setattr(polish, "openai_client", lambda: _openai_returning(_completion("ок"), seen))
    assert polish._openai(Cfg(llm_model=model), "system", "текст") == "ок"
    assert "max_tokens" not in seen and seen["max_completion_tokens"] == polish.MAX_TOKENS
    assert ("temperature" in seen) is has_temperature


# ------------------------------------------------------------ живое распознавание

def _blocks(level, seconds):
    n = round(seconds / live.CHUNK_S)
    return [(b"\0" * 2048, level)] * n


def test_quiet_phrase_is_not_dropped_but_falls_back_to_full_recording():
    sent = []
    job = live.LiveTranscriber(lambda wav, prev: sent.append(wav) or f"seg{len(sent)}")
    for data, level in (_blocks(0.3, 5) + _blocks(0.0, 0.6) + _blocks(0.04, 5) + _blocks(0.0, 0.6)
                        + _blocks(0.3, 5) + _blocks(0.0, 0.6)):
        job.feed(data, level)
    assert job.finish(timeout=5) is None          # шёпот не выброшен: запись уйдёт целиком


def test_real_silence_is_still_skipped():
    job = live.LiveTranscriber(lambda wav, prev: "seg")
    for data, level in _blocks(0.3, 5) + _blocks(0.0, 0.6) + _blocks(0.005, 5) + _blocks(0.0, 0.6):
        job.feed(data, level)
    assert job.finish(timeout=5) == "seg"


# ------------------------------------------------------------------ микрофон

class DyingStream:
    """Отдаёт несколько блоков, потом «гарнитуру выдернули»."""

    def __init__(self, blocks):
        self.blocks = blocks

    def read(self, _n, exception_on_overflow=False):
        if self.blocks <= 0:
            raise OSError("Unanticipated host error")
        self.blocks -= 1
        return b"\1\0" * audio.CHUNK

    def stop_stream(self):
        pass

    def close(self):
        pass


def _bare_recorder(on_auto_stop=None):
    rec = audio.Recorder.__new__(audio.Recorder)
    rec._on_level, rec._on_auto_stop = None, on_auto_stop
    rec._lock = threading.Lock()
    rec._thread, rec._stop_evt = None, threading.Event()
    rec._frames, rec._recording, rec._error, rec.on_block = [], True, None, None
    return rec


def test_mic_lost_mid_recording_keeps_what_was_said_and_asks_to_finish():
    stopped = []
    rec = _bare_recorder(on_auto_stop=lambda: stopped.append(True))
    frames = rec._frames
    rec._run(DyingStream(5), 60, threading.Event(), frames)
    assert len(frames) == 5                       # сказанное до обрыва на месте
    assert rec.error and stopped == [True]        # контроллер сразу распознает записанное
    assert rec.stop()                             # и получит WAV, а не None


def test_hung_old_thread_is_isolated_and_new_recording_still_starts(monkeypatch):
    rec = _bare_recorder()
    rec._recording, rec._zombies = False, []
    hang = threading.Event()
    old = rec._thread = threading.Thread(target=hang.wait, daemon=True)
    old.start()
    rec._pa = SimpleNamespace(terminate=lambda: pytest.fail("Pa_Terminate при живом потоке"))
    monkeypatch.setattr(audio, "_input_devices", lambda pa: [])
    monkeypatch.setattr(rec, "_open", lambda index: DyingStream(10**6))
    try:
        assert rec.start() is True                # новая запись идёт, старый поток отложен
        assert rec._zombies == [old] and rec._thread is not old
        rec.stop()
        rec.close()                               # зависший поток жив — PortAudio не трогаем
    finally:
        hang.set()


def test_recording_is_capped_below_the_25_mb_upload_limit():
    assert audio.MAX_RECORD_SECONDS * audio.RATE * audio.SAMPLE_WIDTH < 25 * 1024 * 1024
