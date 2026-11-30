from PyQt6.QtCore import QThread, pyqtSignal

from discovery_core import DiscoveryCore


class CameraDiscoveryThread(QThread, DiscoveryCore):
    """Thread für automatische Kamera-Suche im Netzwerk"""
    camera_found = pyqtSignal(dict)  # {ip, name, model, manufacturer, ports, uid, mac, stream_uri}
    progress_update = pyqtSignal(int, str)
    scan_complete = pyqtSignal(int)

    def __init__(self, network_range, ports=None, username="admin", password="", port_timeout=0.8,
                 known_hosts=()):
        super().__init__()
        self._init_discovery(network_range, ports, username, password, port_timeout, known_hosts)

    def run(self):
        self._run_discovery()

    def _emit_found(self, camera_info):
        self.camera_found.emit(camera_info)

    def _emit_progress(self, progress, message):
        self.progress_update.emit(progress, message)

    def _emit_complete(self, count):
        self.scan_complete.emit(count)
