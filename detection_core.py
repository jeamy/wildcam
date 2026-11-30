"""Object detection without Qt: optional runtime, model files and analysis loop."""
import threading
import time
import math
from dataclasses import dataclass
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import cv2


KNOWN_YOLO_WEIGHTS = {
    "yolo26n.pt",
    "yolo26s.pt",
    "yolo26m.pt",
    "yolo26l.pt",
    "yolo26x.pt",
    "yolo11n.pt",
    "yolo11s.pt",
    "yolo11m.pt",
    "yolo11l.pt",
    "yolo11x.pt",
    "yolov8n.pt",
    "yolov8s.pt",
    "yolov8m.pt",
    "yolov8l.pt",
    "yolov8x.pt",
}


DEFAULT_DETECTION_CONFIG = {
    "model": "yolo26n.pt",
    "imgsz": 640,
    "confidence": 0.4,
    "device": "auto",
    "analysis_fps_per_camera": 3.0,
    "stable_frames": 2,
    "cooldown_seconds": 180,
    "event_suppress_seconds": 30,
    "event_clip_seconds": 30,
    "pre_event_seconds": 8,
    "post_event_seconds": 20,
    "motion_required_classes": [
        "bicycle",
        "car",
        "motorcycle",
        "bus",
        "truck",
    ],
    "motion_min_pixels": 12.0,
    "classes": [
        "person",
        "bicycle",
        "car",
        "motorcycle",
        "bus",
        "truck",
        "bird",
        "cat",
        "dog",
        "horse",
        "sheep",
        "cow",
    ],
}


class ModelLoadError(RuntimeError):
    pass


class DetectionDependencyError(RuntimeError):
    pass


_DEPENDENCY_LOCK = threading.Lock()
_DEPENDENCY_PATH_ADDED = False


# 8.4.0 is the first release with YOLO26.
ULTRALYTICS_MIN_VERSION = (8, 4, 0)
ULTRALYTICS_PACKAGE = "ultralytics>=8.4.0"


DETECTION_SUPPORT_PACKAGES = [
    "pillow>=10.0.0",
    "pyyaml>=6.0.0",
    "scipy>=1.10.0",
    "psutil>=5.9.0",
    "matplotlib>=3.7.0",
    "polars>=0.20.0",
]


# Installed without dependencies: both require torch. pip ignores packages that
# are already in a --target directory, so it would replace the CPU-only torch by
# the one with several GB of CUDA libraries.
NO_DEPS_PACKAGES = ["ultralytics-thop>=2.2.4", ULTRALYTICS_PACKAGE]


def _app_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return Path(base).expanduser() / "WildCam" if base else Path.home() / "AppData" / "Local" / "WildCam"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "WildCam"
    base = os.environ.get("XDG_DATA_HOME")
    return Path(base).expanduser() / "wildcam" if base else Path.home() / ".local" / "share" / "wildcam"


def detection_runtime_dir() -> Path:
    version = f"py{sys.version_info.major}.{sys.version_info.minor}"
    return _app_data_dir() / "detection-runtime" / version


def _add_detection_runtime_to_path() -> None:
    global _DEPENDENCY_PATH_ADDED
    runtime_dir = detection_runtime_dir()
    if _DEPENDENCY_PATH_ADDED and str(runtime_dir) in sys.path:
        return
    if runtime_dir.exists():
        sys.path.insert(0, str(runtime_dir))
    _DEPENDENCY_PATH_ADDED = True


def _has_detection_dependencies() -> bool:
    _add_detection_runtime_to_path()
    return all(
        importlib.util.find_spec(module_name) is not None
        for module_name in ("ultralytics", "torch", "torchvision")
    )


def _ultralytics_is_current() -> bool:
    """False if an older ultralytics (e.g. from an earlier WildCam) is installed."""
    try:
        from importlib.metadata import version

        parts = []
        for part in version("ultralytics").split(".")[:3]:
            digits = "".join(ch for ch in part if ch.isdigit())
            parts.append(int(digits or 0))
        return tuple(parts) >= ULTRALYTICS_MIN_VERSION
    except Exception:
        return True


def _python_version(command: list[str]) -> tuple[int, int] | None:
    try:
        result = subprocess.run(
            [*command, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return None
    try:
        major, minor = result.stdout.strip().split(".", 1)
        return int(major), int(minor)
    except Exception:
        return None


def _find_install_python() -> list[str]:
    if not getattr(sys, "frozen", False):
        return [sys.executable]

    wanted = (sys.version_info.major, sys.version_info.minor)
    candidates = [
        [f"python{wanted[0]}.{wanted[1]}"],
        ["python3"],
        ["python"],
    ]
    if sys.platform == "win32":
        candidates = [["py", f"-{wanted[0]}.{wanted[1]}"], ["py", "-3"], *candidates]

    for command in candidates:
        version = _python_version(command)
        if version == wanted:
            return command

    needed = f"{wanted[0]}.{wanted[1]}"
    raise DetectionDependencyError(
        "Objekterkennung benötigt Python "
        f"{needed} mit pip, um die optionalen ML-Pakete beim ersten Start zu installieren."
    )


def _run_pip(command: list[str]) -> None:
    try:
        subprocess.run(command, check=True)
    except subprocess.CalledProcessError as exc:
        raise DetectionDependencyError(
            "Installation der optionalen Objekterkennungs-Pakete fehlgeschlagen. "
            "Bitte Internetverbindung und pip prüfen."
        ) from exc


def _upgrade_ultralytics() -> None:
    if getattr(sys, "frozen", False):
        runtime_dir = detection_runtime_dir()
        cmd = [*_find_install_python(), "-m", "pip", "install", "--upgrade", "--target", str(runtime_dir)]
        _run_pip([*cmd, "--no-deps", ULTRALYTICS_PACKAGE])
    else:
        _run_pip([sys.executable, "-m", "pip", "install", "--upgrade", ULTRALYTICS_PACKAGE])
    importlib.invalidate_caches()


def ensure_detection_dependencies() -> None:
    if _has_detection_dependencies():
        if not _ultralytics_is_current() and "ultralytics" not in sys.modules:
            with _DEPENDENCY_LOCK:
                if not _ultralytics_is_current():
                    _upgrade_ultralytics()
        return

    with _DEPENDENCY_LOCK:
        if _has_detection_dependencies():
            return

        runtime_dir = detection_runtime_dir()
        runtime_dir.mkdir(parents=True, exist_ok=True)
        python = _find_install_python()
        base_cmd = [*python, "-m", "pip", "install", "--upgrade", "--target", str(runtime_dir)]

        if sys.platform.startswith("linux"):
            _run_pip(
                [
                    *base_cmd,
                    "--index-url",
                    "https://download.pytorch.org/whl/cpu",
                    "torch>=2.2.0",
                    "torchvision>=0.17.0",
                ]
            )
        else:
            _run_pip([*base_cmd, "torch>=2.2.0", "torchvision>=0.17.0"])

        _run_pip([*base_cmd, *DETECTION_SUPPORT_PACKAGES])
        _run_pip([*base_cmd, "--no-deps", *NO_DEPS_PACKAGES])
        importlib.invalidate_caches()
        _add_detection_runtime_to_path()

        if not _has_detection_dependencies():
            raise DetectionDependencyError(
                f"Optionale Objekterkennungs-Pakete wurden installiert, aber nicht vollständig gefunden: {runtime_dir}"
            )


def default_model_dir(recording_path: str) -> Path:
    return Path(recording_path).expanduser() / "models"


def is_known_yolo_weight(model_name: str) -> bool:
    return Path(str(model_name)).name in KNOWN_YOLO_WEIGHTS


def _find_downloaded_weight(file_name: str) -> Path | None:
    search_roots = [
        Path.cwd(),
        Path.home() / ".cache",
        Path.home() / ".config" / "Ultralytics",
    ]
    for root in search_roots:
        if not root.exists():
            continue
        direct = root / file_name
        if direct.exists():
            return direct
        try:
            for candidate in root.rglob(file_name):
                if candidate.is_file():
                    return candidate
        except Exception:
            continue
    return None


def prepare_model_path(model_name: str, model_dir: str | Path) -> Path:
    ensure_detection_dependencies()

    raw = str(model_name or "").strip() or DEFAULT_DETECTION_CONFIG["model"]
    expanded = Path(raw).expanduser()
    if expanded.exists():
        return expanded

    file_name = Path(raw).name
    target_dir = Path(model_dir).expanduser()
    local_target = target_dir / file_name
    if local_target.exists():
        return local_target

    if not is_known_yolo_weight(raw):
        raise ModelLoadError(f"Modell nicht gefunden: {raw}")

    target_dir.mkdir(parents=True, exist_ok=True)
    last_error = None

    try:
        from ultralytics.utils.downloads import attempt_download_asset

        # Download straight into the model folder (no stray copy in the cwd).
        downloaded = Path(attempt_download_asset(str(local_target))).expanduser()
        if downloaded.exists():
            if downloaded.resolve() != local_target.resolve():
                shutil.copy2(downloaded, local_target)
            return local_target
    except Exception as exc:
        last_error = exc

    try:
        from ultralytics import YOLO

        model = YOLO(file_name)
        for attr in ("ckpt_path", "pt_path"):
            downloaded_attr = getattr(model, attr, None)
            if downloaded_attr and Path(downloaded_attr).exists():
                shutil.copy2(Path(downloaded_attr), local_target)
                return local_target
    except Exception as exc:
        last_error = exc

    downloaded = _find_downloaded_weight(file_name)
    if downloaded is not None:
        shutil.copy2(downloaded, local_target)
        return local_target

    raise ModelLoadError(f"Modell-Download fehlgeschlagen: {file_name}: {last_error}")


@dataclass
class DetectionResult:
    camera_id: int
    camera_name: str
    label: str
    confidence: float
    detections: list[dict[str, Any]]
    annotated_frame: Any
    timestamp: float


def activity_hold_seconds(config: dict) -> float:
    """How long a camera counts as active after the last report. Long enough
    that the alarm frame does not go out between two analysed pictures."""
    return max(5.0, 2.5 / max(0.1, float(config.get("analysis_fps_per_camera", 3.0))))


class DetectionCore:
    """Mixin with the analysis loop. The host class is a thread: it calls
    ``_init_detection()`` and ``_run_detection()`` and provides
    ``_emit_detected()``, ``_emit_activity()`` and ``_emit_status()``.

    ``_emit_detected()`` reports an event (snapshot, clip, mail) and is limited by
    the cooldowns. ``_emit_activity()`` is not: it comes with every analysed
    picture as long as something is detected, for the alarm frame."""

    def _emit_detected(self, result: DetectionResult):
        raise NotImplementedError

    def _emit_activity(self, camera_id: int):
        raise NotImplementedError

    def _emit_status(self, message: str):
        raise NotImplementedError

    def _init_detection(self, config: dict | None = None):
        merged = dict(DEFAULT_DETECTION_CONFIG)
        if config:
            merged.update(config)
        self.config = merged
        self._running = False
        self._stop_requested = False
        self._lock = threading.Lock()
        self._latest_frames: dict[int, tuple[str, Any, float]] = {}
        self._last_analyzed: dict[int, float] = {}
        self._stable_hits: dict[tuple[int, str], int] = {}
        self._last_event: dict[tuple[int, str], float] = {}
        self._last_camera_event: dict[int, float] = {}
        self._last_motion_box: dict[tuple[int, str], tuple[float, float]] = {}
        # Like the two above, but for _emit_activity(): the cooldowns reset those.
        self._activity_hits: dict[tuple[int, str], int] = {}
        self._activity_box: dict[tuple[int, str], tuple[float, float]] = {}
        self._model = None
        self._names: dict[int, str] = {}
        self._device = "cpu"

    def submit_frame(self, camera_id: int, camera_name: str, frame):
        if not self._running:
            return
        with self._lock:
            self._latest_frames[int(camera_id)] = (camera_name, frame.copy(), time.monotonic())

    def request_stop(self):
        self._stop_requested = True
        self._running = False

    def _run_detection(self):
        self._running = True
        if self._stop_requested:  # stopped before the thread got going
            self._running = False
            return
        try:
            self._load_model()
        except Exception as exc:
            self._emit_status(f"Modell-Laden fehlgeschlagen: {exc}")
            self._running = False
            return

        self._emit_status(f"Objekterkennung aktiv ({self.config['model']}, {self._device})")
        while self._running:
            item = self._next_frame()
            if item is None:
                time.sleep(0.05)
                continue

            camera_id, camera_name, frame = item
            try:
                self._analyze_frame(camera_id, camera_name, frame)
            except Exception as exc:
                self._emit_status(f"Objekterkennung Fehler: {exc}")
                time.sleep(0.5)

    def _load_model(self):
        self._emit_status("Objekterkennung-Runtime wird geprüft/installiert...")
        ensure_detection_dependencies()

        try:
            from ultralytics import YOLO
        except Exception as exc:
            raise RuntimeError("Python-Paket 'ultralytics' ist nicht installiert") from exc

        requested_device = str(self.config.get("device", "auto")).strip().lower()
        if requested_device == "auto":
            try:
                import torch

                self._device = "cuda:0" if torch.cuda.is_available() else "cpu"
            except Exception:
                self._device = "cpu"
        else:
            self._device = requested_device

        model_dir = self.config.get("model_dir") or default_model_dir(self.config.get("recording_path", "."))
        model_path = prepare_model_path(str(self.config.get("model", DEFAULT_DETECTION_CONFIG["model"])), model_dir)
        self.config["model"] = str(model_path)
        self._model = YOLO(str(model_path))
        self._names = dict(getattr(self._model, "names", {}) or {})

    def _next_frame(self):
        now = time.monotonic()
        min_interval = 1.0 / max(0.1, float(self.config.get("analysis_fps_per_camera", 3.0)))

        with self._lock:
            if not self._latest_frames:
                return None
            for camera_id, (_camera_name, _frame, frame_time) in list(self._latest_frames.items()):
                if now - frame_time > 2.0:
                    self._latest_frames.pop(camera_id, None)
                    self._last_analyzed.pop(camera_id, None)
                    self._forget_activity(camera_id)
            candidates = sorted(
                self._latest_frames.items(),
                key=lambda item: self._last_analyzed.get(item[0], 0.0),
            )
            for camera_id, (camera_name, frame, _frame_time) in candidates:
                if now - self._last_analyzed.get(camera_id, 0.0) >= min_interval:
                    self._last_analyzed[camera_id] = now
                    return camera_id, camera_name, frame
        return None

    def _analyze_frame(self, camera_id: int, camera_name: str, frame):
        if self._model is None:
            return

        wanted = set(self.config.get("classes") or [])
        results = self._model.predict(
            frame,
            imgsz=int(self.config.get("imgsz", 640)),
            conf=float(self.config.get("confidence", 0.4)),
            device=self._device,
            verbose=False,
        )

        detections = []
        best_by_label: dict[str, dict[str, Any]] = {}
        for result in results:
            boxes = getattr(result, "boxes", None)
            if boxes is None:
                continue
            for box in boxes:
                cls_id = int(box.cls[0])
                label = str(self._names.get(cls_id, cls_id))
                if wanted and label not in wanted:
                    continue
                confidence = float(box.conf[0])
                xyxy = [int(v) for v in box.xyxy[0].tolist()]
                item = {
                    "label": label,
                    "confidence": confidence,
                    "box": xyxy,
                }
                detections.append(item)
                if label not in best_by_label or confidence > best_by_label[label]["confidence"]:
                    best_by_label[label] = item

        if self._track_activity(camera_id, best_by_label):
            self._emit_activity(camera_id)

        if not detections:
            self._decay_stable_hits(camera_id)
            return

        now = time.monotonic()
        stable_frames = max(1, int(self.config.get("stable_frames", 2)))
        cooldown = max(0.0, float(self.config.get("cooldown_seconds", 180)))
        event_suppress = max(0.0, float(self.config.get("event_suppress_seconds", 30)))
        motion_required = set(self.config.get("motion_required_classes") or [])
        motion_min_pixels = max(0.0, float(self.config.get("motion_min_pixels", 12.0)))
        eligible: list[tuple[str, dict[str, Any]]] = []

        if now - self._last_camera_event.get(camera_id, 0.0) < event_suppress:
            self._reset_stable_hits(camera_id)
            return

        for label, best in best_by_label.items():
            key = (camera_id, label)
            if motion_required and label in motion_required and not self._has_required_motion(key, best, motion_min_pixels):
                self._stable_hits[key] = 0
                continue
            self._stable_hits[key] = self._stable_hits.get(key, 0) + 1
            if self._stable_hits[key] < stable_frames:
                continue
            if now - self._last_event.get(key, 0.0) < cooldown:
                continue
            eligible.append((label, best))

        if not eligible:
            return

        label, best = max(eligible, key=lambda item: float(item[1]["confidence"]))
        self._last_event[(camera_id, label)] = now
        self._last_camera_event[camera_id] = now
        self._reset_other_stable_hits(camera_id, label)
        annotated = self._annotate(frame, detections)
        self._emit_activity(camera_id)  # an event always shows the alarm frame
        self._emit_detected(
            DetectionResult(
                camera_id=camera_id,
                camera_name=camera_name,
                label=label,
                confidence=float(best["confidence"]),
                detections=detections,
                annotated_frame=annotated,
                timestamp=time.time(),
            )
        )

    def _track_activity(self, camera_id: int, best_by_label: dict[str, dict[str, Any]]) -> bool:
        """True while something is detected by the same rules as for an event
        (stable frames, motion of vehicles), but without the cooldowns."""
        stable_frames = max(1, int(self.config.get("stable_frames", 2)))
        motion_required = set(self.config.get("motion_required_classes") or [])
        min_pixels = max(0.0, float(self.config.get("motion_min_pixels", 12.0)))
        for key in self._activity_hits:
            if key[0] == camera_id and key[1] not in best_by_label:
                self._activity_hits[key] = max(0, self._activity_hits[key] - 1)
        active = False
        for label, best in best_by_label.items():
            key = (camera_id, label)
            if label in motion_required and not self._has_required_motion(
                    key, best, min_pixels, self._activity_box):
                self._activity_hits[key] = 0
                continue
            # Limited, so that a long visit does not outweigh later empty pictures.
            self._activity_hits[key] = min(stable_frames, self._activity_hits.get(key, 0) + 1)
            active = active or self._activity_hits[key] >= stable_frames
        return active

    def _forget_activity(self, camera_id: int):
        for state in (self._activity_hits, self._activity_box):
            for key in [key for key in state if key[0] == camera_id]:
                del state[key]

    def _decay_stable_hits(self, camera_id: int):
        for key in list(self._stable_hits.keys()):
            if key[0] == camera_id:
                self._stable_hits[key] = max(0, self._stable_hits[key] - 1)

    def _reset_stable_hits(self, camera_id: int):
        for key in list(self._stable_hits.keys()):
            if key[0] == camera_id:
                self._stable_hits[key] = 0

    def _reset_other_stable_hits(self, camera_id: int, active_label: str):
        for key in list(self._stable_hits.keys()):
            if key[0] == camera_id and key[1] != active_label:
                self._stable_hits[key] = 0

    def _has_required_motion(self, key: tuple[int, str], detection: dict[str, Any], min_pixels: float,
                             boxes: dict[tuple[int, str], tuple[float, float]] | None = None) -> bool:
        boxes = self._last_motion_box if boxes is None else boxes
        x1, y1, x2, y2 = detection["box"]
        center = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        previous = boxes.get(key)
        boxes[key] = center
        if previous is None:
            return False
        return math.hypot(center[0] - previous[0], center[1] - previous[1]) >= min_pixels

    def _annotate(self, frame, detections: list[dict[str, Any]]):
        annotated = frame.copy()
        for detection in detections:
            x1, y1, x2, y2 = detection["box"]
            label = detection["label"]
            confidence = detection["confidence"]
            cv2.rectangle(annotated, (x1, y1), (x2, y2), (0, 200, 255), 2)
            text = f"{label} {confidence:.2f}"
            cv2.putText(
                annotated,
                text,
                (x1, max(20, y1 - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 200, 255),
                2,
                cv2.LINE_AA,
            )
        return annotated
