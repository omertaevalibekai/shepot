"""Буфер с форматами Excel не трогаем: короткий текст набираем, а не вставляем."""
from shepot import inserter


def _patch(monkeypatch, unrestorable):
    calls = {"type": [], "paste": 0, "set": []}
    monkeypatch.setattr(inserter, "clipboard_has_unrestorable", lambda: unrestorable)
    monkeypatch.setattr(inserter, "flush_pending_restore", lambda: None)
    monkeypatch.setattr(inserter, "_blocked_by_uipi", lambda: False)
    monkeypatch.setattr(inserter, "_release_modifiers", lambda: None)
    monkeypatch.setattr(inserter, "type_text", lambda t: calls["type"].append(t))
    monkeypatch.setattr(inserter, "send_paste", lambda: calls.__setitem__("paste", calls["paste"] + 1))
    monkeypatch.setattr(inserter, "set_clipboard_text", lambda t: calls["set"].append(t))
    monkeypatch.setattr(inserter, "take_snapshot", lambda: None)
    monkeypatch.setattr(inserter, "clipboard_seq", lambda: 1)
    monkeypatch.setattr(inserter.time, "sleep", lambda s: None)
    return calls


def test_excel_clipboard_short_text_is_typed(monkeypatch):
    calls = _patch(monkeypatch, True)
    assert inserter.insert("привет", method="paste") is True
    assert calls["type"] == ["привет"] and calls["paste"] == 0 and calls["set"] == []


def test_excel_clipboard_long_text_still_pasted(monkeypatch):
    calls = _patch(monkeypatch, True)
    long = "а" * (inserter.TYPE_INSTEAD_MAX_CHARS + 1)
    inserter.insert(long, method="paste")
    assert calls["type"] == [] and calls["paste"] == 1


def test_plain_clipboard_pasted(monkeypatch):
    calls = _patch(monkeypatch, False)
    inserter.insert("привет", method="paste")
    assert calls["type"] == [] and calls["paste"] == 1


def test_no_restore_means_no_switch(monkeypatch):
    calls = _patch(monkeypatch, True)
    inserter.insert("привет", method="paste", restore_clipboard=False)
    assert calls["type"] == [] and calls["paste"] == 1
