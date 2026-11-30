import math
from PySide6.QtWidgets import QWidget, QApplication
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, Qt
from PySide6.QtCore import QPoint, QPointF, QEvent, QTimer
from QtGUI.Port import PortWidget

LED_ACTIVE = "#00ff00"  # Bright green traffic LED
ACCENT_WAN = "#d97706"  # Amber / orange WAN stripe
CABLE_STANDBY = "#38bdf8"  # Cyan connected-but-disabled wire

# --- Rope Physics Constants ---
NUM_NODES = 22
GRAVITY = 0.55
DAMPING = 0.985
SLACK_FACTOR = 1.14
CONSTRAINT_ITERS = 6
MAX_VELOCITY = 22.0

REPULSION_RADIUS = 75.0
REPULSION_FORCE = 4.5

class RopeSimulation:
    """
    Verlet-integrated chain of particles representing a physical patch cable.
    """
    def __init__(self, p1: QPointF, p2: QPointF):
        self.nodes: list[QPointF] = []
        self.old_nodes: list[QPointF] = []
        self.segment_len = 10.0
        self.reset(p1, p2)

    def reset(self, p1: QPointF, p2: QPointF):
        dist = math.hypot(p2.x() - p1.x(), p2.y() - p1.y())
        total_len = max(60.0, dist * SLACK_FACTOR)
        self.segment_len = total_len / (NUM_NODES - 1)

        self.nodes.clear()
        self.old_nodes.clear()
        for i in range(NUM_NODES):
            t = i / (NUM_NODES - 1)
            # Initial parabolic sag so cables don't snap violently on creation
            sag = math.sin(t * math.pi) * (total_len * 0.18)
            pt = QPointF(
                p1.x() + (p2.x() - p1.x()) * t,
                p1.y() + (p2.y() - p1.y()) * t + sag
            )
            self.nodes.append(pt)
            self.old_nodes.append(QPointF(pt))

    def step(self, p1: QPointF, p2: QPointF, hover_pos: QPoint | None):
        # Update segment length smoothly if window resizes
        dist = math.hypot(p2.x() - p1.x(), p2.y() - p1.y())
        target_seg = max(60.0, dist * SLACK_FACTOR) / (NUM_NODES - 1)
        self.segment_len += (target_seg - self.segment_len) * 0.15

        # 1. Verlet integration + gravity + cursor repulsion on interior nodes
        for i in range(1, NUM_NODES - 1):
            curr = self.nodes[i]
            old = self.old_nodes[i]

            vx = max(-MAX_VELOCITY, min(MAX_VELOCITY, (curr.x() - old.x()) * DAMPING))
            vy = max(-MAX_VELOCITY, min(MAX_VELOCITY, (curr.y() - old.y()) * DAMPING + GRAVITY))

            nx = curr.x() + vx
            ny = curr.y() + vy

            if hover_pos is not None:
                dx = nx - hover_pos.x()
                dy = ny - hover_pos.y()
                d = math.hypot(dx, dy)
                if 0.001 < d < REPULSION_RADIUS:
                    falloff = 1.0 - (d / REPULSION_RADIUS)
                    nx += (dx / d) * REPULSION_FORCE * falloff
                    ny += (dy / d) * REPULSION_FORCE * falloff

            self.old_nodes[i] = QPointF(curr)
            self.nodes[i] = QPointF(nx, ny)

        # 2. Enforce fixed endpoints and distance constraints
        for _ in range(CONSTRAINT_ITERS):
            self.nodes[0] = QPointF(p1)
            self.nodes[-1] = QPointF(p2)

            for i in range(NUM_NODES - 1):
                a = self.nodes[i]
                b = self.nodes[i + 1]
                dx = b.x() - a.x()
                dy = b.y() - a.y()
                d = math.hypot(dx, dy)
                if d < 0.0001:
                    continue

                diff = (self.segment_len - d) / d
                offset_x = dx * diff * 0.5
                offset_y = dy * diff * 0.5

                if i != 0:
                    self.nodes[i] = QPointF(a.x() - offset_x, a.y() - offset_y)
                if i + 1 != NUM_NODES - 1:
                    self.nodes[i + 1] = QPointF(b.x() + offset_x, b.y() + offset_y)

    def build_smooth_path(self) -> QPainterPath:
        path = QPainterPath()
        path.moveTo(self.nodes[0])
        for i in range(1, NUM_NODES - 1):
            mid = QPointF(
                (self.nodes[i].x() + self.nodes[i + 1].x()) * 0.5,
                (self.nodes[i].y() + self.nodes[i + 1].y()) * 0.5
            )
            path.quadTo(self.nodes[i], mid)
        path.lineTo(self.nodes[-1])
        return path

class CableOverlay(QWidget):
    def __init__(self, parent_container: QWidget, cables_ref: list):
        super().__init__(parent_container)
        self.cables = cables_ref
        self.drag_start_widget: PortWidget | None = None
        self.drag_cursor_pos: QPoint | None = None
        self.hover_pos: QPoint | None = None

        self._ropes: dict[int, RopeSimulation] = {}
        self._drag_rope: RopeSimulation | None = None

        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        # Listen to mouse movement across the whole window even though this overlay is click-through
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        # 60 FPS physics loop (only steps when cables or a live drag exist)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick_physics)
        self._timer.start(16)

    def eventFilter(self, watched, event):
        if (
                event.type() == QEvent.Type.MouseMove
                and self.isVisible()
                and self.cables
                and self.drag_start_widget is None
        ):
            global_pos = event.globalPosition().toPoint()
            self.hover_pos = self.parentWidget().mapFromGlobal(global_pos)
        elif event.type() == QEvent.Type.Leave:
            self.hover_pos = None
        return super().eventFilter(watched, event)

    def _tick_physics(self):
        if not self.cables and not self.drag_start_widget:
            if self._ropes or self._drag_rope:
                self._ropes.clear()
                self._drag_rope = None
                self.update()
            return

        # Prune simulations for unplugged cables
        active_ids = {id(cable) for _, _, cable in self.cables}
        for stale_id in list(self._ropes.keys()):
            if stale_id not in active_ids:
                del self._ropes[stale_id]

        # Step connected cables
        for src_widget, dst_widget, cable in self.cables:
            p1 = QPointF(src_widget.mapTo(self.parentWidget(), src_widget.rect().center()))
            p2 = QPointF(dst_widget.mapTo(self.parentWidget(), dst_widget.rect().center()))
            cid = id(cable)
            if cid not in self._ropes:
                self._ropes[cid] = RopeSimulation(p1, p2)
            self._ropes[cid].step(p1, p2, self.hover_pos)

        # Step live drag cable
        if self.drag_start_widget and self.drag_cursor_pos:
            p1 = QPointF(self.drag_start_widget.mapTo(self.parentWidget(), self.drag_start_widget.rect().center()))
            p2 = QPointF(self.parentWidget().mapFromGlobal(self.drag_cursor_pos))
            if self._drag_rope is None:
                self._drag_rope = RopeSimulation(p1, p2)
            self._drag_rope.step(p1, p2, None)
        else:
            self._drag_rope = None

        self.update()

    def _stroke_path(self, painter: QPainter, path: QPainterPath, color: QColor):
        painter.setPen(QPen(QColor("#0d0e11"), 5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(path)
        painter.setPen(QPen(color, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(path)

    def paintEvent(self, event):
        if not self._ropes and self._drag_rope is None:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        for _, _, cable in self.cables:
            rope = self._ropes.get(id(cable))
            if rope is not None:
                color = QColor(LED_ACTIVE if cable.source_jack.enabled else CABLE_STANDBY)
                self._stroke_path(painter, rope.build_smooth_path(), color)

        if self._drag_rope is not None:
            self._stroke_path(painter, self._drag_rope.build_smooth_path(), QColor(ACCENT_WAN))
