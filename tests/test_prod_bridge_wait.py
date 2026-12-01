"""Сессия не застревает в «ждёт разрешения», если в терминале отказали или инструмент упал."""

from test_prod_claude_bridge import _bridge_with


def test_main_agent_next_tool_leaves_wait_after_terminal_answer():
    b = _bridge_with()
    b.ask_permissions = False
    b.handle("PermissionRequest", {"session_id": "a", "tool_name": "Bash"})
    assert b.sessions["a"].state == "wait"
    b.handle("PreToolUse", {"session_id": "a", "tool_name": "Read"})   # отказали — Claude пошёл дальше
    assert b.sessions["a"].state == "think"


def test_same_subagent_moving_on_leaves_wait():
    b = _bridge_with()
    b.handle("PermissionRequest", {"session_id": "a", "agent_id": "x", "tool_name": "Bash"})
    b.handle("PreToolUse", {"session_id": "a", "agent_id": "x", "tool_name": "Read"})
    assert b.sessions["a"].state == "think"
