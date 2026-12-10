"""Переключатель не уезжает при щелчке, окно настроек не мелькает пустыми окнами."""

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QWidget

from shepot import ios, soundwave

app = QApplication.instance() or QApplication([])


def _wait(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def test_switch_stays_in_place_when_toggled():
    host = QWidget()
    row = QHBoxLayout(host)
    row.addWidget(QLabel("подпись"), 1)
    switch = ios.Switch(False)
    row.addWidget(switch)
    host.resize(400, 60)
    host.show()
    _wait(50)
    before = switch.pos()
    switch.toggle()
    _wait(400)
    assert switch.pos() == before
    host.close()


def test_hidden_label_without_parent_is_not_a_window():
    lab = ios.label("текст")
    ios.set_shown(lab, True)
    assert not lab.isVisible()          # без родителя — не отдельное окно
    ios.set_shown(lab, False)
    assert lab.isHidden()


def test_wave_follows_level_with_fast_attack_slow_release():
    wave = soundwave.Wave()
    wave.reset()
    for _ in range(10):
        wave.tick(0.016, 1.0)
    up = wave.energy
    assert up > 0.9
    for _ in range(10):
        wave.tick(0.016, 0.0)
    assert 0.3 < wave.energy < up        # спадает плавно, не обрывается
    columns, rows = soundwave.grid(__import__("PySide6.QtCore").QtCore.QRectF(0, 0, 80, 26), 2.6, 2.2)
    assert rows % 2 == 1 and columns > 10
