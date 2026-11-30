from datetime import datetime

import cv2
import numpy as np
from PyQt6.QtCore import QMimeData, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QDrag, QImage, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from ui_resources import load_svg_icon


class CameraListContainer(QWidget):
    order_changed = pyqtSignal(object)  # list[int]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._layout = QVBoxLayout(self)
        self._layout.setSpacing(8)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._layout.setContentsMargins(0, 0, 0, 0)

    @property
    def layout_ref(self) -> QVBoxLayout:
        return self._layout

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat("application/x-wildcam-camera-id"):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat("application/x-wildcam-camera-id"):
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if not event.mimeData().hasFormat("application/x-wildcam-camera-id"):
            super().dropEvent(event)
            return

        data = bytes(event.mimeData().data("application/x-wildcam-camera-id")).decode("utf-8", "ignore")
        try:
            dragged_id = int(data)
        except Exception:
            event.ignore()
            return

        ordered_ids = []
        for i in range(self._layout.count()):
            item = self._layout.itemAt(i)
            w = item.widget() if item else None
            if w is not None and hasattr(w, "camera_id"):
                ordered_ids.append(int(getattr(w, "camera_id")))

        if dragged_id not in ordered_ids:
            event.ignore()
            return

        drop_y = event.position().y() if hasattr(event, "position") else event.pos().y()
        insert_index = len(ordered_ids)
        for idx in range(self._layout.count()):
            item = self._layout.itemAt(idx)
            w = item.widget() if item else None
            if w is None:
                continue
            mid = w.y() + (w.height() / 2)
            if drop_y < mid:
                insert_index = idx
                break

        ordered_ids.remove(dragged_id)
        if insert_index > len(ordered_ids):
            insert_index = len(ordered_ids)
        ordered_ids.insert(insert_index, dragged_id)

        event.acceptProposedAction()
        QTimer.singleShot(0, lambda: self.order_changed.emit(ordered_ids))


def letterbox_rgb(frame, display_w: int, display_h: int, crop_rect: QRect | None = None):
    """Scale a BGR frame (optionally cropped) into display_w x display_h,
    keeping the aspect ratio. Returns (rgb_array, content_rect) or (None, None)."""
    display_w = max(1, int(display_w))
    display_h = max(1, int(display_h))
    src_h, src_w = frame.shape[:2]
    if src_w <= 0 or src_h <= 0:
        return None, None

    crop_x, crop_y, crop_w, crop_h = 0, 0, src_w, src_h
    if crop_rect is not None:
        crop_x = max(0, min(src_w - 1, crop_rect.x()))
        crop_y = max(0, min(src_h - 1, crop_rect.y()))
        crop_w = max(1, min(src_w - crop_x, crop_rect.width()))
        crop_h = max(1, min(src_h - crop_y, crop_rect.height()))

    frame_view = frame[crop_y:crop_y + crop_h, crop_x:crop_x + crop_w]
    if frame_view.size == 0:
        return None, None

    scale = min(display_w / crop_w, display_h / crop_h)
    new_w = max(1, int(crop_w * scale))
    new_h = max(1, int(crop_h * scale))
    rgb_small = cv2.cvtColor(cv2.resize(frame_view, (new_w, new_h)), cv2.COLOR_BGR2RGB)
    rgb = np.zeros((display_h, display_w, 3), dtype=np.uint8)
    x = (display_w - new_w) // 2
    y = (display_h - new_h) // 2
    rgb[y:y + new_h, x:x + new_w] = rgb_small
    return rgb, QRect(x, y, new_w, new_h)


def rgb_to_pixmap(rgb) -> QPixmap:
    h, w, ch = rgb.shape
    image = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888).copy()
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(1.0)
    return pixmap


def zoom_crop(frame_h: int, frame_w: int, crop_rect: QRect | None, factor: float,
              anchor: tuple[float, float] | None = None) -> QRect | None:
    """Crop rect after zooming by factor around anchor (relative x/y), None for the full frame."""
    if factor <= 0:
        return QRect(crop_rect) if crop_rect is not None else None
    source = QRect(crop_rect) if crop_rect is not None else QRect(0, 0, frame_w, frame_h)
    x_ratio, y_ratio = anchor if anchor is not None else (0.5, 0.5)
    new_w = max(min(16, frame_w), min(frame_w, round(source.width() / factor)))
    new_h = max(min(16, frame_h), min(frame_h, round(source.height() / factor)))
    if new_w == frame_w and new_h == frame_h:
        return None
    x = round(source.x() + x_ratio * (source.width() - new_w))
    y = round(source.y() + y_ratio * (source.height() - new_h))
    return QRect(max(0, min(frame_w - new_w, x)),
                 max(0, min(frame_h - new_h, y)), new_w, new_h)


PROXY_STATUS_COLORS = {
    "ready": "#4caf50",
    "unreachable": "#ff9800",
    "missing": "#e53935",
    "proxy_down": "#e53935",
    "error": "#999",
}


def video_border_style(color: str, alarm: bool | None = None) -> str:
    """Frame around a picture. alarm is None without an alarm, otherwise the
    phase of the blinking red frame, which replaces the normal one."""
    border = f"2px solid {color}" if alarm is None else f"4px solid {'#f44336' if alarm else 'black'}"
    return f"border: {border}; background-color: black;"


class CameraWidget(QWidget):
    """Widget für einzelne Kamera-Anzeige"""
    clicked = pyqtSignal(int)
    stream_toggled = pyqtSignal(int, bool)
    snapshot_requested = pyqtSignal(int)
    selection_changed = pyqtSignal(int, bool)
    detection_toggled = pyqtSignal(int, bool)

    def __init__(self, camera_id, camera_name="", is_battery=False):
        super().__init__()
        self.camera_id = camera_id
        self.camera_name = camera_name or tr("camera.default_name.id", id=camera_id)
        self.is_battery = is_battery
        self.recording = False
        self.last_frame_time = datetime.now()
        self.stream_active = False
        self.last_frame = None
        self._drag_start_pos = None
        self._video_drag_start_pos = None
        self._video_dragging = False
        self.shown_large = False  # visible in the large view: no picture here
        self.detection_active = False
        self.alarm = None
        self.proxy_status = None
        
        layout = QVBoxLayout()
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(4)
        
        # Checkbox für Multi-Kamera-Auswahl
        checkbox_layout = QHBoxLayout()
        checkbox_layout.setContentsMargins(4, 2, 4, 2)
        self.view_checkbox = QCheckBox("✓")
        self.view_checkbox.setToolTip("Kamera in großer Ansicht anzeigen")
        self.view_checkbox.setStyleSheet("""
            QCheckBox {
                font-weight: bold;
                font-size: 10px;
                color: #4CAF50;
            }
            QCheckBox::indicator {
                width: 14px;
                height: 14px;
                border: 2px solid #4CAF50;
                border-radius: 2px;
                background-color: #2b2b2b;
            }
            QCheckBox::indicator:checked {
                background-color: #4CAF50;
                border-color: #4CAF50;
            }
            QCheckBox::indicator:hover {
                border-color: #66BB6A;
            }
        """)
        self.view_checkbox.stateChanged.connect(self._on_checkbox_changed)
        checkbox_layout.addWidget(self.view_checkbox)
        checkbox_layout.addStretch()
        layout.addLayout(checkbox_layout)
        
        # Video Label
        self.video_label = QLabel()
        self.video_label.setFixedSize(180, 120)
        self._apply_video_border_style()
        self.video_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video_label.setText(f"{self.camera_name}\n{tr('camera.preview.click_to_start')}")
        self.video_label.setScaledContents(False)
        self.video_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.video_label.mousePressEvent = self._on_video_mouse_press
        self.video_label.mouseMoveEvent = self._on_video_mouse_move
        self.video_label.mouseReleaseEvent = self._on_video_mouse_release
        
        # Info Label mit Status und Battery-Indikator
        self.info_label = QLabel()
        self.info_label.setWordWrap(False)
        self.info_label.setFixedHeight(18)
        self._show_idle_status()
        
        # Button Layout
        btn_layout = QVBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(3)
        btn_row1 = QHBoxLayout()
        btn_row1.setContentsMargins(0, 0, 0, 0)
        btn_row1.setSpacing(4)
        btn_row2 = QHBoxLayout()
        btn_row2.setContentsMargins(0, 0, 0, 0)
        btn_row2.setSpacing(4)
        
        icon_size = QSize(18, 18)

        # Aufnahme Button
        self.record_btn = QPushButton()
        self.record_btn.setCheckable(True)
        self.record_btn.setEnabled(False)
        self.record_btn.setMaximumWidth(40)
        self.record_btn.setFixedHeight(24)
        self.record_btn.setIcon(load_svg_icon("record.svg"))
        self.record_btn.setIconSize(icon_size)
        self.record_btn.setToolTip(tr("camera.tooltip.record"))
        self.record_btn.clicked.connect(self.toggle_recording)

        self.stream_btn = QPushButton()
        self.stream_btn.setCheckable(True)
        self.stream_btn.setMaximumWidth(40)
        self.stream_btn.setFixedHeight(24)
        self.stream_btn.setIcon(load_svg_icon("play.svg"))
        self.stream_btn.setIconSize(icon_size)
        self.stream_btn.setToolTip(tr("camera.tooltip.stream"))
        self.stream_btn.clicked.connect(self.toggle_stream)

        self.snapshot_btn = QPushButton()
        self.snapshot_btn.setMaximumWidth(40)
        self.snapshot_btn.setFixedHeight(24)
        self.snapshot_btn.setIcon(load_svg_icon("camera.svg"))
        self.snapshot_btn.setIconSize(icon_size)
        self.snapshot_btn.setToolTip(tr("camera.tooltip.snapshot"))
        self.snapshot_btn.clicked.connect(self._request_snapshot)

        self.detection_btn = QPushButton()
        self.detection_btn.setCheckable(True)
        self.detection_btn.setMaximumWidth(40)
        self.detection_btn.setFixedHeight(24)
        self.detection_btn.setText("AI")
        self.detection_btn.setToolTip(tr("camera.tooltip.detection"))
        self.detection_btn.clicked.connect(self.toggle_detection)
        
        # Edit Button
        self.edit_btn = QPushButton()
        self.edit_btn.setMaximumWidth(40)
        self.edit_btn.setFixedHeight(24)
        self.edit_btn.setToolTip(tr("camera.tooltip.edit"))
        self.edit_btn.setIcon(load_svg_icon("pencil.svg"))
        self.edit_btn.setIconSize(icon_size)
        self.edit_btn.setStyleSheet("color: #64b5f6;")
        
        # Entfernen Button
        self.remove_btn = QPushButton()
        self.remove_btn.setMaximumWidth(40)
        self.remove_btn.setFixedHeight(24)
        self.remove_btn.setToolTip(tr("camera.tooltip.remove"))
        self.remove_btn.setIcon(load_svg_icon("trash.svg"))
        self.remove_btn.setIconSize(icon_size)
        self.remove_btn.setStyleSheet("color: #999;")
        
        btn_row1.addWidget(self.stream_btn)
        btn_row1.addWidget(self.record_btn)
        btn_row1.addWidget(self.snapshot_btn)
        btn_row1.addStretch()
        btn_row2.addWidget(self.detection_btn)
        btn_row2.addWidget(self.edit_btn)
        btn_row2.addWidget(self.remove_btn)
        btn_row2.addStretch()
        btn_layout.addLayout(btn_row1)
        btn_layout.addLayout(btn_row2)
        
        layout.addWidget(self.video_label)
        layout.addWidget(self.info_label)
        layout.addLayout(btn_layout)
        
        self.setLayout(layout)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(200)
        self.setFixedHeight(120 + 18 + 24 + 24 + 22 + 24)

        self.set_selected(False)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            super().mouseMoveEvent(event)
            return

        if self._drag_start_pos is None:
            super().mouseMoveEvent(event)
            return

        if (event.pos() - self._drag_start_pos).manhattanLength() < 8:
            super().mouseMoveEvent(event)
            return

        mime = QMimeData()
        mime.setData("application/x-wildcam-camera-id", str(self.camera_id).encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)

        self._drag_start_pos = None
        super().mouseMoveEvent(event)
    
    def _on_video_clicked(self, event):
        self.clicked.emit(self.camera_id)

    def _on_video_mouse_press(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._video_drag_start_pos = event.pos()
            self._video_dragging = False

    def _on_video_mouse_move(self, event):
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return

        if self._video_drag_start_pos is None:
            return

        if (event.pos() - self._video_drag_start_pos).manhattanLength() < 8:
            return

        if self._video_dragging:
            return

        self._video_dragging = True
        mime = QMimeData()
        mime.setData("application/x-wildcam-camera-id", str(self.camera_id).encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)

    def _on_video_mouse_release(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if not self._video_dragging:
                self._on_video_clicked(event)
            self._video_drag_start_pos = None
            self._video_dragging = False

    def update_frame(self, frame):
        """Frame aktualisieren mit FPS-Berechnung"""
        self.last_frame = frame
        if self.shown_large:
            return

        # FPS berechnen
        now = datetime.now()
        fps = 1.0 / (now - self.last_frame_time).total_seconds() if (now - self.last_frame_time).total_seconds() > 0 else 0
        self.last_frame_time = now
        
        rgb_frame, _rect = letterbox_rgb(frame, self.video_label.width(), self.video_label.height())
        if rgb_frame is None:
            return
        display_w = rgb_frame.shape[1]

        # Aufnahme-Indikator
        if self.recording:
            cv2.circle(rgb_frame, (20, 20), 8, (255, 0, 0), -1)
            cv2.putText(rgb_frame, "REC", (35, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 0, 0), 2)

        # FPS anzeigen
        cv2.putText(rgb_frame, f"{fps:.1f} FPS", (display_w - 80, 25),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)

        self.video_label.setPixmap(rgb_to_pixmap(rgb_frame))

    def _set_info(self, text: str, color: str, tooltip: str = ""):
        self.info_label.setText(text)
        self.info_label.setToolTip(tooltip or text)
        self.info_label.setStyleSheet(f"color: {color}; font-weight: bold; font-size: 11px;")

    def _show_idle_status(self):
        """Status line while no stream is running (proxy status if known)."""
        battery = f" {tr('battery.indicator')}" if self.is_battery else ""
        if self.proxy_status:
            text = tr(f"proxy.status.{self.proxy_status}")
            color = PROXY_STATUS_COLORS.get(self.proxy_status, "#999")
        else:
            text = tr("camera.status.offline")
            color = "#ff9800" if self.is_battery else "red"
        self._set_info(f"{self.camera_name}{battery} - {text}", color)

    def set_proxy_status(self, status: str | None):
        """Show the ReolinkProxy status; never overrides a running stream's status."""
        self.proxy_status = status
        if not self.stream_active:
            self._show_idle_status()

    def update_status(self, connected, message):
        """Status aktualisieren"""
        if connected:
            self._set_info(f"{self.camera_name} - {message}", "green")
            self._show_large_hint()
            self.record_btn.setEnabled(True)
            return
        self.record_btn.setEnabled(False)
        if self.stream_active:
            self._set_info(f"{self.camera_name} - {message}", "red")
            self.video_label.setText(f"{self.camera_name}\n{message}\n{tr('camera.preview.retrying')}")
        else:
            if self.proxy_status:
                self._show_idle_status()
            else:
                self._set_info(f"{self.camera_name} - {message}", "red")
            self.video_label.setText(f"{self.camera_name}\n{tr('camera.preview.click_to_start')}")
    
    def toggle_recording(self):
        """Aufnahme umschalten"""
        self.recording = self.record_btn.isChecked()
        if self.recording:
            self.record_btn.setStyleSheet("background-color: #d32f2f; color: white; font-weight: bold;")
        else:
            self.record_btn.setStyleSheet("")

    def toggle_detection(self):
        self.set_detection_active(self.detection_btn.isChecked())
        self.detection_toggled.emit(self.camera_id, self.detection_active)

    def toggle_stream(self):
        self.stream_active = self.stream_btn.isChecked()
        if self.stream_active:
            self.stream_btn.setIcon(load_svg_icon("stop.svg"))
        else:
            self.stream_btn.setIcon(load_svg_icon("play.svg"))
        self.stream_toggled.emit(self.camera_id, self.stream_active)

    def set_stream_active(self, active):
        self.stream_active = active
        self.stream_btn.blockSignals(True)
        self.stream_btn.setChecked(active)
        self.stream_btn.setIcon(load_svg_icon("stop.svg") if active else load_svg_icon("play.svg"))
        self.stream_btn.blockSignals(False)
        if not active:
            self.video_label.setText(f"{self.camera_name}\n{tr('camera.preview.click_to_start')}")
        self._show_large_hint()

    def set_shown_large(self, shown: bool):
        """The picture is drawn either here or in the large view."""
        if shown == self.shown_large:
            return
        self.shown_large = shown
        if shown:
            self._show_large_hint()
        elif self.stream_active:  # until the next frame
            self.video_label.setText(f"{self.camera_name}\n{tr('camera.preview.waiting')}")

    def _show_large_hint(self):
        if self.shown_large and self.stream_active:
            self.video_label.setText(f"{self.camera_name}\n{tr('camera.preview.shown_large')}")

    def retranslate_ui(self):
        self.record_btn.setToolTip(tr("camera.tooltip.record"))
        self.stream_btn.setToolTip(tr("camera.tooltip.stream"))
        self.snapshot_btn.setToolTip(tr("camera.tooltip.snapshot"))
        self.detection_btn.setToolTip(tr("camera.tooltip.detection"))
        self.edit_btn.setToolTip(tr("camera.tooltip.edit"))
        self.remove_btn.setToolTip(tr("camera.tooltip.remove"))
        if not self.stream_active:
            self._show_idle_status()
            self.video_label.setText(f"{self.camera_name}\n{tr('camera.preview.click_to_start')}")
        self._show_large_hint()

    def _request_snapshot(self):
        self.snapshot_requested.emit(self.camera_id)

    def _on_checkbox_changed(self, state):
        self.selection_changed.emit(self.camera_id, state == Qt.CheckState.Checked.value)
    
    def set_selected(self, selected):
        self.is_selected = bool(selected)
        self._apply_video_border_style()

    def set_detection_active(self, active: bool):
        self.detection_active = bool(active)
        self.detection_btn.blockSignals(True)
        self.detection_btn.setChecked(self.detection_active)
        self.detection_btn.blockSignals(False)
        if self.detection_active:
            self.detection_btn.setStyleSheet("background-color: #1976d2; color: white; font-weight: bold;")
        else:
            self.detection_btn.setStyleSheet("")
        self._apply_video_border_style()

    def set_alarm(self, alarm: bool | None):
        if alarm != self.alarm:
            self.alarm = alarm
            self._apply_video_border_style()

    def _apply_video_border_style(self):
        if self.detection_active:
            border_color = "#2196f3"
        elif getattr(self, "is_selected", False):
            border_color = "#4CAF50"
        else:
            border_color = "#ff9800" if self.is_battery else "#555"
        self.video_label.setStyleSheet(video_border_style(border_color, self.alarm))


class PreviewLabel(QLabel):
    clicked = pyqtSignal(int)
    double_clicked = pyqtSignal(int)
    region_selected = pyqtSignal(int, QRect)

    def __init__(self, camera_id=None, parent=None):
        super().__init__(parent)
        self.camera_id = camera_id
        self._selection_enabled = False
        self._selection_origin = None
        self._selection_rect = QRect()
        self._frame_display_rect = QRect()

    def set_selection_enabled(self, enabled: bool):
        self._selection_enabled = bool(enabled)
        self.setCursor(
            Qt.CursorShape.CrossCursor if self._selection_enabled else Qt.CursorShape.ArrowCursor
        )
        if not self._selection_enabled:
            self.clear_selection()

    def clear_selection(self):
        if not self._selection_rect.isNull():
            self._selection_rect = QRect()
            self.update()
        self._selection_origin = None

    def set_frame_display_rect(self, rect: QRect):
        self._frame_display_rect = QRect(rect)

    def clear_frame_display_rect(self):
        self._frame_display_rect = QRect()
        self.clear_selection()

    def frame_display_rect(self) -> QRect:
        return QRect(self._frame_display_rect)

    def sizeHint(self):
        return QSize(0, 0)

    def minimumSizeHint(self):
        return QSize(0, 0)

    def mousePressEvent(self, event):
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.camera_id is not None
            and self._selection_enabled
        ):
            pos = event.position().toPoint()
            if self._frame_display_rect.contains(pos):
                self._selection_origin = pos
                self._selection_rect = QRect(pos, pos)
                self.update()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._selection_enabled and self._selection_origin is not None:
            pos = event.position().toPoint()
            self._selection_rect = QRect(self._selection_origin, pos).normalized()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._selection_origin is not None:
            selection_rect = QRect(self._selection_origin, event.position().toPoint()).normalized()
            selection_rect = selection_rect.intersected(self._frame_display_rect)
            self.clear_selection()
            if (
                self.camera_id is not None
                and selection_rect.width() >= 8
                and selection_rect.height() >= 8
            ):
                self.region_selected.emit(int(self.camera_id), selection_rect)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.camera_id is not None:
            self.clear_selection()
            self.double_clicked.emit(int(self.camera_id))
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._selection_rect.isNull():
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(QPen(QColor(76, 175, 80), 2))
        painter.fillRect(self._selection_rect, QColor(76, 175, 80, 45))
        painter.drawRect(self._selection_rect)


class PtzPad(QWidget):
    """Semi-transparent pan/tilt cross for the big preview.

    Press and hold an arrow to move, release to stop. The small toggle
    button collapses the cross so it does not cover the picture.
    """
    move_requested = pyqtSignal(str)   # "left" | "right" | "up" | "down"
    stop_requested = pyqtSignal()
    visibility_toggled = pyqtSignal(bool)

    _BUTTON_STYLE = (
        "QPushButton { background-color: rgba(0, 0, 0, 140); color: white; border: 1px solid rgba(255,255,255,90);"
        " border-radius: 6px; font-size: 16px; font-weight: bold; }"
        "QPushButton:pressed { background-color: rgba(25, 118, 210, 200); }"
        "QPushButton:checked { background-color: rgba(25, 118, 210, 160); }"
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.cross = QWidget(self)
        grid = QGridLayout(self.cross)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(2)
        self.buttons = {}
        for direction, symbol, row, col in (
            ("up", "▲", 0, 1), ("left", "◀", 1, 0), ("right", "▶", 1, 2), ("down", "▼", 2, 1),
        ):
            btn = QPushButton(symbol, self.cross)
            btn.setFixedSize(QSize(40, 40))
            btn.setStyleSheet(self._BUTTON_STYLE)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.pressed.connect(lambda d=direction: self.move_requested.emit(d))
            btn.released.connect(self.stop_requested.emit)
            grid.addWidget(btn, row, col)
            self.buttons[direction] = btn
        stop_btn = QPushButton("■", self.cross)
        stop_btn.setFixedSize(QSize(40, 40))
        stop_btn.setStyleSheet(self._BUTTON_STYLE)
        stop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        stop_btn.clicked.connect(self.stop_requested.emit)
        grid.addWidget(stop_btn, 1, 1)
        self.buttons["stop"] = stop_btn

        self.toggle_btn = QPushButton("✥", self)
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setChecked(True)
        self.toggle_btn.setFixedSize(QSize(32, 26))
        self.toggle_btn.setStyleSheet(self._BUTTON_STYLE)
        self.toggle_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.toggle_btn.toggled.connect(self._on_toggled)

        layout.addWidget(self.cross)
        layout.addWidget(self.toggle_btn, 0, Qt.AlignmentFlag.AlignRight)
        self.retranslate_ui()

    def set_expanded(self, expanded: bool):
        self.toggle_btn.blockSignals(True)
        self.toggle_btn.setChecked(expanded)
        self.toggle_btn.blockSignals(False)
        self.cross.setVisible(expanded)
        self.adjustSize()

    def is_expanded(self) -> bool:
        return self.toggle_btn.isChecked()

    def _on_toggled(self, checked: bool):
        self.cross.setVisible(checked)
        self.adjustSize()
        self.visibility_toggled.emit(checked)

    def retranslate_ui(self):
        self.toggle_btn.setToolTip(tr("ptz.toggle"))
        for direction in ("up", "down", "left", "right"):
            self.buttons[direction].setToolTip(tr(f"ptz.{direction}"))
        self.buttons["stop"].setToolTip(tr("ptz.stop"))
