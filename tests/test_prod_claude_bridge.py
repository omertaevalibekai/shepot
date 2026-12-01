"""Мост Claude Code: wait при раннем возврате, PostToolUse закрывает свой вопрос,
токен в хуках, запись settings.json, разбор запроса. Только tmp_path: реальные
%APPDATA% и ~/.claude/settings.json не трогаем."""

import http.client
import json
import os
import threading
import time

import pytest

from shepot import claude_bridge, claude_hooks, errlog
from shepot.claude_bridge import Bridge, Permission, Session


@pytest.fixture
def tmp_token(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_bridge, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(claude_bridge, "TOKEN_FILE", tmp_path / "claude_token")
    monkeypatch.setattr(claude_hooks, "SETTINGS", tmp_path / "settings.json")
    monkeypatch.setattr(errlog, "LOG_PATH", tmp_path / "errors.log")
    return tmp_path


def _bridge_with(sid="a", state="think"):
    b = Bridge()
    b.sessions[sid] = Session(sid, sid, state=state, pid=1)
    return b


# ------------------------------------------------------- 1. ранний возврат → wait
def test_island_off_permission_puts_session_in_wait():
    b = _bridge_with()
    b.ask_permissions = False
    assert b.handle("PermissionRequest", {"session_id": "a", "tool_name": "Bash"}) == {}
    assert b.sessions["a"].state == "wait"
    assert b.reply_target() is None                 # голос не уйдёт в меню разрешения
    b.handle("PostToolUse", {"session_id": "a", "tool_name": "Bash"})
    assert b.sessions["a"].state == "think"


def test_subagent_permission_puts_session_in_wait():
    b = _bridge_with()
    assert b.handle("PermissionRequest", {"session_id": "a", "agent_id": "x", "tool_name": "Bash"}) == {}
    assert b.sessions["a"].state == "wait"
    assert b.reply_target() is None
    b.handle("PreToolUse", {"session_id": "a", "tool_name": "Read"})
    assert b.sessions["a"].state == "wait"          # основной агент работает, а вопрос субагента открыт
    b.handle("PreToolUse", {"session_id": "a", "agent_id": "y", "tool_name": "Read"})
    assert b.sessions["a"].state == "wait"          # другой субагент — тоже не повод
    b.handle("Stop", {"session_id": "a"})
    assert b.sessions["a"].state == "done"


def test_subagent_post_tool_use_leaves_wait():
    b = _bridge_with()
    b.handle("PermissionRequest", {"session_id": "a", "agent_id": "x", "tool_name": "Bash"})
    b.handle("PostToolUse", {"session_id": "a", "agent_id": "x", "tool_name": "Bash"})
    assert b.sessions["a"].state == "think"


def test_user_prompt_leaves_wait():
    b = _bridge_with(state="wait")
    b.handle("UserPromptSubmit", {"session_id": "a"})
    assert b.sessions["a"].state == "think"


# ------------------------------------------- 2. PostToolUse закрывает только свой вопрос
def _ask_in_thread(b, payload):
    th = threading.Thread(target=b.handle, args=("PermissionRequest", payload), daemon=True)
    th.start()
    for _ in range(300):
        if any(r.tool == payload["tool_name"] for r in b.pending):
            break
        time.sleep(0.01)
    return th


def test_post_tool_use_closes_only_matching_request(monkeypatch):
    monkeypatch.setattr(claude_bridge, "DECISION_WAIT_S", 5.0)
    b = _bridge_with()
    bash = {"session_id": "a", "tool_name": "Bash", "tool_input": {"command": "ls"}}
    edit = {"session_id": "a", "tool_name": "Edit", "tool_input": {"file_path": "a.py"}}
    t1, t2 = _ask_in_thread(b, bash), _ask_in_thread(b, edit)
    reqs = {r.tool: r for r in b.pending}
    assert set(reqs) == {"Bash", "Edit"}
    b.handle("PostToolUse", {"session_id": "a", "tool_name": "Read", "tool_input": {"file_path": "x"}})
    assert not any(r.done.is_set() for r in reqs.values())        # чужой инструмент ничего не закрыл
    b.handle("PostToolUse", {"session_id": "a", "tool_name": "Bash", "tool_input": {"command": "pwd"}})
    assert not reqs["Bash"].done.is_set()                          # тот же инструмент, другой ввод
    b.handle("PostToolUse", bash)
    assert reqs["Bash"].done.is_set() and not reqs["Edit"].done.is_set()
    assert b.sessions["a"].state == "wait"                         # Edit ещё ждёт
    b.decide(reqs["Edit"], True)
    t1.join(2)
    t2.join(2)
    assert b.sessions["a"].state == "think"


def test_post_tool_use_matches_by_tool_use_id():
    b = _bridge_with()
    first = Permission("a", "a", "Bash", "ls", [], {"command": "ls"}, "id1")
    second = Permission("a", "a", "Bash", "ls", [], {"command": "ls"}, "id2")
    b.pending += [first, second]
    b.handle("PostToolUse", {"session_id": "a", "tool_name": "Bash", "tool_input": {"command": "ls"},
                             "tool_use_id": "id2"})
    assert second.done.is_set() and not first.done.is_set()


# --------------------------------------------------------------- 4. токен в хуках
def test_stale_token_is_not_installed_and_bridge_refreshes(tmp_token):
    settings = tmp_token / "settings.json"
    claude_hooks.install(settings)
    assert claude_hooks.status(settings) == "on" and claude_hooks.is_installed(settings)

    claude_bridge.TOKEN_FILE.write_text("new-token", encoding="utf-8")   # токен пересоздали
    assert claude_hooks.status(settings) == "stale"
    assert not claude_hooks.is_installed(settings)

    Bridge._sync_hooks()                                    # то же, что при старте моста
    assert claude_hooks.is_installed(settings)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert all(g["hooks"][0]["headers"]["X-Shepot-Token"] == "new-token"
               for groups in data["hooks"].values() for g in groups)


def test_sync_does_nothing_without_our_hooks(tmp_token):
    settings = tmp_token / "settings.json"
    settings.write_text('{"model": "opus"}', encoding="utf-8")
    assert claude_hooks.refresh_token(settings) is False
    assert settings.read_text(encoding="utf-8") == '{"model": "opus"}'


def test_unreadable_token_file_is_not_overwritten(tmp_token, monkeypatch):
    claude_bridge.TOKEN_FILE.write_text("keep-me", encoding="utf-8")
    real_read = type(claude_bridge.TOKEN_FILE).read_text

    def locked(self, *a, **k):
        if self == claude_bridge.TOKEN_FILE:
            raise PermissionError("locked")
        return real_read(self, *a, **k)
    monkeypatch.setattr(type(claude_bridge.TOKEN_FILE), "read_text", locked)
    with pytest.raises(OSError):
        claude_bridge.token()
    b = Bridge()
    assert b.start(port=0) is False and b.error
    monkeypatch.setattr(type(claude_bridge.TOKEN_FILE), "read_text", real_read)
    assert claude_bridge.TOKEN_FILE.read_text(encoding="utf-8") == "keep-me"


# ------------------------------------------------------------ 5. _save / _load
def test_load_bom_and_non_dict(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text('{"model": "opus"}', encoding="utf-8-sig")
    assert claude_hooks._load(p) == {"model": "opus"}
    p.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError):
        claude_hooks._load(p)
    p.write_text('{"hooks": []}', encoding="utf-8")
    with pytest.raises(ValueError):
        claude_hooks._load(p)
    assert claude_hooks.status(p) == "off"


def test_save_keeps_three_backups(tmp_path, monkeypatch):
    p = tmp_path / "settings.json"
    p.write_text("{}", encoding="utf-8")
    stamps = iter(f"20260101-00000{i}" for i in range(6))
    monkeypatch.setattr(claude_hooks.time, "strftime", lambda _fmt: next(stamps))
    for i in range(6):
        claude_hooks._save(p, {"n": i})
    backups = sorted(x.name for x in tmp_path.glob("settings.json.shepot-backup-*"))
    assert backups == [f"settings.json.shepot-backup-20260101-00000{i}" for i in (3, 4, 5)]
    assert json.loads(p.read_text(encoding="utf-8")) == {"n": 5}


def test_save_writes_through_symlink(tmp_path):
    real = tmp_path / "real" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "settings.json"
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError):
        pytest.skip("нет прав на симлинки")
    claude_hooks._save(link, {"model": "opus"})
    assert link.is_symlink()
    assert json.loads(real.read_text(encoding="utf-8")) == {"model": "opus"}


# ------------------------------------------------- 7. токен и Content-Length
@pytest.fixture
def server(tmp_token):
    claude_bridge.TOKEN_FILE.write_text("secret", encoding="utf-8")
    b = Bridge()
    assert b.start(port=0), b.error
    yield b, b._server.server_address[1]
    b.stop()


def _post(port, headers, body=b"{}"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("POST", "/claude/SessionStart", skip_accept_encoding=True)
    for k, v in headers.items():
        conn.putheader(k, v)
    conn.endheaders()
    if body:
        conn.send(body)
    status = conn.getresponse().status
    conn.close()
    return status


def test_http_token_and_length(server):
    _b, port = server
    good = {"X-Shepot-Token": "secret"}
    assert _post(port, {**good, "Content-Length": "2"}) == 200
    assert _post(port, {"X-Shepot-Token": "wrong", "Content-Length": "2"}) == 403
    assert _post(port, {"Content-Length": "2"}) == 403
    assert _post(port, {**good, "Content-Length": "abc"}, b"") == 400
    assert _post(port, {**good, "Content-Length": "-5"}, b"") == 400
    assert _post(port, {**good, "Content-Length": str(2 * 1024 * 1024)}, b"") == 413


def test_port_is_exclusive(server):
    _b, port = server
    other = Bridge()
    assert other.start(port=port) is False
    assert str(port) in other.error
