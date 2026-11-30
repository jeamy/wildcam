from PyQt6.QtCore import QThread, pyqtSignal

from detection_core import (  # noqa: F401 - re-exported for the desktop app
    DEFAULT_DETECTION_CONFIG,
    DetectionCore,
    DetectionResult,
    activity_hold_seconds,
    default_model_dir,
    prepare_model_path,
)


class DetectionWorker(QThread, DetectionCore):
    detected = pyqtSignal(object)
    activity = pyqtSignal(int)
    status = pyqtSignal(str)

    def __init__(self, config: dict | None = None, parent=None):
        super().__init__(parent)
        self._init_detection(config)

    def run(self):
        self._run_detection()

    def _emit_detected(self, result):
        self.detected.emit(result)

    def _emit_activity(self, camera_id):
        self.activity.emit(camera_id)

    def _emit_status(self, message):
        self.status.emit(message)

    def stop(self, timeout_ms: int = 3000) -> bool:
        self.request_stop()
        if self.isRunning():
            return bool(self.wait(timeout_ms))
        return True
