"""Plain threads around the shared cores (the desktop app uses QThreads)."""
from __future__ import annotations

import threading

from detection_core import DetectionCore
from discovery_core import DiscoveryCore
from stream_core import CameraStreamCore


class StreamThread(threading.Thread, CameraStreamCore):
    def __init__(self, camera: dict, *, is_reolink, prebuffer_seconds, on_frame, on_status):
        threading.Thread.__init__(self, name=f"camera-{camera['id']}", daemon=True)
        self._init_stream(camera["id"], camera["url"], camera.get("uid", ""), is_reolink, prebuffer_seconds)
        self._on_frame = on_frame
        self._on_status = on_status

    def run(self):
        self._run_stream()

    def _emit_frame(self, frame):
        # cap.read() returns a new array for every frame, no copy needed.
        self._on_frame(self, frame)

    def _emit_status(self, connected, message):
        self._on_status(self, connected, message)


class DetectionThread(threading.Thread, DetectionCore):
    def __init__(self, config: dict, *, on_detected, on_activity, on_status):
        threading.Thread.__init__(self, name="detection", daemon=True)
        self._init_detection(config)
        self._on_detected = on_detected
        self._on_activity = on_activity
        self._on_status = on_status

    def run(self):
        self._run_detection()

    def _emit_detected(self, result):
        self._on_detected(self, result)

    def _emit_activity(self, camera_id):
        self._on_activity(self, camera_id)

    def _emit_status(self, message):
        self._on_status(self, message)


class DiscoveryThread(threading.Thread, DiscoveryCore):
    def __init__(self, network, username, password, known_hosts, *, on_found, on_progress, on_complete):
        threading.Thread.__init__(self, name="discovery", daemon=True)
        self._init_discovery(network, username=username, password=password, known_hosts=known_hosts)
        self._on_found = on_found
        self._on_progress = on_progress
        self._on_complete = on_complete

    def run(self):
        self._run_discovery()

    def _emit_found(self, camera_info):
        self._on_found(self, camera_info)

    def _emit_progress(self, progress, message):
        self._on_progress(self, progress, message)

    def _emit_complete(self, count):
        self._on_complete(self, count)
