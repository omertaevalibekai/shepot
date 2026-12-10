"""У края остаётся только ушко: наведение не выдвигает ни капсулу, ни список Claude Code."""

from PySide6.QtWidgets import QApplication

from shepot import hud as H

app = QApplication.instance() or QApplication([])


def test_hover_on_ear_keeps_it_folded():
    h = H.Hud()
    h._dock = "right"
    h._hover = True
    h._state = "idle"
    assert h._target_fold() == 0.0
    h._state = "listening"
    assert h._target_fold() == 0.0
    h._state = "error"
    assert h._target_fold() == 1.0          # ошибку всё же показываем текстом


def test_ear_peeks_a_little_and_is_glass():
    h = H.Hud()
    h._dock = "right"
    h._state = "idle"
    h._fold = 0.0
    h._peek = 0.0
    narrow = h._capsule_rect().width()
    h._peek = 1.0
    wide = h._capsule_rect().width()
    assert 0 < wide - narrow <= 10           # выдвигается, но немного
    assert h._glass() == 1.0
    h._fold = 1.0
    assert h._glass() == 0.0                 # развёрнутая капсула — обычная чёрная
