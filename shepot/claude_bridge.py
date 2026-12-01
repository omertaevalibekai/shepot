"""Мост к Claude Code: локальный HTTP-сервер для хуков и список сессий.

Claude Code шлёт события хуков (type "http") на 127.0.0.1. Сервер ведёт
список сессий — кто думает, кто ждёт разрешения, кто закончил — и сообщает
острову через сигналы Qt. На PermissionRequest он ждёт решения из острова
и возвращает его Claude Code; не дождался — возвращает пустой ответ, и
Claude Code спрашивает в терминале как обычно.

Слушаем только 127.0.0.1 и требуем секретный заголовок: иначе любая
страница в браузере могла бы слать на localhost поддельные события.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets as pysecrets
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PySide6.QtCore import QObject, Signal

from . import claude_reply, errlog
from .config import CONFIG_DIR
from .i18n import t

PORT = 47821
TOKEN_FILE = CONFIG_DIR / "claude_token"
DECISION_WAIT_S = 60.0         # дольше не держим: иначе терминал ждёт хук вместо обычного вопроса
REPLY_FRESH_S = 30 * 60        # отвечать голосом можно сессии, которая отзывалась не позже этого
STUCK_S = 600                  # think/wait без событий дольше этого — Stop не пришёл (Esc, закрытое окно)
REAP_S = 5.0                     # как часто проверять, живы ли процессы сессий
MAX_BODY = 1024 * 1024         # тело события больше этого не читаем: 413


def read_token() -> str | None:
    """Токен из файла или None, если файла нет. Файл есть, но не читается — OSError."""
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def token() -> str:
    # Нечитаемый файл (права, блокировка) не перезаписываем молча: OSError уходит наверх
    value = read_token()
    if value:
        return value
    value = pysecrets.token_urlsafe(24)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(value, encoding="utf-8")
    return value


@dataclass
class Session:
    id: str
    name: str
    state: str = "idle"            # think | wait | ask | done | idle
    action: str = ""
    started: float = field(default_factory=time.monotonic)
    updated: float = field(default_factory=time.monotonic)
    pid: int = 0                   # процесс claude: в его консоль уходит голосовой ответ
    wait_agent: str = ""           # чей вопрос о разрешении открыт в терминале: "" — основной агент


@dataclass
class Permission:
    session_id: str
    session_name: str
    tool: str
    summary: str                   # что именно хочет сделать: команда, файл
    suggestions: list
    tool_input: dict = field(default_factory=dict)
    tool_use_id: str = ""
    done: threading.Event = field(default_factory=threading.Event)
    decision: dict | None = None


def describe(tool: str, data: dict) -> str:
    """Коротко, что делает инструмент: «git push origin main», «hud.py»."""
    data = data or {}
    if tool == "Bash":
        return " ".join(str(data.get("command", "")).split())
    for key in ("file_path", "notebook_path", "path"):
        if data.get(key):
            return os.path.basename(str(data[key]).rstrip("\\/")) or str(data[key])
    for key in ("pattern", "url", "query", "description", "prompt"):
        if data.get(key):
            return " ".join(str(data[key]).split())
    return ""


def session_name(payload: dict) -> str:
    title = (payload.get("session_title") or "").strip()
    if title:
        return title
    cwd = (payload.get("cwd") or "").rstrip("\\/")
    if not cwd:
        return "Claude"
    if os.path.normcase(cwd) == os.path.normcase(os.path.expanduser("~")):
        return "~"
    return os.path.basename(cwd)


class _Server(ThreadingHTTPServer):
    """Порт только наш: без SO_REUSEADDR, на Windows — SO_EXCLUSIVEADDRUSE."""

    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _same_token(given: str | None, secret: str) -> bool:
    return hmac.compare_digest((given or "").encode("utf-8"), secret.encode("utf-8"))


class Bridge(QObject):
    """Список сессий и очередь разрешений; сигналы приходят в поток интерфейса."""

    changed = Signal()                    # список сессий изменился
    finished = Signal(str, str)           # имя сессии, первая строка ответа
    permissionAsked = Signal(object)      # Permission
    permissionClosed = Signal(object)     # Permission: решили в терминале или истекло

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.sessions: dict[str, Session] = {}
        self.pending: list[Permission] = []
        self._server: ThreadingHTTPServer | None = None
        self.error = ""
        self.ask_permissions = True           # False: остров выключен, терминал спрашивает сам
        self._reaped = float("-inf")

    # ---------------------------------------------------------------- сервер
    def start(self, port: int = PORT) -> bool:
        try:
            secret = token()
        except OSError as exc:
            self.error = t("Не читается файл ключа моста {path}: {error}", path=TOKEN_FILE, error=exc)
            errlog.exception("claude_bridge.token", exc)
            return False
        if port == PORT:
            self._sync_hooks()              # хуки в settings.json смотрят на PORT; на другом порту — не наши
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):          # без вывода в консоль
                pass

            def do_POST(self):
                if not _same_token(self.headers.get("X-Shepot-Token"), secret) \
                        or not self.path.startswith("/claude/"):
                    self._fail(403)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._fail(400)
                    return
                if length < 0:
                    self._fail(400)
                    return
                if length > MAX_BODY:
                    self._fail(413)
                    return
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    payload = {}
                event = self.path.rsplit("/", 1)[-1]
                try:
                    reply = bridge.handle(event, payload, self.client_address[1])
                except Exception:
                    reply = {}                       # сломаться должен остров, а не Claude Code
                body = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _fail(self, code: int) -> None:
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

        try:
            self._server = _Server(("127.0.0.1", port), Handler)
        except OSError as exc:
            self.error = t("Порт {port} занят: {error}", port=port, error=exc)
            errlog.exception(f"claude_bridge.start:{port}", exc)
            return False
        threading.Thread(target=self._server.serve_forever, daemon=True,
                         name="shepot-claude-bridge").start()
        return True

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    @staticmethod
    def _sync_hooks() -> None:
        """Хуки наши, но с прежним токеном (файл пересоздали) — тихо переписать токен."""
        from . import claude_hooks              # здесь: claude_hooks сам импортирует мост
        try:
            claude_hooks.refresh_token()
        except Exception as exc:
            errlog.exception("claude_bridge.sync_hooks", exc)

    # -------------------------------------------------------------- события
    def handle(self, event: str, p: dict, client_port: int = 0) -> dict:
        sid = p.get("session_id") or "?"
        if p.get("agent_id"):
            return self._subagent(event, sid, str(p.get("agent_id")))
        if event == "SessionEnd":
            with self._lock:
                self.sessions.pop(sid, None)
            self._close_pending(sid)
            self.changed.emit()
            return {}
        with self._lock:
            s = self.sessions.get(sid)
            if s is None:
                s = self.sessions[sid] = Session(sid, session_name(p))
            elif p.get("session_title"):
                s.name = p["session_title"]
            s.updated = time.monotonic()
            need_pid = not s.pid
        if need_pid and client_port:
            # хук шлёт сам процесс claude: по порту соединения узнаём, кто это
            try:
                s.pid = claude_reply.owner_pid(client_port, PORT)
            except Exception:
                pass

        if event == "SessionStart":
            pass
        elif event == "UserPromptSubmit":
            self._set(s, "think", t("думает"), restart=True)
            self._close_pending(sid)
        elif event == "PreToolUse":
            # из wait выводит PreToolUse следующего инструмента, если карточек этой сессии не осталось:
            # разрешение уже дали или отказали в терминале (тогда PostToolUse не придёт)
            if s.state != "wait" or (not s.wait_agent and not self._open_requests(sid)):
                self._set(s, "think", _action(p.get("tool_name", ""), p.get("tool_input")))
        elif event == "PostToolUse":
            self._close_matching(sid, p)             # этот инструмент выполнился — его вопрос решён
            if s.state != "think" and not self._open_requests(sid):
                self._set(s, "think", s.action)
        elif event == "Notification":
            kind = p.get("notification_type")
            if kind == "idle_prompt":
                self._set(s, "ask", t("ждёт ответа"))
            elif kind == "permission_prompt" and s.state != "wait":
                self._set(s, "wait", t("ждёт разрешения в терминале"))
        elif event == "Stop":
            self._set(s, "done", t("готово"))
            self._close_pending(sid)
            line = " ".join((p.get("last_assistant_message") or "").split())
            self.finished.emit(s.name, line)
        elif event == "PermissionRequest":
            return self._ask_permission(s, p)
        self.changed.emit()
        return {}

    def _set(self, s: Session, state: str, action: str, restart: bool = False) -> None:
        if restart or (state == "think" and s.state != "think"):
            s.started = time.monotonic()
        s.state, s.action = state, action

    def _subagent(self, event: str, sid: str, agent: str = "") -> dict:
        """Субагенты не меняют состояние сессии, кроме вопроса о разрешении в её терминале."""
        with self._lock:
            s = self.sessions.get(sid)
        if s is None:
            return {}
        if event == "PermissionRequest":
            # Карточку не показываем, но терминал уже спрашивает: голосовой ответ туда нельзя
            self._set(s, "wait", t("ждёт разрешения в терминале"))
            s.wait_agent = agent
        elif (event in ("PostToolUse", "PreToolUse") and s.state == "wait" and s.wait_agent == agent
              and not self._open_requests(sid)):
            # тот же субагент пошёл дальше — его вопрос в терминале решён
            s.wait_agent = ""
            self._set(s, "think", s.action)
        else:
            return {}
        s.updated = time.monotonic()
        self.changed.emit()
        return {}

    def _ask_permission(self, s: Session, p: dict) -> dict:
        s.wait_agent = ""
        if not self.ask_permissions:
            # остров не покажет карточку: не держим терминал, но меню разрешения уже открыто
            self._set(s, "wait", t("ждёт разрешения в терминале"))
            self.changed.emit()
            return {}
        tool = p.get("tool_name", "")
        data = p.get("tool_input")
        request = Permission(s.id, s.name, tool, describe(tool, data),
                             p.get("permission_suggestions") or [],
                             data if isinstance(data, dict) else {}, str(p.get("tool_use_id") or ""))
        with self._lock:
            self.pending.append(request)
        self._set(s, "wait", t("ждёт разрешения"))
        self.changed.emit()
        self.permissionAsked.emit(request)
        request.done.wait(DECISION_WAIT_S)
        with self._lock:
            if request in self.pending:
                self.pending.remove(request)
        if request.decision is None:
            self.permissionClosed.emit(request)      # не успели — спросит терминал (сессия остаётся в wait)
            return {}
        if not self._open_requests(s.id):
            self._set(s, "think", s.action)
        self.changed.emit()
        return {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                       "decision": request.decision}}

    def decide(self, request: Permission, allow: bool, always: bool = False) -> None:
        """Ответ из острова."""
        if allow:
            decision: dict = {"behavior": "allow"}
            if always and request.suggestions:
                decision["updatedPermissions"] = request.suggestions
        else:
            decision = {"behavior": "deny", "message": "The user denied this in the Shepot island."}
        request.decision = decision
        request.done.set()

    def _close_pending(self, sid: str) -> None:
        with self._lock:
            stale = [r for r in self.pending if r.session_id == sid]
        for request in stale:
            request.done.set()                       # решение без нас: терминал уже ответил

    def _open_requests(self, sid: str) -> list[Permission]:
        with self._lock:
            return [r for r in self.pending if r.session_id == sid and not r.done.is_set()]

    def _close_matching(self, sid: str, p: dict) -> None:
        """PostToolUse закрывает только вопрос о своём инструменте, не все вопросы сессии."""
        use_id = str(p.get("tool_use_id") or "")
        tool, data = p.get("tool_name", ""), p.get("tool_input")
        for request in self._open_requests(sid):
            if use_id and request.tool_use_id:
                same = request.tool_use_id == use_id
            else:
                same = request.tool == tool and request.tool_input == (data if isinstance(data, dict) else {})
            if same:
                request.done.set()                   # решили в терминале
                return

    def reply_target(self) -> Session | None:
        """Кому уйдёт голосовой ответ: сессия, которая ждёт ответа или только что закончила.

        Ждущая ответа важнее закончившей; среди равных — та, что отозвалась последней.
        Думающей сессии тоже можно ответить: Claude Code поставит сообщение в очередь.
        Сессии в «wait» не отвечаем: Enter в открытом меню разрешения подтвердил бы команду.
        """
        now = time.monotonic()
        rank = {"ask": 0, "done": 1, "think": 2}
        with self._lock:
            alive = [s for s in self.sessions.values()
                     if s.pid and s.state in rank and now - s.updated <= REPLY_FRESH_S]
        if not alive:
            return None
        return min(alive, key=lambda s: (rank[s.state], -s.updated))

    def replied(self, s: Session) -> None:
        """Ответ ушёл в терминал: сессия снова думает (UserPromptSubmit подтвердит)."""
        self._set(s, "think", t("думает"), restart=True)
        s.updated = time.monotonic()
        self.changed.emit()

    def snapshot(self) -> list[Session]:
        with self._lock:
            now = time.monotonic()
            waiting = {r.session_id for r in self.pending}
            if now - self._reaped > REAP_S:          # OpenProcess на каждую сессию — не чаще раза в REAP_S
                self._reaped = now
                for sid in [k for k, s in self.sessions.items() if s.pid and not claude_reply.pid_alive(s.pid)]:
                    del self.sessions[sid]           # окно закрыто, SessionEnd не пришёл
            for s in self.sessions.values():
                idle = now - s.updated
                if (s.state == "done" and idle > 600)                         or (s.state == "think" and idle > STUCK_S)                         or (s.state == "wait" and s.id not in waiting and idle > STUCK_S):
                    s.state, s.action = "idle", ""
            return sorted(self.sessions.values(), key=lambda x: x.started)


def _action(tool: str, data) -> str:
    detail = describe(tool, data or {})
    names = {"Read": "читает", "Edit": "правит", "Write": "пишет", "Bash": "запускает",
             "Grep": "ищет", "Glob": "ищет файлы", "WebFetch": "читает страницу",
             "WebSearch": "ищет в сети", "Task": "запустил агента", "Agent": "запустил агента"}
    verb = t(names[tool]) if tool in names else tool
    return f"{verb} {detail}".strip() if detail else verb
