"""Ушко у края: остров диктовки прилипает к краю экрана и не исчезает между диктовками."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication

from shepot import island_place
from shepot.island_place import PLACE


class FakeCfg:
    def __init__(self):
        self.data = {"island_place": {}, "island_screen": ""}
        self.saves = 0

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def save(self):
        self.saves += 1
        return True


@pytest.fixture
def cfg():
    QApplication.instance() or QApplication([])
    fake = FakeCfg()
    PLACE.bind(fake)
    yield fake
    PLACE.bind(None)


def area():
    return PLACE.screen().availableGeometry()


def test_edge_near_detects_right_left_and_middle(cfg):
    a = area()
    y = a.y() + a.height() / 2
    assert PLACE.edge_near(QPointF(a.x() + a.width() - 30, y), QPointF(), 20) == "right"
    assert PLACE.edge_near(QPointF(a.x() + 30, y), QPointF(), 20) == "left"
    assert PLACE.edge_near(QPointF(a.x() + a.width() / 2, y), QPointF(), 20) is None
    # бросок влево из середины долетает до края
    assert PLACE.edge_near(QPointF(a.x() + a.width() / 2, y), QPointF(-4000, 0), 20) == "left"


def test_dock_is_saved_with_screen_and_panels_stay_inside(cfg):
    a = area()
    target = PLACE.dock_target("right", QPointF(a.x() + a.width() - 10, a.y() + 150), 20)
    assert target.x() == a.x() + a.width() - 20
    PLACE.save_dock("right", target)
    assert cfg.data["island_screen"] == PLACE.screen().name()
    edge, y, _ = PLACE.dock()
    assert edge == "right" and abs(y - (a.y() + 150)) < 1
    center = PLACE.center()
    assert center.x() + island_place.PANEL_HALF_W <= a.x() + a.width()


def test_free_drop_stays_where_released(cfg):
    a = area()
    bottom = PLACE.default_center(a)
    drop = QPointF(bottom.x() + 80, bottom.y() - 60)       # раньше магнит 110 px утаскивал вниз по центру
    assert PLACE.resolve(drop, QPointF()) == PLACE.clamp(drop, a)
    PLACE.save(drop)
    assert PLACE.dock() is None
    assert (PLACE.center() - drop).manhattanLength() < 2


def _hud(monkeypatch):
    from shepot import hud as hud_module
    monkeypatch.setattr(hud_module, "_animations_enabled", lambda: False)   # без пружин: кадр = итог
    hud = hud_module.Hud()
    hud._motion = False
    return hud


def test_docked_hud_rests_as_ear_between_dictations(cfg, monkeypatch):
    a = area()
    PLACE.save_dock("right", QPointF(a.x() + a.width() - 20, a.y() + 200))
    hud = _hud(monkeypatch)
    hud.rest()
    assert hud.isVisible() and hud._state == "idle" and not hud.active
    hud._tick()
    assert hud._capsule_rect().width() == pytest.approx(12.0)
    assert hud.x() + hud.width() == a.x() + a.width()          # вплотную к правому краю

    hud.show_state("done", "Вставлено", hide_after=1.0)
    assert hud.active
    hud._leave()                                               # таймер hide_after
    assert hud.isVisible() and hud._state == "idle" and not hud.active

    anchor = hud.capsule_anchor()
    assert anchor.x() < a.x() + a.width() - 200                # панель правки встанет внутрь экрана

    hud.show_state("error", "Нет сети", hide_after=5.0)
    hud._tick()
    assert hud._capsule_rect().width() > 100                   # ошибка выезжает сама
    hud.hide_now(completely=True)
    hud._finish_hide()


def test_default_place_is_ear_on_the_right(cfg, monkeypatch):
    a = area()
    edge, y, _ = PLACE.dock()
    assert edge == "right" and abs(y - (a.y() + a.height() / 2)) < 1
    hud = _hud(monkeypatch)
    hud.rest()
    assert hud.isVisible() and hud._dock == "right"
    hud._finish_hide()


def test_double_click_reset_goes_bottom_centre_not_ear(cfg):
    point = PLACE.reset(PLACE.screen())
    assert PLACE.dock() is None
    assert (PLACE.center() - point).manhattanLength() < 2


def test_free_hud_still_hides_after_dictation(cfg, monkeypatch):
    PLACE.save(PLACE.default_center(area()))
    hud = _hud(monkeypatch)
    hud.rest()
    assert not hud.isVisible()
    hud.show_state("done", "Готово", hide_after=1.0)
    hud._leave()
    assert not hud.isVisible() or hud._leaving_at


def test_claude_signal_shows_on_ear_and_wakes(cfg, monkeypatch):
    hud = _hud(monkeypatch)
    hud.rest()
    assert hud.docked and not hud.peeking
    hud._anim.stop()
    hud.set_claude_signal("think")
    assert hud._claude == "think" and hud._anim.isActive()
    hud._finish_hide()
    assert not hud.docked


def test_drag_along_edge_stays_docked(cfg):
    a = area()
    y = a.y() + a.height() / 3
    # отпустили в 65 px от края (так было у пользователя) — всё ещё ушко
    assert PLACE.edge_near(QPointF(a.x() + a.width() - 65 - 20, y), QPointF(), 20) == "right"


def test_pressed_into_corner_docks(cfg):
    a = area()
    bottom = a.y() + a.height() - 28 + 10 - 20
    # как у пользователя: вжали в правый нижний угол, но в ~200 px от края
    assert PLACE.edge_near(QPointF(a.x() + a.width() * 0.9, bottom), QPointF(), 20) == "right"
    assert PLACE.edge_near(QPointF(a.x() + a.width() * 0.1, a.y() + 34), QPointF(), 20) == "left"
    # низ по центру — не угол
    assert PLACE.edge_near(QPointF(a.x() + a.width() / 2, bottom), QPointF(), 20) is None
    # бросок в угол
    assert PLACE.edge_near(QPointF(a.x() + a.width() * 0.7, a.y() + a.height() / 2),
                           QPointF(1500, 2500), 20) == "right"


def test_claude_drag_moves_dictation_ear(cfg, monkeypatch):
    a = area()
    hud = _hud(monkeypatch)
    hud.rest()
    assert hud.docked
    PLACE.save(PLACE.default_center(a))          # остров Claude утащили в середину
    hud.follow_place()
    assert not hud.isVisible() or hud._leaving_at
    PLACE.save_dock("left", QPointF(a.x() + 20, a.y() + 300))
    hud.follow_place()
    assert hud.docked and hud._dock == "left" and hud.x() == a.x()
    hud._finish_hide()
