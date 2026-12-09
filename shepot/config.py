"""Хранение настроек приложения в %APPDATA%\\Shepot\\config.json."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

APP_NAME = "Shepot"

CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
CONFIG_PATH = CONFIG_DIR / "config.json"
HISTORY_PATH = CONFIG_DIR / "history.json"

MODES = ("raw", "clean", "translate")
TONES = ("preserve", "neutral", "casual", "formal")

DEFAULTS: dict = {
    # --- горячие клавиши ---
    "hotkey": "ctrl+space",
    "hotkey_mode": "toggle",       # toggle | ptt (push-to-talk) | pair (старт и стоп разными)
    "hotkey_stop": "",             # клавиша остановки для режима pair
    "cancel_key": "esc",
    # --- обработка ---
    "mode": "clean",               # raw | clean | translate
    "tone": "preserve",            # preserve | neutral | casual | formal
    "source_language": "auto",     # auto | ru | en | kk | ...
    "target_language": "en",       # куда переводить в режиме translate
    "vocabulary": [],              # имена, бренды, термины
    "latin_terms": True,           # английские слова в русской речи — латиницей
    "learn_corrections": True,     # исправил термин после вставки → он попадает в словарь
    "live_transcribe": True,       # длинная диктовка распознаётся кусками, пока человек говорит
    "window_context": False,       # имена и текст из окна — подсказка распознаванию и чистке; текст уходит в API, поэтому только по желанию
    "replacements": {},            # выученное «как распознал → как надо» (learn.py)
    "custom_instruction": "",      # своя добавка к промпту
    # --- распознавание речи ---
    "stt_backend": "openai",       # openai | local
    "stt_model": "gpt-4o-transcribe",
    "local_model": "small",        # tiny | base | small | medium | large-v3
    "local_device": "auto",        # auto | cuda | cpu
    # --- постобработка текстом ---
    "llm_provider": "openai",      # openai | anthropic | none
    "llm_model": "gpt-4o-mini",
    "anthropic_model": "claude-opus-5",
    # --- запись ---
    "input_device": None,          # имя микрофона (старые версии: индекс PyAudio), None = по умолчанию
    "max_seconds": 120,
    "min_seconds": 0.35,
    # --- вставка ---
    "insert_method": "paste",      # paste (Ctrl+V) | type (SendInput) | clipboard
    "restore_clipboard": True,
    "restore_delay": 0.6,          # через сколько вернуть прежний буфер
    # --- голосовая правка ---
    "voice_edit": True,            # есть выделение → речь считается командой правки
    # --- Claude Code ---
    "claude_island": True,         # показывать сессии Claude Code в острове (нужны хуки)
    "claude_reply": True,          # своя клавиша — голосовой ответ сессии Claude Code
    "claude_reply_hotkey": "ctrl+alt+space",
    # --- окна и проекты ---
    "ghost": True,                 # Alt + колесо над окном — прозрачность
    "jump": True,                  # горячая клавиша — поиск проекта и его рабочее место
    "jump_hotkey": "win+j",
    "jump_root": "",               # пусто = Рабочий стол\AI Projects
    "jump_recent": {},             # путь проекта → когда открывали прыжком
    "jump_pinned": [],             # закреплённые проекты — всегда сверху
    "jump_options": {},            # путь проекта → что открывать (галочки)
    # --- скриншоты в терминал ---
    "clipshot": False,             # картинка в буфере → PNG на диске + путь в буфере
    "clipshot_dir": "",            # пусто = %TEMP%\claude-shots
    "clipshot_keep_days": 7,       # через сколько дней убирать старые снимки
    # --- интерфейс ---
    "hud": True,
    "island_place": {},            # куда перетащили остров: монитор → доли рабочей области или край (ушко)
    "island_screen": "",           # монитор, где остров оставили; пусто — под курсором
    "play_sounds": True,
    "history_limit": 200,
    "autostart": False,
    "ui_language": "auto",         # язык интерфейса: auto (как в Windows) | ru | en
    "ui_theme": "dark",            # оформление настроек: auto | dark | light
    "check_updates": True,         # раз в сутки спрашивать GitHub о новой версии
    "update_notified": "",         # о какой версии уже сказали всплывашкой
}


def atomic_write_text(path: Path, text: str, retries: int = 3, pause: float = 0.1) -> None:
    """Запись целиком или никак: tmp → flush → fsync → os.replace.

    Обрыв посреди записи оставляет прежний файл, а не обрезанный JSON. На Windows
    replace бросает PermissionError, пока файл держит антивирус или OneDrive, —
    повторяем несколько раз. Окончательная неудача — OSError наружу.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(retries):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == retries - 1:
                    raise
                time.sleep(pause)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def quarantine(path: Path, where: str, reason: str = "") -> Path | None:
    """Битый файл не затираем: переименовываем в <имя>.broken-<время> и пишем в журнал."""
    from . import errlog

    path = Path(path)
    target = path.with_name(f"{path.name}.broken-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        path.replace(target)
    except OSError as exc:
        errlog.record(where, f"битый {path.name} не удалось отложить: {exc}")
        return None
    errlog.record(where, f"битый {path.name} отложен в {target.name}: {reason}")
    return target


def load_json(path: Path, where: str):
    """JSON из файла или None: нет файла, не читается, битый (тогда он отложен в сторону)."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8-sig")     # BOM появляется после правки Блокнотом
    except UnicodeDecodeError as exc:
        quarantine(path, where, str(exc))
        return None
    except OSError:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        quarantine(path, where, str(exc))
        return None


class Config:
    """Потокобезопасная обёртка над JSON-файлом настроек."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data = dict(DEFAULTS)
        self.load()

    # ------------------------------------------------------------------ io
    def load(self) -> None:
        with self._lock:
            stored = load_json(CONFIG_PATH, "config")
            if not isinstance(stored, dict):
                stored = {}
            # неизвестные ключи отбрасываем, недостающие берём из DEFAULTS
            for key in DEFAULTS:
                if key in stored:
                    self._data[key] = stored[key]

    def save(self) -> bool:
        """Пишет настройки на диск. False — не вышло (причина в журнале ошибок)."""
        with self._lock:
            text = json.dumps(self._data, ensure_ascii=False, indent=2)
            try:
                atomic_write_text(CONFIG_PATH, text)
            except OSError as exc:
                from . import errlog

                errlog.exception("config.save", exc)
                return False
            return True

    # --------------------------------------------------------------- access
    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, DEFAULTS.get(key, default))

    def set(self, key: str, value) -> None:
        with self._lock:
            self._data[key] = value

    def update(self, values: dict) -> None:
        with self._lock:
            self._data.update(values)

    def as_dict(self) -> dict:
        with self._lock:
            return dict(self._data)

    def __getitem__(self, key: str):
        return self.get(key)
