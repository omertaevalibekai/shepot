"""Плавающий «остров» внизу экрана: состояние диктовки и уровень звука.

Чёрная капсула вырастает из точки на пружине, пока идёт запись — слева лампа
и таймер, справа волна; при обработке и готовности сжимается под надпись.
Капсулу можно перетащить левой кнопкой (island_place.py), фокус она не берёт.

Брошенная к левому или правому краю, капсула прилипает и сворачивается в ушко
12×60: оно видно и между диктовками, а цветом полоски показывает состояние
(синяя — готов, оранжевая дышит голосом — запись, бегущий огонёк — обработка,
зелёная — готово). Наведи мышь — выезжает полная капсула; ошибка выезжает сама.
Пока остров никуда не перетаскивали, он и стоит ушком у правого края.
"""

from __future__ import annotations

import ctypes
import math
import time
from collections import deque

from PySide6.QtCore import Qt, QTimer, QRectF, QPoint, QPointF, Signal
from PySide6.QtGui import (
    QColor, QCursor, QFont, QFontMetricsF, QPainter, QPainterPath,
    QLinearGradient, QPen, QRadialGradient,
)
from PySide6.QtWidgets import QWidget

from . import soundwave
from .island_place import EAR_H, PLACE, Dragger, no_activate
from .i18n import t

BARS = 16
CAPSULE_H = 40.0
DOT_W = CAPSULE_H              # с этой ширины остров вырастает и в неё же уходит
MAX_W = 440.0
PAD = 14                       # поле под тень вокруг капсулы
WIDTH = int(MAX_W) + PAD * 2
HEIGHT = int(CAPSULE_H) + PAD * 2
BOTTOM_GAP = 28                # от нижнего края рабочей области (над панелью задач)

FRAME_MS = 16
SAMPLE_S = 0.045               # шаг истории уровня, как у прежнего индикатора
STIFFNESS, DAMPING = 380.0, 26.0   # чуть недодемпфированная пружина: лёгкий перелёт
FADE_IN_S, FADE_OUT_S = 0.09, 0.14

COLORS = {
    "listening": QColor(255, 159, 10),
    "processing": QColor(255, 255, 255),
    "done": QColor(48, 209, 88),
    "error": QColor(255, 69, 58),
}
LABELS = {
    "idle": "Шёпот готов",
    "processing": "Обрабатываю",
    "done": "Готово",
    "error": "Ошибка",
}
LISTENING_W = 250.0
REPLY_COLOR = QColor(165, 139, 255)   # как «ждёт ответа» в острове Claude Code
RECORDING = ("listening",)
IDLE_COLOR = QColor(76, 155, 255)
CLAUDE_COLORS = {                  # как в острове Claude Code
    "think": QColor(217, 119, 87),
    "wait": QColor(255, 196, 92),
    "ask": QColor(165, 139, 255),
    "done": QColor(48, 209, 88),
}
EAR_W = 12.0
EAR_R = 8.0
EAR_PEEK = 7.0                 # на столько ушко выдвигается из-за края под мышью
FOLD_STIFFNESS, FOLD_DAMPING = 300.0, 19.0   # недодемпфировано: капсула с отскоком «прилипает»
DOCK_EARLY_PX = 36.0           # ближе к краю — уже сворачиваемся, не дожидаясь конца броска
STICK_S = 0.55                 # сколько ушко «пружинит» по высоте после прилипания


def _animations_enabled() -> bool:
    """Системная настройка «Показывать анимацию в Windows» (SPI_GETCLIENTAREAANIMATION)."""
    try:
        value = ctypes.c_int(1)
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(value), 0)
        return bool(value.value)
    except Exception:
        return True


class Hud(QWidget):
    """Окно-остров: не забирает фокус; капсулу можно перетащить, мимо неё клики проходят."""

    earClicked = Signal()        # щёлкнули по ушку (не перетаскивая): рядом открыть список сессий

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.NoFocus)
        self.setMouseTracking(True)
        self.resize(WIDTH, HEIGHT)
        self.drag = Dragger(self, self._capsule_rect, self._place_center, dockable=True)
        self.keep_ear = True         # прилипший остров виден и между диктовками (выключен «hud» — нет)
        self._dock: str | None = None        # "left" | "right": остров ушком у края
        self._pending_dock: str | None = None
        self._fold = 1.0             # 1 — полная капсула, 0 — ушко
        self._fold_v = 0.0
        self._hover = False
        self._peek = 0.0             # 0..1: ушко выдвинуто под мышью
        self._slide = 0.0            # сдвиг капсулы к краю в момент прилипания, уходит в 0
        self._slide_v = 0.0
        self._stuck_at = 0.0         # когда прилипли — для «желе» по высоте
        self._claude: str | None = None   # точка Claude Code на ушке: think | wait | ask | done

        self._font = QFont("Segoe UI")
        self._font.setPointSizeF(10.5)
        self._font.setWeight(QFont.Medium)
        self._mono = QFont("Consolas")   # есть в любой Windows; поиск отсутствующего шрифта стоит ~0,3 с
        self._mono.setPointSizeF(10)
        self._mono.setWeight(QFont.DemiBold)
        self._hint_font = QFont("Segoe UI")
        self._hint_font.setPointSizeF(9.5)
        self._hint_font.setWeight(QFont.DemiBold)
        # подбор шрифта ленивый и случается на первой отрисовке — делаем его сейчас,
        # иначе первый кадр записи замирает
        for font in (self._font, self._mono, self._hint_font):
            QFontMetricsF(font).horizontalAdvance("0:00 Обрабатываю")

        self._state = "listening"
        self._message = ""
        self._hint = ""
        self._levels = deque([0.0] * BARS, maxlen=BARS)
        self._level = 0.0
        self._wave = soundwave.Wave("listening")   # поле точек справа в капсуле записи
        self._started = 0.0          # начало записи — для таймера
        self._shown_at = 0.0         # для проявления
        self._leaving_at = 0.0       # 0 — остров не уходит
        self._width = DOT_W
        self._velocity = 0.0
        self._last_tick = 0.0
        self._sample_acc = 0.0
        self._motion = _animations_enabled()

        self._anim = QTimer(self)
        self._anim.setTimerType(Qt.PreciseTimer)
        self._anim.setInterval(FRAME_MS)
        self._anim.timeout.connect(self._tick)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._leave)

    # ------------------------------------------------------------- состояние
    def show_state(self, state: str, message: str = "", hide_after: float = 0.0,
                   hint: str = "", from_width: float | None = None) -> None:
        """from_width — остров «принимает эстафету» у панели правки: начинает с её ширины."""
        now = time.monotonic()
        appearing = not self.isVisible() or self._leaving_at
        self._state = state
        self._message = message
        self._hint = hint
        self._leaving_at = 0.0
        if state == "listening":
            self._levels = deque([0.0] * BARS, maxlen=BARS)
            self._level = 0.0
            self._wave.reset()
            self._started = now
        self._hide_timer.stop()
        if appearing:
            self._width, self._velocity = (from_width or DOT_W), 0.0
            self._fold, self._fold_v = 0.0, 0.0
            self._shown_at = now - (FADE_IN_S if from_width else 0.0)
            if not self.drag.busy:
                self._reposition()
            self._motion = _animations_enabled()
        if not self.isVisible():
            self.show()
        if not self._anim.isActive():
            self._last_tick = now
            self._anim.start()
        if hide_after > 0:
            self._hide_timer.start(int(hide_after * 1000))
        self.update()

    @property
    def active(self) -> bool:
        """Идёт диктовка или показан итог; ушко в покое не в счёт."""
        return self.isVisible() and not self._leaving_at and self._state != "idle"

    @property
    def docked(self) -> bool:
        """Остров стоит ушком у края и виден."""
        return self._dock is not None and self.isVisible() and not self._leaving_at

    @property
    def peeking(self) -> bool:
        """Мышь на ушке: рядом можно показать список сессий Claude Code."""
        return self.docked and self._hover

    def set_claude_signal(self, signal: str | None) -> None:
        if signal != self._claude:
            self._claude = signal
            self._wake()

    def rest(self) -> None:
        """Показать ушко в покое, если остров прилип к краю; иначе спрятать покой."""
        docked = PLACE.dock() is not None
        if self.active or self.drag.busy:
            return
        if docked and self.keep_ear:
            self.show_state("idle")
        elif self.isVisible() and self._state == "idle":
            self._finish_hide()

    def follow_place(self) -> None:
        """Место сменили снаружи (перетащили остров Claude Code): встать туда же."""
        if self.drag.busy:
            return
        if self.isVisible() and not self._leaving_at:
            self._pending_dock = None
            self._reposition()
            if self._state == "idle" and not self._dock:
                self._finish_hide()
                return
            self._fold = self._fold if self._dock else 1.0
            self._wake()
        self.rest()

    def capsule_anchor(self) -> QPoint:
        """Середина нижнего края капсулы на экране — сюда же встаёт панель правки.

        У ушка — точка внутри экрана (PLACE.center), чтобы панели не уходили за край."""
        if PLACE.dock() is not None and not self.drag.busy:
            center = PLACE.center()
            return QPoint(int(round(center.x())), int(round(center.y() + CAPSULE_H / 2)))
        if not self.isVisible():
            self._reposition()
        return QPoint(self.x() + WIDTH // 2, self.y() + PAD + int(CAPSULE_H))

    def hand_over(self) -> float:
        """Спрятаться мгновенно, отдав место панели; вернуть текущую ширину капсулы."""
        width = max(DOT_W, self._width) if self.isVisible() else DOT_W
        self._hide_timer.stop()
        self._finish_hide()
        return width

    def set_level(self, level: float) -> None:
        self._level = max(0.0, min(1.0, float(level)))

    def hide_now(self, completely: bool = False) -> None:
        """Убрать остров: он сжимается в точку и гаснет; прилипший — уходит в ушко."""
        self._hide_timer.stop()
        if completely:
            self.keep_ear = False
        if self.isVisible():
            self._leave()

    # ------------------------------------------------------------ внутреннее
    def _leave(self) -> None:
        if self.drag.dragging:
            self._hide_timer.start(400)            # держат в руке — уберём, когда отпустят
            return
        if (self._dock or self._pending_dock) and self.keep_ear:
            self._state, self._message, self._hint = "idle", "", ""   # не исчезаем: обратно в ушко
            self._wake()
            return
        if not self._motion:
            self._finish_hide()
            return
        if not self._leaving_at:
            self._leaving_at = time.monotonic()

    def _finish_hide(self) -> None:
        self._anim.stop()
        self._leaving_at = 0.0
        self.hide()

    def _wake(self) -> None:
        if not self._anim.isActive():
            self._last_tick = time.monotonic()
            self._anim.start()
        self.update()

    def _target_fold(self) -> float:
        if not self._dock or self._leaving_at:
            return 1.0 if not self._dock else 0.0
        # у края видно только ушко: капсула выезжает, лишь пока его тянут, и при ошибке
        if self.drag.dragging or self._state == "error":
            return 1.0
        return 0.0

    def _target_width(self) -> float:
        if self._leaving_at:
            return DOT_W
        if self._state == "idle" and not self._dock:
            return DOT_W
        if self._state in RECORDING:
            if self._message:                          # «→ сессия»: ответ Claude Code голосом
                text = QFontMetricsF(self._font).horizontalAdvance(self._message)
                return min(MAX_W, LISTENING_W + text + 16.0)
            return LISTENING_W
        width = QFontMetricsF(self._font).horizontalAdvance(self._label()) + 62.0
        if self._hint:
            width += QFontMetricsF(self._hint_font).horizontalAdvance(self._hint) + 10.0
        return min(MAX_W, max(150.0, width))

    def _label(self) -> str:
        return self._message or t(LABELS.get(self._state, ""))

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.05, max(0.0, now - self._last_tick))
        self._last_tick = now

        self.drag.tick(dt)
        if self._pending_dock and (not self.drag.busy or self._near_edge()):
            self._stick()
        if self._dock:
            self._hover = self._hovered()
        fold_target = self._target_fold()
        if self._motion:
            accel = FOLD_STIFFNESS * (fold_target - self._fold) - FOLD_DAMPING * self._fold_v
            self._fold_v += accel * dt
            self._fold = max(-0.05, min(1.1, self._fold + self._fold_v * dt))
        else:
            self._fold, self._fold_v = fold_target, 0.0
        peek_target = 1.0 if (self._dock and self._hover and not self.drag.busy) else 0.0
        if self._motion:
            self._peek += (peek_target - self._peek) * min(1.0, dt * 14.0)
            accel = STIFFNESS * (0.0 - self._slide) - DAMPING * self._slide_v
            self._slide_v += accel * dt
            self._slide += self._slide_v * dt
        else:
            self._peek, self._slide, self._slide_v = peek_target, 0.0, 0.0
        target = self._target_width()
        if self._motion:
            accel = STIFFNESS * (target - self._width) - DAMPING * self._velocity
            self._velocity += accel * dt
            self._width += self._velocity * dt
        else:
            self._width, self._velocity = target, 0.0

        if self._state in RECORDING and not self._leaving_at:
            self._wave.tick(dt, self._level)
            self._sample_acc += dt
            while self._sample_acc >= SAMPLE_S:
                self._sample_acc -= SAMPLE_S
                self._levels.append(self._level)

        if self._leaving_at and now - self._leaving_at >= FADE_OUT_S:
            self._finish_hide()
            return
        if (self._state == "idle" and not self._dock and not self._pending_dock
                and not self.drag.busy and not self._leaving_at):
            self._leave()                          # унесли ушко от края — покой больше не показываем
        self.update()
        settled = (abs(self._fold - fold_target) < 0.01 and abs(self._fold_v) < 0.05
                   and abs(self._width - target) < 0.5 and abs(self._velocity) < 1.0
                   and abs(self._peek - peek_target) < 0.01 and abs(self._slide) < 0.5
                   and now - self._stuck_at > STICK_S)
        if self._state == "idle" and self._dock and settled and not self._hover and not self.drag.busy:
            self._anim.stop()                      # ушко в покое кадров не тратит; разбудит наведение

    def _near_edge(self) -> bool:
        """Бросок почти долетел до края: можно сворачиваться, не дожидаясь остановки."""
        target, pos = self.drag._target, self.drag._pos
        if self.drag.dragging or target is None or pos is None:
            return False
        return abs(target.x() - pos.x()) < DOCK_EARLY_PX and abs(target.y() - pos.y()) < DOCK_EARLY_PX

    def _stick(self) -> None:
        """Прилипнуть к краю: окно встаёт к краю, а капсула доезжает до него сама, сжимаясь в ушко."""
        before = self.mapToGlobal(self._capsule_rect().center().toPoint()).x()
        self.drag._target = None
        self._dock, self._pending_dock = self._pending_dock, None
        self._reposition()
        after = self.mapToGlobal(self._capsule_rect().center().toPoint()).x()
        self._slide, self._slide_v = float(before - after), 0.0
        self._stuck_at = time.monotonic()

    def _hovered(self) -> bool:
        local = QPointF(self.mapFromGlobal(QCursor.pos()))
        return self._capsule_rect().adjusted(-6, -6, 6, 6).contains(local)

    def _reposition(self) -> None:
        docked = PLACE.dock()
        self._dock = docked[0] if docked else None
        if docked:
            edge, y, area = docked
            x = area.x() if edge == "left" else area.x() + area.width() - WIDTH
            self.move(int(x), int(round(y - HEIGHT / 2)))
        else:
            self._place_center(PLACE.center())

    def _undock(self) -> None:
        """Ушко потянули от края: снова обычная капсула под курсором."""
        if not self._dock:
            return
        self._dock = None
        self._fold, self._fold_v = 1.0, 0.0
        self._wake()

    def _place_center(self, center: QPointF) -> None:
        self.move(int(round(center.x() - WIDTH / 2)), int(round(center.y() - CAPSULE_H / 2 - PAD)))

    def _capsule_rect(self) -> QRectF:
        """Видимая часть капсулы (у ушка — без ушедшего за край скругления)."""
        width = max(DOT_W, min(MAX_W, self._width))
        if not self._dock:
            return QRectF((WIDTH - width) / 2, PAD, width, CAPSULE_H)
        f = max(0.0, min(1.0, self._fold))
        ear_w = EAR_W + EAR_PEEK * self._peek
        w = ear_w + (width - ear_w) * f
        h = EAR_H + (CAPSULE_H - EAR_H) * f
        since = time.monotonic() - self._stuck_at
        if self._motion and since < STICK_S:
            # «желе»: прилипшее ушко пару раз качнётся по высоте и успокоится
            h *= 1.0 + 0.12 * math.exp(-since * 7.0) * math.cos(since * 26.0)
        x = 0.0 if self._dock == "left" else WIDTH - w
        x = max(0.0, min(WIDTH - w, x + self._slide))
        return QRectF(x, (HEIGHT - h) / 2, w, h)

    def _shape_rect(self, rect: QRectF) -> tuple[QRectF, float]:
        """Контур для рисования: у ушка скругление со стороны края уходит за экран."""
        if not self._dock:
            return rect, CAPSULE_H / 2
        f = max(0.0, min(1.0, self._fold))
        radius = EAR_R + (CAPSULE_H / 2 - EAR_R) * f
        if self._dock == "left":
            return rect.adjusted(-radius, 0, 0, 0), radius
        return rect.adjusted(0, 0, radius, 0), radius

    # ------------------------------------------------------------ мышь
    def showEvent(self, event) -> None:
        super().showEvent(event)
        no_activate(self)

    def mousePressEvent(self, event) -> None:
        self.drag.press(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dock and not self._anim.isActive():
            self._wake()
        self.drag.move(event)
        if self.drag.dragging and self._dock:
            self._undock()
            self._place_center(self.drag._pos)

    def mouseReleaseEvent(self, event) -> None:
        if self.drag.release(event):
            self._pending_dock = self.drag.edge
            self._wake()
        elif (self._dock and event.button() == Qt.LeftButton
              and self._capsule_rect().contains(event.position())):
            self.earClicked.emit()

    def mouseDoubleClickEvent(self, event) -> None:
        if self.drag.double_click(event):
            self._dock = self._pending_dock = None
            self._fold, self._fold_v = 1.0, 0.0
            self._wake()

    def enterEvent(self, event) -> None:
        if self._dock:
            self._wake()
        super().enterEvent(event)

    def _opacity(self, now: float) -> float:
        if not self._motion:
            return 1.0
        if self._leaving_at:
            return max(0.0, 1.0 - (now - self._leaving_at) / FADE_OUT_S)
        return min(1.0, (now - self._shown_at) / FADE_IN_S)

    # -------------------------------------------------------------- отрисовка
    def paintEvent(self, _event) -> None:
        now = time.monotonic()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setOpacity(self._opacity(now))

        rect = self._capsule_rect()
        shape, radius = self._shape_rect(rect)
        width = rect.width()

        # мягкая тень: несколько расширяющихся контуров с малой прозрачностью;
        # в руке — тень глубже, остров «приподнят»
        glass = self._glass()
        painter.setPen(Qt.NoPen)
        for step in range(9 if self.drag.dragging else 6, 0, -1):
            shadow = QPainterPath()
            shadow.addRoundedRect(shape.adjusted(-step, -step + 3, step, step + 3),
                                  radius + step, radius + step)
            painter.fillPath(shadow, QColor(0, 0, 0, int(9 * (1.0 - 0.55 * glass))))

        capsule = QPainterPath()
        capsule.addRoundedRect(shape, radius, radius)
        if glass > 0.0:
            self._paint_glass(painter, capsule, shape, glass)
        else:
            painter.fillPath(capsule, QColor(0, 0, 0))
            painter.setPen(QPen(QColor(255, 255, 255, 22), 1))
            painter.drawPath(capsule)

        if self._dock and self._fold < 0.5:
            painter.save()
            painter.setOpacity(painter.opacity() * (1.0 - max(0.0, self._fold) * 2))
            painter.setClipPath(capsule)
            self._draw_ear(painter, rect, now)
            painter.restore()
            if self._fold < 0.3:
                return

        # содержимое проявляется, когда капсула почти доросла
        target = self._target_width()
        if self._leaving_at or target <= DOT_W:
            return
        content = (width - 60.0) / max(1.0, target - 60.0)
        if content < 0.3:
            return
        painter.setOpacity(painter.opacity() * min(1.0, content))
        painter.setClipPath(capsule)

        if self._state in RECORDING:
            self._draw_listening(painter, rect, now)
        else:
            self._draw_status(painter, rect, now)

    def _draw_listening(self, painter: QPainter, rect: QRectF, now: float) -> None:
        accent = COLORS[self._state]
        lamp = QPointF(rect.left() + 21, rect.center().y())

        glow = QRadialGradient(lamp, 11)
        glow.setColorAt(0, QColor(accent.red(), accent.green(), accent.blue(), 140))
        glow.setColorAt(1, QColor(accent.red(), accent.green(), accent.blue(), 0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(lamp, 11, 11)
        painter.setBrush(accent)
        painter.drawEllipse(lamp, 4.4, 4.4)

        seconds = int(now - self._started)
        painter.setFont(self._mono)
        painter.setPen(accent)
        painter.drawText(QRectF(rect.left() + 34, rect.top(), 60, rect.height()),
                         Qt.AlignVCenter | Qt.AlignLeft, f"{seconds // 60}:{seconds % 60:02d}")

        if self._message:
            room = rect.width() - (LISTENING_W - 10)
            painter.setFont(self._font)
            painter.setPen(REPLY_COLOR)
            text = QFontMetricsF(self._font).elidedText(self._message, Qt.ElideRight, room)
            painter.drawText(QRectF(rect.left() + 82, rect.top(), room, rect.height()),
                             Qt.AlignVCenter | Qt.AlignLeft, text)

        field = QRectF(rect.right() - 16 - 88, rect.center().y() - 14, 88, 28)
        soundwave.draw_dots(painter, field, self._wave, QColor(255, 255, 255), size=3.0, gap=2.3)

    def _draw_status(self, painter: QPainter, rect: QRectF, now: float) -> None:
        color = COLORS.get(self._state, COLORS["processing"])
        mark = QPointF(rect.left() + 23, rect.center().y())
        pen = QPen(color, 2.2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)

        if self._state == "idle":
            painter.setPen(Qt.NoPen)
            painter.setBrush(IDLE_COLOR)
            painter.drawEllipse(mark, 4.4, 4.4)
        elif self._state == "processing":
            start = (now * 2400) % 5760 if self._motion else 0   # 1/16 градуса
            painter.drawArc(QRectF(mark.x() - 7, mark.y() - 7, 14, 14), -int(start), -4000)
        elif self._state == "done":
            path = QPainterPath(QPointF(mark.x() - 5.5, mark.y()))
            path.lineTo(mark.x() - 1.6, mark.y() + 3.9)
            path.lineTo(mark.x() + 5.5, mark.y() - 3.9)
            painter.drawPath(path)
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(mark, 8, 8)
            painter.setPen(_bang_pen())
            painter.drawLine(QPointF(mark.x(), mark.y() - 3.8), QPointF(mark.x(), mark.y() + 0.6))
            painter.drawPoint(QPointF(mark.x(), mark.y() + 3.6))

        painter.setFont(self._font)
        painter.setPen(QColor(255, 255, 255))
        text_rect = QRectF(rect.left() + 40, rect.top(), rect.width() - 54, rect.height())
        metrics = QFontMetricsF(self._font)
        label = metrics.elidedText(" ".join(self._label().split()), Qt.ElideRight, text_rect.width())
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, label)
        if self._hint:
            painter.setFont(self._hint_font)
            painter.setPen(QColor(255, 255, 255, 128))
            hint_rect = text_rect.adjusted(metrics.horizontalAdvance(label) + 10, 0, 0, 0)
            painter.drawText(hint_rect, Qt.AlignVCenter | Qt.AlignLeft, self._hint)


    def _glass(self) -> float:
        """Насколько остров сейчас стеклянный: ушко — целиком, развёрнутая капсула — нет."""
        if not self._dock:
            return 0.0
        return max(0.0, min(1.0, 1.0 - self._fold * 1.6))

    def _paint_glass(self, painter: QPainter, path: QPainterPath, shape: QRectF, glass: float) -> None:
        """Жидкое стекло: полупрозрачная тёмная толща, блик сверху, светлый ободок и отсвет у кромки."""
        painter.save()
        painter.fillPath(path, QColor(16, 16, 22, int(255 - (255 - 120) * glass)))
        painter.setClipPath(path)

        sheen = QLinearGradient(shape.topLeft(), shape.bottomLeft())
        sheen.setColorAt(0.0, QColor(255, 255, 255, int(85 * glass)))
        sheen.setColorAt(0.38, QColor(255, 255, 255, int(16 * glass)))
        sheen.setColorAt(0.62, QColor(255, 255, 255, 0))
        sheen.setColorAt(1.0, QColor(255, 255, 255, int(26 * glass)))   # отражённый свет снизу
        painter.fillPath(path, sheen)

        # отсвет вдоль кромки, обращённой к экрану: стекло преломляет свет по краю
        inner = shape.left() if self._dock == "right" else shape.right()
        side = QLinearGradient(QPointF(inner, 0), QPointF(inner + (5 if self._dock == "right" else -5), 0))
        side.setColorAt(0.0, QColor(255, 255, 255, int(70 * glass)))
        side.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillPath(path, side)
        painter.restore()

        rim = QLinearGradient(shape.topLeft(), shape.bottomLeft())
        rim.setColorAt(0.0, QColor(255, 255, 255, int(22 + 110 * glass)))
        rim.setColorAt(0.5, QColor(255, 255, 255, int(22 + 30 * glass)))
        rim.setColorAt(1.0, QColor(255, 255, 255, int(22 + 70 * glass)))
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(path)

    def _draw_ear(self, painter: QPainter, rect: QRectF, now: float) -> None:
        """Полоска в ушке: цвет и движение — состояние диктовки."""
        cx, cy = rect.center().x(), rect.center().y()
        painter.setPen(Qt.NoPen)
        state = self._state
        if state == "listening":
            accent = COLORS["listening"]
            level = max(self._levels[-1] if self._levels else 0.0, self._level * 0.6)
            height = 12.0 + level * 34.0
            glow = QRadialGradient(QPointF(cx, cy), 16)
            glow.setColorAt(0, QColor(accent.red(), accent.green(), accent.blue(), 110))
            glow.setColorAt(1, QColor(accent.red(), accent.green(), accent.blue(), 0))
            painter.setBrush(glow)
            painter.drawEllipse(QPointF(cx, cy), 16, 16)
            painter.setBrush(accent)
            painter.drawRoundedRect(QRectF(cx - 1.8, cy - height / 2, 3.6, height), 1.8, 1.8)
        elif state == "processing":
            offset = math.sin(now * 5.0) * 15.0 if self._motion else 0.0
            painter.setBrush(QColor(IDLE_COLOR.red(), IDLE_COLOR.green(), IDLE_COLOR.blue(), 60))
            painter.drawRoundedRect(QRectF(cx - 1.5, cy - 22, 3, 44), 1.5, 1.5)
            painter.setBrush(IDLE_COLOR)
            painter.drawRoundedRect(QRectF(cx - 2, cy + offset - 6, 4, 12), 2, 2)
        else:
            color = {"done": COLORS["done"], "error": COLORS["error"]}.get(state, IDLE_COLOR)
            height = 22.0 if state == "idle" else 36.0
            painter.setBrush(QColor(color.red(), color.green(), color.blue(), 170 if state == "idle" else 255))
            painter.drawRoundedRect(QRectF(cx - 1.5, cy - height / 2, 3, height), 1.5, 1.5)
        if self._claude and state == "idle":
            color = CLAUDE_COLORS.get(self._claude)
            if color is not None:
                painter.setBrush(color)
                painter.drawEllipse(QPointF(cx, rect.top() + 9), 2.8, 2.8)


def _bang_pen() -> QPen:
    pen = QPen(QColor(0, 0, 0), 2.2)
    pen.setCapStyle(Qt.RoundCap)
    return pen
