"""Распознавание речи: облако (OpenAI) или локально (faster-whisper)."""

from __future__ import annotations

import io
import threading

from . import errlog
from .i18n import t
from .providers import ProviderError, humanize, openai_client


class SttError(RuntimeError):
    pass


_HTML_MARKERS = ("<!doctype", "<html", "<head", "<body", "<script", "<?xml")


def looks_like_html(text: str) -> bool:
    """Портал входа в Wi-Fi, прокси или капча отвечают кодом 200 со страницей вместо текста."""
    head = (text or "").lstrip()[:512].lower()
    return head.startswith("<") and any(marker in head for marker in _HTML_MARKERS)


def captive_portal_message() -> str:
    return t("Сеть подменила ответ сервера — похоже на страницу входа в Wi-Fi или прокси. "
             "Откройте браузер, войдите в сеть и повторите.")


# ---------------------------------------------------------------- OpenAI ---

def _transcribe_openai(wav: bytes, model: str, language: str | None, hint: str) -> str:
    try:
        client = openai_client()
    except ProviderError as exc:
        raise SttError(str(exc)) from exc
    audio = io.BytesIO(wav)
    audio.name = "speech.wav"  # SDK определяет формат по имени файла
    kwargs = {"model": model, "file": audio, "response_format": "text"}
    if language:
        kwargs["language"] = language
    if hint:
        kwargs["prompt"] = hint
    try:
        result = client.audio.transcriptions.create(**kwargs)
    except Exception as exc:
        errlog.exception("stt", exc)
        raise SttError(t("Ошибка распознавания: {error}", error=humanize(exc))) from exc
    # при response_format="text" SDK отдаёт строку
    text = result if isinstance(result, str) else getattr(result, "text", "")
    if not isinstance(text, str) or looks_like_html(text):
        errlog.record("stt", f"non-text response: {str(text)[:200]!r}")
        raise SttError(captive_portal_message())
    return text


# --------------------------------------------------------- faster-whisper ---

_local_models: dict[tuple[str, str], object] = {}
_local_lock = threading.Lock()


def _get_local_model(name: str, device: str):
    key = (name, device)
    with _local_lock:
        if key not in _local_models:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise SttError(
                    "Не установлен faster-whisper. Выполните: "
                    "pip install faster-whisper"
                ) from exc
            if device == "auto":
                device = "cuda" if _cuda_available() else "cpu"
            compute_type = "float16" if device == "cuda" else "int8"
            try:
                _local_models[key] = WhisperModel(
                    name, device=device, compute_type=compute_type
                )
            except Exception as exc:
                raise SttError(f"Не удалось загрузить модель {name}: {exc}") from exc
        return _local_models[key]


def _cuda_available() -> bool:
    try:
        import ctypes

        ctypes.CDLL("nvcuda.dll")
        return True
    except OSError:
        return False


def _transcribe_local(wav: bytes, name: str, device: str,
                      language: str | None, hint: str) -> str:
    model = _get_local_model(name, device)
    try:
        segments, _info = model.transcribe(
            io.BytesIO(wav),
            language=language,
            vad_filter=True,
            initial_prompt=hint or None,
            beam_size=5,
        )
        return "".join(segment.text for segment in segments).strip()
    except Exception as exc:
        raise SttError(f"Ошибка локального распознавания: {exc}") from exc


# ------------------------------------------------------------------- API ---

# Без подсказки модель пишет часть терминов кириллицей («пул-реквест», «фигму»,
# «онбординг»); с подсказкой — латиницей, но надёжно только те, что в ней названы.
# Поэтому к общей подсказке добавляется словарь пользователя (он сам учится, см. learn.py).
LATIN_TERMS_HINT = ("Русская речь с английскими терминами. Английские слова и названия пишутся "
                    "латиницей, как в оригинале: deploy, pull request, Docker, GitHub, Figma, API.")


def build_hint(cfg) -> str:
    vocabulary = [t.strip() for t in (cfg.get("vocabulary") or []) if t.strip()]
    if not cfg.get("latin_terms"):
        return ", ".join(vocabulary)
    if not vocabulary:
        return LATIN_TERMS_HINT
    return LATIN_TERMS_HINT + " Также: " + ", ".join(vocabulary[-80:]) + "."


def transcribe(wav: bytes, cfg, hint: str | None = None) -> str:
    """Переводит WAV-байты в текст согласно настройкам.

    hint — готовая подсказка (с контекстом окна и концом предыдущего куска);
    без неё берётся общая из build_hint.
    """
    language = cfg.get("source_language") or "auto"
    language = None if language == "auto" else language
    if hint is None:
        hint = build_hint(cfg)

    if cfg.get("stt_backend") == "local":
        return _transcribe_local(
            wav, cfg.get("local_model"), cfg.get("local_device"), language, hint
        )
    return _transcribe_openai(wav, cfg.get("stt_model"), language, hint)


def preload(cfg) -> None:
    """Прогревает локальную модель, чтобы первая диктовка не ждала загрузки."""
    if cfg.get("stt_backend") == "local":
        try:
            _get_local_model(cfg.get("local_model"), cfg.get("local_device"))
        except SttError:
            pass
