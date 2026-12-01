"""История диктовок — чтобы вернуть текст, который не вставился."""

from __future__ import annotations

import json
import threading
from datetime import datetime

from . import errlog
from .config import HISTORY_PATH, atomic_write_text, load_json


class History:
    def __init__(self, limit: int = 200) -> None:
        self._lock = threading.Lock()
        self._limit = limit
        self._items: list[dict] = []
        self._load()

    def _load(self) -> None:
        data = load_json(HISTORY_PATH, "history")
        if isinstance(data, list):
            self._items = [i for i in data if isinstance(i, dict)]

    def _save(self) -> None:
        try:
            atomic_write_text(HISTORY_PATH, json.dumps(self._items, ensure_ascii=False, indent=1))
        except OSError as exc:
            errlog.exception("history.save", exc)

    def add(self, text: str, mode: str, seconds: float) -> None:
        if not text.strip():
            return
        with self._lock:
            self._items.insert(
                0,
                {
                    "text": text,
                    "mode": mode,
                    "seconds": round(seconds, 1),
                    "at": datetime.now().isoformat(timespec="seconds"),
                },
            )
            del self._items[self._limit :]
            self._save()

    def items(self) -> list[dict]:
        with self._lock:
            return list(self._items)

    def clear(self) -> None:
        with self._lock:
            self._items = []
            self._save()
