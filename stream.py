import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

from stream_core import CameraStreamCore


class CameraThread(QThread, CameraStreamCore):
    """Thread für einzelne Kamera mit OpenCV - optimiert für parallele Streams"""
    frame_ready = pyqtSignal(np.ndarray, int)
    connection_status = pyqtSignal(bool, int, str)

    def __init__(self, camera_id, rtsp_url, uid="", is_reolink=True, prebuffer_seconds=0.0):
        super().__init__()
        self._init_stream(camera_id, rtsp_url, uid, is_reolink, prebuffer_seconds)

    def run(self):
        self._run_stream()

    def _emit_frame(self, frame):
        self.frame_ready.emit(frame.copy(), self.camera_id)

    def _emit_status(self, connected, message):
        self.connection_status.emit(connected, self.camera_id, message)

    def stop(self, timeout_ms=2000):
        """Thread stoppen"""
        self.request_stop()
        return bool(self.wait(timeout_ms))
