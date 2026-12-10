"""Щелчок по ушку открывает список сессий Claude Code, второй щелчок закрывает."""

from PySide6.QtWidgets import QApplication

from shepot import hud as H
from shepot.claude_island import ClaudeIsland

app = QApplication.instance() or QApplication([])


class _Bridge:
    pending: list = []

    def __getattr__(self, name):
        class _Sig:
            def connect(self, *_a):
                pass
        return _Sig()

    def snapshot(self):
        return []


def test_ear_click_toggles_session_list():
    h = H.Hud()
    island = ClaudeIsland(_Bridge(), h)
    island.enabled = True
    h.earClicked.emit()
    assert island._ear_open and island.view == "list"
    h.earClicked.emit()
    assert not island._ear_open and island.view != "list"
