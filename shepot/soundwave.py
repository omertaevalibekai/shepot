"""Волна голоса точками: поле точек, которое голос зажигает от середины.

Перенос варианта `dots` компонента Soundwave (panel-soundwave) на QPainter.
Сам микрофон модуль не слушает: ему дают уровень 0..1, а без уровня он
крутит своё движение для состояния (listening, speaking, thinking, idle),
поэтому превью в настройках выглядит как настоящая запись.

Уровень сглаживается с быстрой атакой и медленным спадом: волна подскакивает
на слоге и плавно опадает, а не дрожит на каждом отсчёте.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen

ATTACK = 16.0
RELEASE = 5.0
FLOOR = 0.04            # совсем плоская волна выглядит сломанной, а не тихой
EDGE_ALPHA = 0.45       # точка, до которой уровень дотянулся частично
TRACK_ALPHA = 0.14      # незажжённые точки — тихий фон под волной


def _clamp01(value: float) -> float:
    return 0.0 if value < 0 else 1.0 if value > 1 else value


def _hash(a: float, b: float) -> float:
    """Детерминированный «шум» в [0, 1): у каждого столбца свой темп и фаза."""
    h = math.sin(a * 12.9898 + b * 78.233) * 43758.5453
    return h - math.floor(h)


def idle_energy(state: str, t: float) -> float:
    """Движение без уровня: несколько синусов с несвязанными темпами, без ровного такта."""
    if state == "listening":
        return _clamp01(0.34 + 0.22 * math.sin(t * 2.3) + 0.16 * math.sin(t * 3.9 + 1.3)
                        + 0.1 * math.sin(t * 7.1 + 0.6))
    if state == "speaking":
        return _clamp01(0.46 + 0.27 * math.sin(t * 3.1) + 0.18 * math.sin(t * 5.7 + 0.8)
                        + 0.09 * math.sin(t * 9.3))
    if state == "thinking":
        return _clamp01(0.18 + 0.1 * math.sin(t * 1.6) + 0.05 * math.sin(t * 2.9 + 2.1))
    return _clamp01(0.07 + 0.05 * math.sin(t * 1.1))


class Wave:
    """Часы и сглаженный уровень одной волны."""

    def __init__(self, state: str = "listening") -> None:
        self.state = state
        self.clock = 0.0
        self.energy = 0.42

    def reset(self) -> None:
        self.clock = 0.0
        self.energy = FLOOR

    def tick(self, dt: float, level: float | None = None, speed: float = 1.0) -> None:
        dt = min(max(dt, 0.0), 0.048)          # долгую паузу не отыгрываем рывком
        self.clock += dt * speed
        target = idle_energy(self.state, self.clock) if level is None else _clamp01(level)
        rate = ATTACK if target > self.energy else RELEASE
        self.energy += (target - self.energy) * min(1.0, dt * rate)

    def column(self, i: int, count: int) -> float:
        """Высота столбца 0..1: середина ведёт, медленная волна идёт вдоль поля."""
        rate = 2.1 + _hash(i, 1.3) * 2.9
        phase = _hash(i, 4.7) * math.pi * 2
        wobble = 0.5 + 0.5 * math.sin(self.clock * rate + phase)
        centre = math.sin(math.pi * (i + 0.5) / count) if count > 1 else 1.0
        swell = 0.7 + 0.3 * math.sin((i / count) * 7 - self.clock * 1.3)
        raw = _clamp01(self.energy * 1.8 * (0.3 + 0.7 * wobble) * (0.35 + 0.65 * centre) * swell)
        raw = max(FLOOR, raw)
        # у поля точек мало ступеней: уровень поднят кривой, середина снова ведёт
        return raw ** 0.6 * (0.3 + 0.7 * centre ** 0.7)


def grid(rect: QRectF, size: float, gap: float) -> tuple[int, int]:
    """Сколько столбцов и (нечётно) рядов точек помещается в rect."""
    pitch = size + gap
    columns = max(1, int((rect.width() + gap) // pitch))
    rows = max(3, int((rect.height() + gap) // pitch))
    if rows % 2 == 0:
        rows -= 1
    return columns, rows


def draw_dots(painter: QPainter, rect: QRectF, wave: Wave, color: QColor,
              size: float = 3.0, gap: float = 2.4, track: QColor | None = None) -> None:
    """Рисует поле точек в rect: зажжённые — цветом, край — полупрозрачно, остальные — фоном."""
    columns, rows = grid(rect, size, gap)
    pitch = size + gap
    left = rect.left() + (rect.width() - (columns * pitch - gap)) / 2 + size / 2
    top = rect.top() + (rect.height() - (rows * pitch - gap)) / 2 + size / 2
    half = (rows - 1) / 2
    lit: list[QPointF] = []
    edge: list[QPointF] = []
    rest: list[QPointF] = []
    for c in range(columns):
        reach = wave.column(c, columns) * half
        full = int(reach)
        partial = reach - full > 0.35
        x = left + c * pitch
        for r in range(rows):
            out = abs(r - half)
            point = QPointF(x, top + r * pitch)
            if out <= full:
                lit.append(point)
            elif out == full + 1 and partial:
                edge.append(point)
            else:
                rest.append(point)

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    pen = QPen(color, size)
    pen.setCapStyle(Qt.RoundCap)
    for points, alpha in ((rest, None), (edge, EDGE_ALPHA), (lit, 1.0)):
        if not points:
            continue
        if alpha is None:
            c = QColor(track) if track is not None else QColor(color)
            if track is None:
                c.setAlphaF(color.alphaF() * TRACK_ALPHA)
        else:
            c = QColor(color)
            c.setAlphaF(color.alphaF() * alpha)
        pen.setColor(c)
        painter.setPen(pen)
        painter.drawPoints(points)
    painter.restore()
