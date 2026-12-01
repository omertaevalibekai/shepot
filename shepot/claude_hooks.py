"""Подключение и отключение хуков Шёпота в настройках Claude Code (~/.claude/settings.json).

Трогаем только свои записи — их узнаём по адресу моста. Перед записью
кладём рядом резервную копию (последние KEEP_BACKUPS). Пока Шёпот выключен,
Claude Code работает как обычно, но пишет об ошибке хука; поэтому есть «Отключить».
"""

from __future__ import annotations

import hmac
import json
import shutil
import time
from pathlib import Path

from . import claude_bridge

SETTINGS = Path.home() / ".claude" / "settings.json"
EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PermissionRequest",
          "Notification", "Stop", "SessionEnd")
MARK = f"127.0.0.1:{claude_bridge.PORT}/claude/"
TOKEN_HEADER = "X-Shepot-Token"
KEEP_BACKUPS = 3


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")    # -sig: Блокнот пишет BOM
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидался объект JSON {{...}}, а там {type(data).__name__}")
    hooks = data.get("hooks")
    if hooks is not None and not (isinstance(hooks, dict) and all(isinstance(g, list) for g in hooks.values())):
        raise ValueError(f"{path}: раздел hooks не в формате Claude Code")
    return data


def _ours(group) -> list[dict]:
    if not isinstance(group, dict):
        return []
    return [h for h in group.get("hooks") or [] if isinstance(h, dict) and MARK in str(h.get("url", ""))]


def _is_ours(group) -> bool:
    return bool(_ours(group))


def _our_hooks(data: dict) -> list[dict]:
    return [h for groups in (data.get("hooks") or {}).values() for g in groups for h in _ours(g)]


def _strip(data: dict) -> dict:
    hooks = data.get("hooks") or {}
    for event in list(hooks):
        kept = [g for g in hooks[event] if not _is_ours(g)]
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    return data


def _save(path: Path, data: dict) -> None:
    target = path.resolve()                     # симлинк на settings.json не рвём: пишем в сам файл
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copy2(target, target.with_name(f"{target.name}.shepot-backup-{time.strftime('%Y%m%d-%H%M%S')}"))
        backups = sorted(target.parent.glob(f"{target.name}.shepot-backup-*"))
        for old in backups[:-KEEP_BACKUPS]:
            try:
                old.unlink()
            except OSError:
                pass
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def status(path: Path | None = None) -> str:
    """"off" — хуков нет; "on" — наши, с текущим токеном; "stale" — наши, но токен устарел."""
    path = path or SETTINGS                     # не по умолчанию в сигнатуре: тесты подменяют SETTINGS
    try:
        ours = _our_hooks(_load(path))
    except (OSError, ValueError):
        return "off"
    if not ours:
        return "off"
    try:
        secret = claude_bridge.read_token() or ""
    except OSError:
        return "stale"
    good = secret and all(
        hmac.compare_digest(str((h.get("headers") or {}).get(TOKEN_HEADER, "")).encode("utf-8"),
                            secret.encode("utf-8"))
        for h in ours)
    return "on" if good else "stale"


def is_installed(path: Path | None = None) -> bool:
    """Подключены и работают: со старым токеном мост ответит 403, значит — не подключены."""
    path = path or SETTINGS
    return status(path) == "on"


def refresh_token(path: Path | None = None) -> bool:
    """Хуки наши, но токен старый — переписать токен в них. True, если переписали."""
    path = path or SETTINGS
    if status(path) != "stale":
        return False
    secret = claude_bridge.token()
    data = _load(path)
    for h in _our_hooks(data):
        headers = h.get("headers") if isinstance(h.get("headers"), dict) else {}
        headers[TOKEN_HEADER] = secret
        h["headers"] = headers
    _save(path, data)
    return True


def install(path: Path | None = None) -> None:
    path = path or SETTINGS
    data = _strip(_load(path))
    secret = claude_bridge.token()
    hooks = data.setdefault("hooks", {})
    for event in EVENTS:
        hooks.setdefault(event, []).append({"hooks": [{
            "type": "http",
            "url": f"http://{MARK}{event}",
            "headers": {TOKEN_HEADER: secret},
            # разрешение ждёт человека; остальное — мгновенный ответ
            "timeout": int(claude_bridge.DECISION_WAIT_S) + 15 if event == "PermissionRequest" else 5,
        }]})
    _save(path, data)


def uninstall(path: Path | None = None) -> None:
    path = path or SETTINGS
    if path.exists():
        _save(path, _strip(_load(path)))
