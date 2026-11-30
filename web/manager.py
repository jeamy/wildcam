"""Cameras, streams, detection and settings of the web service.

Everything here runs on the asyncio event loop. Worker threads only hand over
results through ``_post()``; a stream thread keeps just its newest frame, so a
slow browser never makes frames pile up in memory.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import cv2

import i18n
from camera_entries import (
    discovered_camera_entry,
    event_clip_timing,
    has_split_lenses,
    is_battery_entry,
    manual_camera_entry,
)
from camera_utils import (
    camera_hosts,
    find_matching_camera,
    is_proxy_stream_url,
    is_reolink_camera,
    normalize_reolinkproxy_camera,
)
from config import load_config_data
from detection_core import (
    DEFAULT_DETECTION_CONFIG,
    activity_hold_seconds,
    KNOWN_YOLO_WEIGHTS,
    default_model_dir,
    prepare_model_path,
)
from i18n import tr
from notifications import DEFAULT_EMAIL_CONFIG, send_detection_email
from proxy_status import check_proxy_streams
from ptz import (
    DIRECTIONS,
    PtzController,
    backend_for_camera,
    camera_has_ptz,
    detect_ptz,
    needs_ptz_detection,
)
from reolinkproxy_manager import ENV_FILENAME, ProxyConfigError, build_env_lines
from sysstats import NetworkMonitor, format_bytes, process_memory_bytes

from .auth import write_private
from .cameras import build_url, check_network, check_stream_url, public_camera, redact
from .workers import DetectionThread, DiscoveryThread, StreamThread

# A stream nobody needs any more (no viewer, recording or detection) stops after
# this time. Long enough for a page reload, short enough for battery cameras.
GRACE_SECONDS = 30.0
# The browser repeats a held PTZ direction every 0.4 s; without it the camera stops.
PTZ_DEADMAN_SECONDS = 1.5
# Recording stops and cannot start below this free space.
MIN_FREE_BYTES = 2 * 1024 ** 3
PROXY_STATUS_SECONDS = 60.0
MODEL_RETRY_DELAYS = (30, 120, 300)
MAX_VIEWS = 40
MAX_INFLIGHT = 2
WIDTHS = (320, 480, 640, 960, 1280, 1920, 2560)
HALVES = {"full": 0, "upper": 1, "lower": 2}
JPEG_QUALITY = {"low": 50, "medium": 70, "high": 85}
FILE_KINDS = {"recordings": "", "snapshots": "snapshots", "events": "events"}
FILE_SUFFIXES = (".avi", ".mp4", ".jpg")
MAX_FILES = 500  # listed per folder, and deleted at once


def safe_name(value) -> str:
    return "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(value))


def number(value, low, high, kind=float):
    value = kind(value)
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"Value out of range ({low} to {high})")
    return value


def text(value, limit=200) -> str:
    value = str(value or "").strip()
    if len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid text")
    return value


def text_list(value, limit=100) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError("Invalid list")
    return [item for item in (text(v) for v in value) if item]


def parse_crop(value):
    """Relative (x, y, width, height) or None for the whole picture."""
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError("Invalid crop")
    x, y, w, h = (round(number(v, 0.0, 1.0), 4) for v in value)
    w, h = max(0.01, w), max(0.01, h)
    if w >= 1 and h >= 1:
        return None
    return min(x, 1 - w), min(y, 1 - h), w, h


def render(frame, half: str, crop, width: int, quality: int) -> tuple[bytes, int, int]:
    """Cut the lens and the zoomed region out of the full frame, scale down, encode."""
    if half != "full":
        middle = frame.shape[0] // 2
        frame = frame[:middle] if half == "upper" else frame[middle:]
    if crop is not None:
        rows, cols = frame.shape[:2]
        x, y, w, h = crop
        left, top = min(cols - 1, int(x * cols)), min(rows - 1, int(y * rows))
        frame = frame[top:top + max(1, round(h * rows)), left:left + max(1, round(w * cols))]
    rows, cols = frame.shape[:2]
    if cols > width:
        frame = cv2.resize(frame, (width, max(1, round(rows * width / cols))), interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG encoding failed")
    return data.tobytes(), frame.shape[1], frame.shape[0]


class View:
    """One picture in a browser. At most MAX_INFLIGHT frames are unacknowledged,
    which adapts the frame rate to the viewer's line without adding delay."""

    def __init__(self, view_id: int):
        self.id = view_id
        self.spec = None
        self.sent = None
        self.last_sent = 0.0
        self.inflight = 0

    def update(self, spec: tuple):
        if spec != self.spec:
            self.spec = spec
            self.sent = None
            self.last_sent = 0.0


class Client:
    def __init__(self, token: str):
        self.token = token
        self.watch: set[int] = set()
        self.views: dict[int, View] = {}
        self.wake = asyncio.Event()
        self.messages: list[str] = []
        self.overflow = False
        self.ptz_camera: int | None = None
        self.ptz_deadline = 0.0

    def send(self, message: dict):
        if len(self.messages) >= 500:
            self.overflow = True
        else:
            self.messages.append(json.dumps(message))
        self.wake.set()


class Manager:
    def __init__(self, data_dir: Path, recordings_dir: Path):
        self.config_path = data_dir / "camera_config.json"
        self.proxy_env_path = data_dir / ENV_FILENAME
        self.recordings_dir = recordings_dir
        self.loop: asyncio.AbstractEventLoop | None = None
        self.encoder = ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2), thread_name_prefix="jpeg")
        self.jobs = ThreadPoolExecutor(max_workers=8, thread_name_prefix="job")
        self.clients: set[Client] = set()
        self.threads: dict[int, StreamThread] = {}
        self.status: dict[int, dict] = {}
        self.proxy_status: dict[int, str] = {}
        self.paused: set[int] = set()   # stopped by hand although detection is on
        self.failed: set[int] = set()   # gave up by itself (e.g. wrong V380 password)
        self.last_held: dict[int, float] = {}
        self.restart: set[int] = set()  # settings changed, keep no grace time
        self.detection: DetectionThread | None = None
        self.detection_attempt = 0
        self.detection_retry_at = 0.0
        self.alarms: dict[int, float] = {}  # cameras with a blinking frame, and until when
        self.ptz_controllers: dict[int, PtzController] = {}
        self.discovery: DiscoveryThread | None = None
        self.discovery_auth = ("", "")
        self.found: dict[str, dict] = {}
        self.network = NetworkMonitor()
        self.model_test_running = False
        self._proxy_pending: set[int] = set()
        self._ticker: asyncio.Task | None = None
        self._last_disk_check = 0.0
        self._last_proxy_check = 0.0
        self._ticks = 0
        self._load()

    # ------------------------------------------------------------------ setup

    def _load(self):
        config, fixed = load_config_data(str(self.config_path))
        if config is None:
            config, fixed = {"cameras": [], "next_camera_id": 1, "language": "de", "order_custom": False,
                             "detection": dict(DEFAULT_DETECTION_CONFIG),
                             "email": dict(DEFAULT_EMAIL_CONFIG)}, True
        self.config = config
        # The storage place is the container's mount, not a path from another machine.
        self.config["recording_path"] = str(self.recordings_dir)
        self.config.pop("snapshot_path", None)
        detection = self.config["detection"]
        detection.update(recording_path=str(self.recordings_dir),
                         model_dir=str(default_model_dir(str(self.recordings_dir))))
        detection["model"] = Path(str(detection.get("model") or DEFAULT_DETECTION_CONFIG["model"])).name
        i18n.set_language(self.config.get("language", "de"))
        for folder in FILE_KINDS.values():
            (self.recordings_dir / folder).mkdir(parents=True, exist_ok=True)
        if fixed:
            self.save()

    def save(self):
        write_private(self.config_path, json.dumps(self.config, indent=2) + "\n")

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.detect_missing_ptz()
        self.reconcile()
        self._ticker = asyncio.create_task(self._tick())

    async def stop(self):
        if self._ticker:
            self._ticker.cancel()
        if self.discovery:
            self.discovery.stop()
        if self.detection:
            self.detection.request_stop()
        for controller in self.ptz_controllers.values():
            controller.close()
        for controller in self.ptz_controllers.values():
            await self.run_job(controller._thread.join, 2)
        threads = list(self.threads.values())
        for thread in threads:
            thread.request_stop()
        deadline = time.monotonic() + 6
        while any(t.is_alive() for t in threads) and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        self.encoder.shutdown(wait=False, cancel_futures=True)
        self.jobs.shutdown(wait=False, cancel_futures=True)

    def _post(self, callback, *args):
        """Called by worker threads: run callback on the event loop."""
        try:
            self.loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            pass  # loop already closed

    def run_job(self, function, *args):
        return self.loop.run_in_executor(self.jobs, function, *args)

    async def _tick(self):
        while True:
            await asyncio.sleep(0.5)
            try:
                self._ticks += 1
                now = time.monotonic()
                self.reconcile()
                self._expire_alarms(now)
                for client in self.clients:
                    if client.ptz_camera is not None and now > client.ptz_deadline:
                        self.ptz_stop(client)
                if now - self._last_disk_check > 5:
                    self._last_disk_check = now
                    self._check_disk()
                if self.clients and now - self._last_proxy_check > PROXY_STATUS_SECONDS:
                    self._last_proxy_check = now
                    self.check_proxy()
                if self.clients and self._ticks % 4 == 0:
                    self._send_stats()
            except Exception as exc:
                print(f"tick failed: {redact(exc)}", flush=True)

    # --------------------------------------------------------------- messages

    def broadcast(self, message: dict):
        for client in self.clients:
            client.send(message)

    def notice(self, message: str, error: bool = False):
        self.broadcast({"type": "notice", "text": redact(message), "error": error})

    def broadcast_cameras(self):
        self.broadcast(self.cameras_message())

    def cameras_message(self) -> dict:
        return {"type": "cameras", "cameras": [public_camera(c) for c in self.config["cameras"]]}

    def status_message(self, cid: int) -> dict:
        thread = self.threads.get(cid)
        state = self.status.get(cid, {})
        return {"type": "status", "camera": cid,
                "running": thread is not None and not thread._stop_requested,
                "connected": bool(state.get("connected")) and thread is not None,
                "message": state.get("message", ""),
                "recording": bool(thread and thread.recording),
                "alarm": cid in self.alarms,
                "proxy": self.proxy_status.get(cid, "")}

    def broadcast_status(self, cid: int):
        self.broadcast(self.status_message(cid))

    def _send_stats(self):
        down, up = self.network.update()
        self.broadcast({
            "type": "stats",
            "memory": format_bytes(process_memory_bytes()),
            "down": format_bytes(down, per_second=True),
            "up": format_bytes(up, per_second=True),
            "total": format_bytes(self.network.total_received),
            "fps": {cid: round(t.measured_fps, 1) for cid, t in self.threads.items()
                    if not t._stop_requested},
        })

    # ---------------------------------------------------------------- clients

    def add_client(self, client: Client):
        self.clients.add(client)
        client.send(self.cameras_message())
        for camera in self.config["cameras"]:
            client.send(self.status_message(camera["id"]))
        if time.monotonic() - self._last_proxy_check > 5:
            self._last_proxy_check = time.monotonic()
            self.check_proxy()

    def remove_client(self, client: Client):
        self.ptz_stop(client)
        self.clients.discard(client)
        self.reconcile()

    def client_message(self, client: Client, message: dict):
        kind = message.get("type")
        if kind == "ack":
            view = client.views.get(message.get("view"))
            if view:
                view.inflight = max(0, view.inflight - 1)
                client.wake.set()
        elif kind == "watch":
            self._set_watch(client, message.get("cameras"))
        elif kind == "views":
            self._set_views(client, message.get("views"))
        elif kind == "ptz_move":
            self.ptz_move(client, int(message.get("camera")), str(message.get("direction")))
        elif kind == "ptz_keep":
            if client.ptz_camera is not None:
                client.ptz_deadline = time.monotonic() + PTZ_DEADMAN_SECONDS
        elif kind == "ptz_stop":
            self.ptz_stop(client)

    def _set_watch(self, client: Client, ids):
        if not isinstance(ids, list):
            raise ValueError("Invalid camera list")
        known = {c["id"] for c in self.config["cameras"]}
        watch = {int(i) for i in ids} & known
        for cid in watch - client.watch:  # a new watch is an explicit start
            self.paused.discard(cid)
            self.failed.discard(cid)
        client.watch = watch
        self.reconcile()

    def _set_views(self, client: Client, views):
        if not isinstance(views, list) or len(views) > MAX_VIEWS:
            raise ValueError("Too many views")
        updated = {}
        for item in views:
            view_id = int(number(item["id"], 0, 2 ** 31 - 1, int))
            half = item.get("half", "full")
            if half not in HALVES:
                raise ValueError("Invalid lens")
            wanted = number(item.get("width", 640), 1, 10000)
            width = next((w for w in WIDTHS if w >= wanted), WIDTHS[-1])
            spec = (int(item["camera"]), half, parse_crop(item.get("crop")), width,
                    JPEG_QUALITY.get(item.get("quality"), JPEG_QUALITY["medium"]),
                    number(item.get("fps", 10), 0.2, 25))
            view = client.views.get(view_id) or View(view_id)
            view.update(spec)
            updated[view_id] = view
        client.views = updated
        client.wake.set()

    async def pump(self, client: Client, ws):
        """The only sender of a WebSocket: queued messages first, then frames."""
        while not ws.closed:
            await client.wake.wait()
            client.wake.clear()
            if client.overflow:
                await ws.close(code=1013, message=b"too slow")
                return
            messages, client.messages = client.messages, []
            for message in messages:
                await ws.send_str(message)
            now = time.monotonic()
            due = []
            for view in client.views.values():
                cid, _half, _crop, _width, _quality, fps = view.spec
                thread = self.threads.get(cid)
                latest = getattr(thread, "latest", None)
                if latest is None or thread._stop_requested or view.inflight >= MAX_INFLIGHT:
                    continue
                if view.sent == (id(thread), latest[0]) or now - view.last_sent < 0.9 / view.spec[5]:
                    continue
                view.sent = (id(thread), latest[0])
                view.last_sent = now
                view.inflight += 1
                due.append((view, thread, latest, view.spec))
            results = await asyncio.gather(
                *(self._encode(thread, latest, spec) for _view, thread, latest, spec in due),
                return_exceptions=True)
            for (view, _thread, _latest, spec), result in zip(due, results):
                if isinstance(result, BaseException):
                    view.inflight = max(0, view.inflight - 1)
                    continue
                data, width, height = result
                header = (view.id.to_bytes(4, "big") + width.to_bytes(2, "big") + height.to_bytes(2, "big"))
                await ws.send_bytes(header + data)

    async def _encode(self, thread, latest, spec):
        """Viewers with the same picture share one encoding per frame."""
        seq, frame = latest
        _cid, half, crop, width, quality, _fps = spec
        if thread.encoded[0] != seq:
            thread.encoded = (seq, {})
        cache = thread.encoded[1]
        key = (half, crop, width, quality)
        if key not in cache:
            cache[key] = self.loop.run_in_executor(self.encoder, render, frame, half, crop, width, quality)
        return await asyncio.shield(cache[key])

    # ---------------------------------------------------------------- streams

    def camera(self, cid) -> dict:
        for camera in self.config["cameras"]:
            if camera["id"] == int(cid):
                return camera
        raise LookupError("Unknown camera")

    def _held(self, camera: dict) -> bool:
        cid = camera["id"]
        thread = self.threads.get(cid)
        return (any(cid in client.watch for client in self.clients)
                or bool(thread and thread.recording)
                or (bool(camera.get("detection_enabled")) and cid not in self.paused))

    def reconcile(self):
        """Start and stop threads so that exactly the needed streams run."""
        if self.loop is None:
            return
        now = time.monotonic()
        cameras = {c["id"]: c for c in self.config["cameras"]}
        for cid, thread in list(self.threads.items()):
            if thread.is_alive():
                continue
            del self.threads[cid]
            if not thread._stop_requested:
                self.failed.add(cid)
            elif cid in self.status:
                self.status[cid] = {"connected": False, "message": tr("camera.status.stopped")}
            self.broadcast_status(cid)
        for cid, thread in list(self.threads.items()):
            if cid not in cameras and not thread._stop_requested:
                thread.request_stop()
        for cid, camera in cameras.items():
            thread = self.threads.get(cid)
            held = self._held(camera)
            if held:
                self.last_held[cid] = now
            in_grace = thread is not None and now - self.last_held.get(cid, -GRACE_SECONDS) < GRACE_SECONDS
            wanted = cid not in self.failed and (held or in_grace)
            if thread is None:
                self.restart.discard(cid)
                if wanted and held:
                    self._start_thread(camera)
            elif not thread._stop_requested and (not wanted or cid in self.restart):
                thread.request_stop()
                self.broadcast_status(cid)
        self._reconcile_detection(now)

    def _start_thread(self, camera: dict):
        cid = camera["id"]
        thread = StreamThread(camera, is_reolink=is_reolink_camera(camera),
                              prebuffer_seconds=self._prebuffer(camera),
                              on_frame=self._frame_from_thread, on_status=self._status_from_thread)
        thread.camera_name = camera.get("name", str(cid))
        thread.detect = bool(camera.get("detection_enabled"))
        thread.latest = None
        thread.encoded = (None, None)
        thread.notified = False
        thread.seq = 0
        self.threads[cid] = thread
        self.status[cid] = {"connected": False, "message": tr("camera.preview.waiting")}
        thread.start()
        self.broadcast_status(cid)

    def _frame_from_thread(self, thread, frame):
        thread.seq += 1
        thread.latest = (thread.seq, frame)
        detection = self.detection
        if thread.detect and detection is not None:
            detection.submit_frame(thread.camera_id, thread.camera_name, frame)
        if not thread.notified:
            thread.notified = True
            self._post(self._on_frame, thread)

    def _on_frame(self, thread):
        thread.notified = False
        for client in self.clients:
            if any(view.spec[0] == thread.camera_id for view in client.views.values()):
                client.wake.set()

    def _status_from_thread(self, thread, connected, message):
        self._post(self._on_status, thread, connected, redact(message))

    def _on_status(self, thread, connected, message):
        if self.threads.get(thread.camera_id) is not thread or thread._stop_requested:
            return
        self.status[thread.camera_id] = {"connected": connected, "message": message}
        if not connected:
            thread.latest = None
            self.alarms.pop(thread.camera_id, None)
        self.broadcast_status(thread.camera_id)

    def stop_stream(self, cid: int):
        """Stop for everybody, like the desktop app's stop button."""
        self.camera(cid)
        for client in self.clients:
            if cid in client.watch:
                client.watch.discard(cid)
        self.paused.add(cid)
        self.last_held.pop(cid, None)
        thread = self.threads.get(cid)
        if thread:
            thread.request_stop()
        self.broadcast({"type": "stopped", "camera": cid})
        self.reconcile()
        self.broadcast_status(cid)

    def _restart_stream(self, cid: int):
        self.failed.discard(cid)
        self._drop_ptz(cid)
        if cid in self.threads:
            self.restart.add(cid)
        self.reconcile()

    # ------------------------------------------------- recording and pictures

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.recordings_dir).free

    def _check_disk(self):
        recording = [cid for cid, t in self.threads.items() if t.recording]
        if recording and self.free_bytes() < MIN_FREE_BYTES:
            for cid in recording:
                self.threads[cid].stop_recording()
                self.broadcast_status(cid)
            self.notice(tr("web.disk_full"), error=True)

    async def set_recording(self, cid: int, enabled: bool):
        self.camera(cid)
        thread = self.threads.get(cid)
        if thread is None or thread._stop_requested:
            raise ValueError(tr("status.no_image"))
        if not enabled:
            await self.run_job(thread.stop_recording)
        elif not thread.recording:
            if self.free_bytes() < MIN_FREE_BYTES:
                raise ValueError(tr("web.disk_full"))
            if thread.latest is None:
                raise ValueError(tr("status.no_image"))
            filename = await self.run_job(thread.start_recording, str(self.recordings_dir))
            if not filename and not thread.recording:
                raise ValueError(tr("web.recording_failed"))
            if thread._stop_requested:  # stopped meanwhile; leave no open file behind
                await self.run_job(thread.stop_recording)
            elif filename:
                self.notice(tr("status.recording", name=os.path.basename(filename)))
        self.reconcile()
        self.broadcast_status(cid)

    async def snapshot(self, cid: int) -> str:
        camera = self.camera(cid)
        latest = getattr(self.threads.get(cid), "latest", None)
        if latest is None:
            raise ValueError(tr("status.no_image"))
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"{safe_name(camera.get('name', ''))}_{cid}_{stamp}.jpg"
        path = self.recordings_dir / "snapshots" / name
        if not await self.run_job(cv2.imwrite, str(path), latest[1]):
            raise ValueError(tr("web.snapshot_failed"))
        self.notice(tr("status.snapshot_saved", name=name))
        return name

    def list_files(self, kind: str) -> list[dict]:
        folder = self.recordings_dir / FILE_KINDS[kind]
        entries = []
        with os.scandir(folder) as scan:
            for entry in scan:
                if entry.name.lower().endswith(FILE_SUFFIXES) and entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    entries.append({"name": entry.name, "size": info.st_size, "time": int(info.st_mtime)})
        entries.sort(key=lambda e: e["time"], reverse=True)
        return entries[:MAX_FILES]

    def file_path(self, kind: str, name: str) -> Path:
        if kind not in FILE_KINDS or name != os.path.basename(name) or name.startswith(".") \
                or not name.lower().endswith(FILE_SUFFIXES):
            raise LookupError("Unknown file")
        path = self.recordings_dir / FILE_KINDS[kind] / name
        if path.is_symlink() or not path.is_file():
            raise LookupError("Unknown file")
        return path

    async def delete_files(self, kind: str, names) -> dict:
        if kind not in FILE_KINDS:
            raise LookupError("Unknown folder")
        if not isinstance(names, list) or not 0 < len(names) <= MAX_FILES \
                or not all(isinstance(name, str) for name in names):
            raise ValueError("Invalid file list")
        return await self.run_job(self._delete_files, kind, names, list(self.threads.values()))

    def _delete_files(self, kind: str, names: list[str], threads: list) -> dict:
        """Runs in a job thread. Deleting an open file would work, but lose the
        recording, so those are left alone."""
        writing = {os.path.realpath(name) for thread in threads for name in thread.files_being_written()}
        result: dict[str, list[str]] = {"deleted": [], "busy": [], "failed": []}
        for name in dict.fromkeys(names):
            try:
                path = self.file_path(kind, name)
                if os.path.realpath(path) in writing:
                    result["busy"].append(name)
                    continue
                path.unlink()
                result["deleted"].append(name)
            except (LookupError, FileNotFoundError):
                continue  # already gone, or not one of our files
            except (OSError, ValueError) as exc:
                print(f"could not delete a file: {type(exc).__name__}", flush=True)
                result["failed"].append(name)
        return result

    # -------------------------------------------------------------- detection

    def _prebuffer(self, camera: dict) -> float:
        if not camera.get("detection_enabled"):
            return 0.0
        _clip, pre, _post = event_clip_timing(self.config["detection"])
        return pre + 1.0 if pre > 0 else 0.0

    def _reconcile_detection(self, now: float):
        needed = any(c.get("detection_enabled") for c in self.config["cameras"])
        worker = self.detection
        if worker is not None and not worker.is_alive():
            self.detection = worker = None
            delay = MODEL_RETRY_DELAYS[min(self.detection_attempt, len(MODEL_RETRY_DELAYS) - 1)]
            self.detection_attempt += 1
            self.detection_retry_at = now + delay
            if needed:
                self.notice(tr("status.model_retry_scheduled", seconds=delay), error=True)
        if needed and worker is None and now >= self.detection_retry_at:
            self.detection = DetectionThread(dict(self.config["detection"]),
                                             on_detected=self._detected_from_thread,
                                             on_activity=self._activity_from_thread,
                                             on_status=self._detection_status_from_thread)
            self.detection.start()
        elif not needed and worker is not None:
            worker.request_stop()
            self.detection = None
            self.notice(tr("status.detection_stopped"))

    def _detection_status_from_thread(self, worker, message):
        self._post(self._on_detection_status, worker, message)

    def _on_detection_status(self, worker, message):
        if worker is not self.detection:
            return
        failed = "fehlgeschlagen" in message or "Fehler" in message
        if message.startswith("Objekterkennung aktiv"):
            self.detection_attempt = 0
        print(redact(message), flush=True)
        self.notice(message, error=failed)

    def _detected_from_thread(self, worker, event):
        self._post(self._on_detected, worker, event)

    def _on_detected(self, worker, event):
        if worker is not self.detection:
            return
        self.notice(tr("status.detection_event", label=event.label, camera=event.camera_name,
                       confidence=f"{event.confidence:.2f}"))
        self.run_job(self._save_event, event, self.threads.get(event.camera_id),
                     dict(self.config["detection"]), dict(self.config["email"]))

    def _activity_from_thread(self, worker, cid):
        self._post(self._on_activity, worker, cid)

    def _on_activity(self, worker, cid):
        thread = self.threads.get(cid)
        if (worker is not self.detection or thread is None or thread._stop_requested or not thread.detect
                or not self.status.get(cid, {}).get("connected")):
            return
        new = cid not in self.alarms
        self.alarms[cid] = time.monotonic() + activity_hold_seconds(self.config["detection"])
        if new:
            self.broadcast_status(cid)

    def _expire_alarms(self, now: float):
        for cid, until in list(self.alarms.items()):
            thread = self.threads.get(cid)
            if now >= until or thread is None or thread._stop_requested:
                del self.alarms[cid]
                self.broadcast_status(cid)

    def _save_event(self, event, thread, detection: dict, email: dict):
        """Snapshot, clip and mail; runs in a job thread."""
        try:
            if self.free_bytes() < MIN_FREE_BYTES:
                self._post(self.notice, tr("web.disk_full"), True)
                return
            stamp = datetime.fromtimestamp(event.timestamp).strftime("%Y%m%d_%H%M%S")
            snapshot = str(self.recordings_dir / "snapshots" / (
                f"detect_{safe_name(event.camera_name)}_{event.camera_id}_{safe_name(event.label)}_{stamp}.jpg"))
            cv2.imwrite(snapshot, event.annotated_frame)
            clip = None
            if thread is not None and not thread._stop_requested:
                clip_seconds, pre, post = event_clip_timing(detection)
                clip = thread.start_event_clip(
                    str(self.recordings_dir / "events"), event.label, camera_name=event.camera_name,
                    pre_seconds=pre, post_seconds=post, max_seconds=clip_seconds)
            if email.get("enabled"):
                values = {"label": event.label, "camera": event.camera_name,
                          "confidence": f"{event.confidence:.2f}"}
                lines = [tr("email.detection.body", **values), "", f"Snapshot: {os.path.basename(snapshot)}"]
                if clip:
                    lines.append(f"Clip: {os.path.basename(clip)}")
                subject = tr("email.detection.subject", label=event.label, camera=event.camera_name)
                send_detection_email(email, subject, "\n".join(lines), snapshot)
        except Exception as exc:
            print(f"detection event failed: {redact(exc)}", flush=True)
            self._post(self.notice, str(exc), True)

    def set_detection(self, cid: int, enabled: bool):
        camera = self.camera(cid)
        camera["detection_enabled"] = enabled
        self.save()
        if enabled:
            self.paused.discard(cid)
            self.failed.discard(cid)
            self.detection_attempt, self.detection_retry_at = 0, 0.0
        thread = self.threads.get(cid)
        if thread:
            thread.detect = enabled
            thread.set_prebuffer_seconds(self._prebuffer(camera))
        if not enabled and self.alarms.pop(cid, None) is not None:
            self.broadcast_status(cid)
        self.reconcile()
        self.broadcast_cameras()

    def update_detection(self, data: dict):
        # A .pt file is unpickled when it is loaded, so the page cannot name any path.
        model = text(data["model"])
        local = default_model_dir(str(self.recordings_dir)) / model
        if model not in KNOWN_YOLO_WEIGHTS and (
                model != os.path.basename(model) or not model.endswith(".pt") or not local.is_file()):
            raise ValueError(tr("web.unknown_model"))
        if data["device"] not in ("auto", "cuda", "cpu"):
            raise ValueError("Invalid device")
        updated = {
            "model": model,
            "device": data["device"],
            "imgsz": number(data["imgsz"], 320, 1536, int),
            "confidence": number(data["confidence"], 0.05, 0.95),
            "analysis_fps_per_camera": number(data["analysis_fps_per_camera"], 0.2, 15),
            "cooldown_seconds": number(data["cooldown_seconds"], 0, 3600, int),
            "event_suppress_seconds": number(data["event_suppress_seconds"], 0, 600, int),
            "event_clip_seconds": number(data["event_clip_seconds"], 1, 180, int),
            "motion_min_pixels": number(data["motion_min_pixels"], 0, 200),
            "classes": text_list(data["classes"]),
            "motion_required_classes": text_list(data["motion_required_classes"]),
        }
        self.config["detection"].update(updated)
        self.save()
        for camera in self.config["cameras"]:
            thread = self.threads.get(camera["id"])
            if thread:
                thread.set_prebuffer_seconds(self._prebuffer(camera))
        if self.detection is not None:  # take over the new settings
            self.detection.request_stop()
            self.detection = None
        self.detection_attempt, self.detection_retry_at = 0, 0.0
        self.reconcile()

    async def test_model(self) -> str:
        if self.model_test_running:
            raise ValueError(tr("status.model_test_running"))
        self.model_test_running = True
        try:
            detection = self.config["detection"]
            path = await self.run_job(prepare_model_path, detection["model"], detection["model_dir"])
            return tr("status.model_test_ok", path=path)
        except Exception as exc:
            raise ValueError(tr("status.model_test_failed", error=exc)) from exc
        finally:
            self.model_test_running = False

    # ------------------------------------------------------------------ email

    def update_email(self, data: dict):
        current = self.config["email"]
        host = text(data["smtp_host"])
        port = number(data["smtp_port"], 1, 65535, int)
        use_tls = bool(data["use_tls"])
        password = str(data.get("smtp_password") or "")
        if not password and current.get("smtp_password"):
            same = (host, port) == (current.get("smtp_host"), int(current.get("smtp_port") or 0))
            if not same or (current.get("use_tls", True) and not use_tls):
                raise ValueError(tr("web.smtp_password_again"))
            password = current["smtp_password"]
        self.config["email"] = {
            "enabled": bool(data["enabled"]), "smtp_host": host, "smtp_port": port,
            "smtp_username": text(data["smtp_username"]), "smtp_password": password,
            "use_tls": use_tls, "from": text(data["from"]), "to": text_list(data["to"], 20)}
        self.save()

    async def test_email(self) -> str:
        email = dict(self.config["email"])
        try:
            await self.run_job(lambda: send_detection_email(
                email, tr("email.test.subject"), tr("email.test.body"), require_enabled=False))
        except Exception as exc:
            raise ValueError(tr("status.email_test_failed", error=exc)) from exc
        return tr("status.email_test_sent")

    def public_settings(self) -> dict:
        email = dict(self.config["email"])
        email["has_password"] = bool(email.pop("smtp_password", ""))
        detection = {k: v for k, v in self.config["detection"].items()
                     if k not in ("recording_path", "model_dir")}
        return {"detection": detection, "email": email, "language": self.config.get("language", "de"),
                "models": sorted(KNOWN_YOLO_WEIGHTS)}

    def set_language(self, language: str):
        if language not in i18n.TRANSLATIONS:
            raise ValueError("Unknown language")
        self.config["language"] = language
        i18n.set_language(language)
        self.save()

    # ---------------------------------------------------------------- cameras

    def _next_id(self) -> int:
        used = [c["id"] for c in self.config["cameras"]]
        cid = max([int(self.config.get("next_camera_id") or 1), *(i + 1 for i in used)])
        self.config["next_camera_id"] = cid + 1
        return cid

    def _check_unused(self, url: str, except_id=None):
        # Duplicates would be dropped when the file is loaded again.
        if any(c.get("url") == url and c["id"] != except_id for c in self.config["cameras"]):
            raise ValueError(tr("web.duplicate_camera"))

    def add_camera(self, data: dict) -> dict:
        url = check_stream_url(data["url"]) if data.get("url") else build_url(data["connection"])
        entry = manual_camera_entry(self._next_id(), url, text(data.get("name")), text(data.get("uid")))
        entry["model"] = text(data.get("model"))
        self._check_unused(entry["url"])
        self.config["cameras"].append(entry)
        self._cameras_changed()
        self.detect_missing_ptz([entry["id"]])
        return public_camera(entry)

    def edit_camera(self, cid: int, data: dict) -> dict:
        camera = self.camera(cid)
        updated = dict(camera)
        updated["name"] = text(data.get("name")) or camera.get("name", "")
        updated["uid"] = text(data.get("uid"))
        updated["model"] = text(data.get("model"))
        if data.get("url"):
            updated["url"] = check_stream_url(data["url"])
        elif data.get("connection"):
            if is_proxy_stream_url(camera.get("url", "")):
                raise ValueError(tr("web.proxy_edit"))
            updated["url"] = build_url(data["connection"], camera.get("url", ""))
        normalize_reolinkproxy_camera(updated)
        url_changed = updated["url"] != camera.get("url")
        self._check_unused(updated["url"], cid)
        if url_changed and not is_proxy_stream_url(updated["url"]):
            updated.pop("proxy", None)
        if url_changed and not camera.get("ptz_manual"):
            for key in ("ptz", "ptz_backend", "onvif_url"):
                updated.pop(key, None)
        if "ptz" in data and bool(data["ptz"]) != camera_has_ptz(camera):
            updated["ptz"], updated["ptz_manual"] = bool(data["ptz"]), True
        split_changed = has_split_lenses(updated) != has_split_lenses(camera)
        name_changed = updated["name"] != camera.get("name")
        camera.clear()
        camera.update(updated)
        self._cameras_changed()
        if url_changed or split_changed:
            self._restart_stream(cid)
        else:
            self._drop_ptz(cid)
        if name_changed and cid in self.threads:
            self.threads[cid].camera_name = camera["name"]
        self.detect_missing_ptz([cid])
        return public_camera(camera)

    def remove_cameras(self, ids: set[int]):
        self.config["cameras"] = [c for c in self.config["cameras"] if c["id"] not in ids]
        for cid in ids:
            self._drop_ptz(cid)
            for client in self.clients:
                client.watch.discard(cid)
            for state in (self.paused, self.failed, self.restart):
                state.discard(cid)
            self.last_held.pop(cid, None)
            self.status.pop(cid, None)
            self.proxy_status.pop(cid, None)
        self._cameras_changed()
        self.reconcile()

    def reorder(self, ids: list):
        by_id = {c["id"]: c for c in self.config["cameras"]}
        ids = [int(i) for i in ids]
        if sorted(ids) != sorted(by_id):
            raise ValueError("The camera list has changed")
        self.config["cameras"] = [by_id[i] for i in ids]
        self.config["order_custom"] = True
        self._cameras_changed()

    def _cameras_changed(self):
        self.save()
        self.broadcast_cameras()

    # -------------------------------------------------------------------- PTZ

    def detect_missing_ptz(self, ids=None):
        for camera in self.config["cameras"]:
            if (ids is None or camera["id"] in ids) and needs_ptz_detection(camera):
                threading.Thread(target=self._detect_ptz, args=(dict(camera),), daemon=True).start()

    def _detect_ptz(self, camera: dict):
        try:
            result = detect_ptz(camera)
        except Exception:
            result = None
        if result:
            self._post(self._on_ptz_detected, camera, result)

    def _on_ptz_detected(self, asked: dict, result: dict):
        try:
            camera = self.camera(asked["id"])
        except LookupError:
            return
        if camera.get("url") != asked.get("url") or camera.get("ptz_manual"):
            return
        camera.update(result)
        self._drop_ptz(camera["id"])
        self._cameras_changed()

    def _drop_ptz(self, cid: int):
        for client in self.clients:
            if client.ptz_camera == cid:
                self.ptz_stop(client)
        controller = self.ptz_controllers.pop(cid, None)
        if controller:
            controller.close()

    def _ptz_controller(self, camera: dict) -> PtzController:
        cid = camera["id"]
        if cid not in self.ptz_controllers:
            name = camera.get("name", str(cid))

            def video_client():
                thread = self.threads.get(cid)
                return thread.ptz_client() if thread is not None else None

            def on_error(message):
                self._post(self.notice, tr("ptz.error", name=name, error=message), True)

            self.ptz_controllers[cid] = PtzController(backend_for_camera(camera, video_client), on_error)
        return self.ptz_controllers[cid]

    def ptz_move(self, client: Client, cid: int, direction: str):
        camera = self.camera(cid)
        if direction not in DIRECTIONS or not camera_has_ptz(camera):
            raise ValueError("This camera cannot pan or tilt")
        if client.ptz_camera not in (None, cid):
            self.ptz_stop(client)
        client.ptz_camera = cid
        client.ptz_deadline = time.monotonic() + PTZ_DEADMAN_SECONDS
        self._ptz_controller(camera).move(direction)

    def ptz_stop(self, client: Client):
        cid, client.ptz_camera = client.ptz_camera, None
        controller = self.ptz_controllers.get(cid)
        if controller:
            controller.stop()

    # ------------------------------------------------------------ ReolinkProxy

    def check_proxy(self):
        targets = [(c["id"], c["url"]) for c in self.config["cameras"]
                   if is_proxy_stream_url(c.get("url", "")) and c["id"] not in self.threads
                   and c["id"] not in self._proxy_pending]
        self._proxy_pending.update(cid for cid, _url in targets)
        check_proxy_streams(targets, lambda cid, status: self._post(self._on_proxy_status, cid, status))

    def _on_proxy_status(self, cid: int, status: str):
        self._proxy_pending.discard(cid)
        self.proxy_status[cid] = status
        self.broadcast_status(cid)

    def write_proxy_config(self) -> int:
        try:
            lines, names = build_env_lines(self.config["cameras"])
        except ProxyConfigError as exc:
            if exc.reason == "incomplete":
                raise ValueError(tr("dialog.proxy_config.incomplete", cameras=", ".join(exc.cameras))) from exc
            raise ValueError(tr("dialog.proxy_config.none")) from exc
        write_private(self.proxy_env_path, "\n".join(lines))
        return len(names)

    # -------------------------------------------------------------- discovery

    def start_discovery(self, data: dict):
        if self.discovery is not None and self.discovery.is_alive() and self.discovery.running:
            raise ValueError(tr("web.scan_running"))
        network = check_network(data["network"])
        username, password = text(data.get("username")), str(data.get("password") or "")
        hosts = sorted({h for camera in self.config["cameras"] for h in camera_hosts(camera)})
        self.found = {}
        self.discovery_auth = (username, password)
        self.discovery = DiscoveryThread(
            network, username, password, hosts,
            on_found=lambda t, info: self._post(self._on_found, t, info),
            on_progress=lambda t, p, m: self._post(self._on_scan, t, {"progress": p, "message": redact(m)}),
            on_complete=lambda t, n: self._post(self._on_scan, t, {"progress": 100, "done": True, "count": n}))
        self.discovery.start()

    def stop_discovery(self):
        if self.discovery:
            self.discovery.stop()
            self.broadcast({"type": "scan", "progress": 100, "done": True, "count": len(self.found)})

    def _on_scan(self, thread, message: dict):
        if thread is self.discovery and (thread.running or message.get("done")):
            self.broadcast({"type": "scan", **message})

    def _on_found(self, thread, info: dict):
        if thread is not self.discovery or not info.get("ip"):
            return
        self.found[info["ip"]] = info
        match = find_matching_camera(info, self.config["cameras"])
        self.broadcast({"type": "found", "camera": {
            "ip": info["ip"], "name": info.get("name", ""), "model": info.get("model", ""),
            "manufacturer": info.get("manufacturer", ""), "ports": info.get("ports", []),
            "match": match.get("name", "") if match else ""}})

    def add_discovered(self, ips: list) -> dict:
        username, password = self.discovery_auth
        added, skipped = [], 0
        for ip in text_list(ips):
            info = self.found.get(ip)
            if info is None or find_matching_camera(info, self.config["cameras"]) is not None:
                skipped += 1
                continue
            entry = discovered_camera_entry(self._next_id(), info, username, password)
            if any(c.get("url") == entry["url"] for c in self.config["cameras"]):
                skipped += 1
                continue
            self.config["cameras"].append(entry)
            added.append(entry)
        if added:
            self._cameras_changed()
            self.detect_missing_ptz([c["id"] for c in added])
            self.check_proxy()
        return {"added": len(added), "skipped": skipped,
                "battery": [c["name"] for c in added if is_battery_entry(c)],
                "proxied": sum(1 for c in added if c.get("proxy")),
                "netvue": [c["name"] for c in added if c["url"].startswith("netvue://")]}
