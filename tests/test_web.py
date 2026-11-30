"""Web service tests. They need aiohttp and run in the image without Qt:
docker run --rm --network none -v "$PWD/tests:/app/tests:ro" wildcam-web:local python -m unittest tests.test_web
"""
import asyncio
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

try:
    from aiohttp import WSMsgType
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    raise unittest.SkipTest("aiohttp is not installed (web service only)") from None

from ptz import PtzController
from web import manager as manager_module
from web import server as server_module
from web.auth import LOCK_SECONDS, MAX_FAILURES, LoginLimiter, PasswordStore, Sessions, client_key
from web.cameras import build_url, check_network, check_stream_url, public_camera, redact
from web.manager import Client, Manager, parse_crop, render

RTSP = {"id": 1, "name": "Garden", "url": "rtsp://admin:s3cret@192.168.1.5:554/live", "uid": "",
        "ptz": True, "ptz_backend": "onvif"}
D57 = {"id": 2, "name": "D57", "url": "v380://admin:hidden@192.168.1.6:8800?device_id=123&quality=sd",
       "uid": "", "model": "D57", "ptz": True, "ptz_backend": "v380"}
CONFIG = {"cameras": [RTSP, D57], "language": "en",
          "email": {"enabled": True, "smtp_host": "mail.example", "smtp_port": 587,
                    "smtp_username": "me", "smtp_password": "mailsecret", "use_tls": True,
                    "from": "a@b", "to": ["c@d"]}}


class FakeThread(threading.Thread):
    """A stream thread without a camera."""

    def __init__(self, camera, *, is_reolink, prebuffer_seconds, on_frame, on_status):
        super().__init__(daemon=True)
        self.camera_id = camera["id"]
        self.url = camera["url"]
        self.on_frame, self.on_status = on_frame, on_status
        self.recording = False
        self.measured_fps = 5.0
        self._stop_requested = False
        self.gone = threading.Event()

    def run(self):
        self.gone.wait()

    def request_stop(self):
        self._stop_requested = True
        self.recording = False
        self.gone.set()

    def start_recording(self, _path):
        self.recording = True
        return "camera.avi"

    def stop_recording(self):
        self.recording = False

    def files_being_written(self):
        return getattr(self, "writing", [])

    def set_prebuffer_seconds(self, seconds):
        self.prebuffer = seconds

    def ptz_client(self):
        return None


class AuthTests(unittest.TestCase):
    def test_password_file(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PasswordStore(Path(folder))
            self.assertTrue(store.ensure())
            self.assertFalse(store.ensure())
            first = store.initial_path.read_text().strip()
            self.assertTrue(store.verify(first))
            self.assertNotIn(first, store.path.read_text())
            for path in (store.path, store.initial_path):
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with self.assertRaises(ValueError):
                store.set("short")
            store.set("a long password")
            self.assertFalse(store.initial_path.exists())
            self.assertTrue(store.verify("a long password"))
            for wrong in (first, "", None, 5, "x" * 10000):
                self.assertFalse(store.verify(wrong))

    def test_sessions_expire(self):
        now = [0.0]
        sessions = Sessions(lambda: now[0])
        token = sessions.create()
        self.assertTrue(sessions.valid(token))
        self.assertFalse(sessions.valid("other"))
        self.assertFalse(sessions.valid(None))
        now[0] = 8 * 24 * 3600
        self.assertFalse(sessions.valid(token))

    def test_limiter(self):
        now = [0.0]
        limiter = LoginLimiter(lambda: now[0])
        self.assertEqual([limiter.begin("a") for _ in range(MAX_FAILURES + 2)],
                         [True] * MAX_FAILURES + [False, False])
        self.assertTrue(limiter.begin("b"))
        now[0] = LOCK_SECONDS + 1
        self.assertTrue(limiter.begin("a"))

    def test_client_key(self):
        self.assertEqual(client_key("2001:db8::1"), client_key("2001:db8::ffff"))
        self.assertNotEqual(client_key("2001:db8::1"), client_key("2001:db8:0:1::1"))
        self.assertEqual(client_key("::ffff:10.0.0.1"), "10.0.0.1")
        self.assertEqual(client_key("nonsense"), "unknown")


class CameraTests(unittest.TestCase):
    def test_no_secrets_for_the_browser(self):
        netvue = {"id": 3, "name": "Orb", "url": "netvue://user:thekey@192.168.1.7:5555"}
        in_path = {"id": 4, "name": "Old", "url": "rtsp://192.168.1.8/user=a&password=inpath&x=1"}
        proxy = {"id": 5, "name": "P", "url": "rtsp://localhost:8554/P/mainStream",
                 "proxy": {"type": "reolinkproxy", "password": "proxypass", "battery": True}}
        sent = json.dumps([public_camera(c) for c in (RTSP, D57, netvue, in_path, proxy)])
        for secret in ("s3cret", "hidden", "thekey", "inpath", "proxypass"):
            self.assertNotIn(secret, sent)
        self.assertTrue(public_camera(D57)["split"])
        self.assertTrue(public_camera(proxy)["battery"])

    def test_redact(self):
        message = "HTTPSConnectionPool: /api.cgi?cmd=PtzCtrl&user=admin&password=pw1 rtsp://u:pw2@host/x"
        cleaned = redact(message)
        self.assertNotIn("pw1", cleaned)
        self.assertNotIn("pw2", cleaned)
        self.assertIn("host/x", cleaned)

    def test_password_is_kept_only_for_the_same_address(self):
        fields = {"type": "rtsp", "host": "192.168.1.5", "port": 554, "username": "admin", "path": "other"}
        self.assertEqual(build_url(fields, RTSP["url"]), "rtsp://admin:s3cret@192.168.1.5:554/other")
        for change in ({"host": "10.0.0.9"}, {"port": 555}, {"type": "netvue"}):
            with self.assertRaises(ValueError):
                build_url({**fields, **change}, RTSP["url"])
        moved = build_url({**fields, "host": "10.0.0.9", "password": "new#1"}, RTSP["url"])
        self.assertEqual(moved, "rtsp://admin:new%231@10.0.0.9:554/other")
        with self.assertRaises(ValueError):
            build_url({**fields, "path": "password=***"}, RTSP["url"])

    def test_v380_quality_is_kept(self):
        url = build_url({"type": "v380", "host": "192.168.1.6", "port": "8800", "username": "admin",
                         "device_id": "123"}, D57["url"])
        self.assertIn("quality=sd", url)
        self.assertIn("hidden", url)

    def test_urls_and_networks(self):
        for bad in ("file:///etc/passwd", "/etc/passwd", "concat:a|b", "http://host/x", "rtsp://", "",
                    "rtsp://host/a b", "v380://host?quality=bad"):
            with self.assertRaises(Exception, msg=bad):
                check_stream_url(bad)
        self.assertEqual(check_network("192.168.8.0/24"), "192.168.8.0/24")
        for bad in ("8.8.8.0/24", "10.0.0.0/8", "::1/128", "x"):
            with self.assertRaises(ValueError, msg=bad):
                check_network(bad)


class RenderTests(unittest.TestCase):
    def decode(self, result):
        import cv2
        data, width, height = result
        picture = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(picture.shape[:2], (height, width))
        return picture

    def test_lens_and_crop(self):
        frame = np.zeros((400, 600, 3), np.uint8)
        frame[200:, 300:] = 255
        self.assertLess(self.decode(render(frame, "upper", None, 1280, 85)).mean(), 2)
        lower = self.decode(render(frame, "lower", (0.5, 0.0, 0.5, 1.0), 1280, 85))
        self.assertEqual(lower.shape, (200, 300, 3))
        self.assertGreater(lower.mean(), 250)
        self.assertEqual(self.decode(render(frame, "full", None, 320, 85)).shape[:2], (213, 320))

    def test_crop_values(self):
        self.assertIsNone(parse_crop(None))
        self.assertIsNone(parse_crop([0, 0, 1, 1]))
        self.assertEqual(parse_crop([0.9, 0.9, 0.5, 0.5]), (0.5, 0.5, 0.5, 0.5))
        self.assertEqual(parse_crop([0, 0, 0, 0])[2:], (0.01, 0.01))
        for bad in ([1, 2], [0, 0, 2, 1], [0, 0, float("nan"), 1], "x"):
            with self.assertRaises((ValueError, TypeError)):
                parse_crop(bad)


class PtzControllerTests(unittest.TestCase):
    def test_stop_before_close_reaches_the_camera(self):
        entered, release = threading.Event(), threading.Event()
        backend = MagicMock(spec=["move", "stop"])
        backend.move.side_effect = lambda _direction: (entered.set(), release.wait(2))
        controller = PtzController(backend)
        controller.move("left")
        self.assertTrue(entered.wait(2))
        controller.stop()
        controller.close()
        release.set()
        controller._thread.join(2)
        backend.stop.assert_called_once_with()


class ServiceCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name) / "data"
        self.recordings = Path(folder.name) / "recordings"
        self.data.mkdir()
        self.recordings.mkdir()
        (self.data / "camera_config.json").write_text(json.dumps(CONFIG))
        self.ptz = MagicMock()
        for patcher in (patch.object(manager_module, "StreamThread", FakeThread),
                        patch.object(manager_module, "DetectionThread", self.fake_detection),
                        patch.object(manager_module, "PtzController", return_value=self.ptz),
                        patch.object(manager_module, "detect_ptz", return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def fake_detection(_config, **_callbacks):
        return MagicMock(is_alive=lambda: True)


class ManagerTests(ServiceCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = Manager(self.data, self.recordings)
        await self.manager.start()
        self.addAsyncCleanup(self.manager.stop)
        self.client = Client("token")
        self.manager.add_client(self.client)

    def watch(self, *ids, client=None):
        self.manager.client_message(client or self.client, {"type": "watch", "cameras": list(ids)})

    async def gone(self, thread):
        await asyncio.to_thread(thread.join, 2)
        self.manager.reconcile()

    async def test_streams_run_only_while_needed(self):
        self.assertEqual(self.manager.threads, {})
        self.watch(1)
        thread = self.manager.threads[1]
        second = Client("token2")
        self.manager.add_client(second)
        self.watch(1, client=second)
        self.assertIs(self.manager.threads[1], thread)
        self.manager.remove_client(self.client)
        self.manager.remove_client(second)
        self.assertFalse(thread._stop_requested)  # grace time for a reload
        self.manager.last_held[1] -= manager_module.GRACE_SECONDS + 1
        self.manager.reconcile()
        self.assertTrue(thread._stop_requested)
        await self.gone(thread)
        self.assertEqual(self.manager.threads, {})

    async def test_recording_keeps_the_stream(self):
        self.watch(1)
        thread = self.manager.threads[1]
        with self.assertRaises(ValueError):  # no picture yet
            await self.manager.set_recording(1, True)
        thread.latest = (1, np.zeros((4, 4, 3), np.uint8))
        await self.manager.set_recording(1, True)
        self.manager.remove_client(self.client)
        self.manager.last_held[1] -= 1000
        self.manager.reconcile()
        self.assertFalse(thread._stop_requested)
        with patch.object(self.manager, "free_bytes", return_value=10):
            self.manager._check_disk()
        self.assertFalse(thread.recording)

    async def test_stop_is_for_everybody_and_beats_detection(self):
        self.manager.set_detection(1, True)
        thread = self.manager.threads[1]
        self.watch(1)
        self.manager.stop_stream(1)
        self.assertTrue(thread._stop_requested)
        await self.gone(thread)
        self.assertNotIn(1, self.manager.threads)
        self.assertEqual(self.client.watch, set())
        self.watch(1)
        self.assertIn(1, self.manager.threads)
        self.assertTrue(json.loads((self.data / "camera_config.json").read_text())["cameras"][0]["detection_enabled"])

    async def test_alarm_while_something_is_detected(self):
        manager = self.manager
        manager.set_detection(1, True)
        thread = manager.threads[1]

        def alarm():
            return manager.status_message(1)["alarm"]

        def statuses():
            return sum('"status"' in message for message in self.client.messages)

        manager._on_activity(manager.detection, 1)  # not connected yet
        self.assertFalse(alarm())
        manager._on_status(thread, True, "ok")
        manager._on_activity(object(), 1)  # an old worker
        self.assertFalse(alarm())
        before = statuses()
        manager._on_activity(manager.detection, 1)
        manager._on_activity(manager.detection, 1)
        self.assertTrue(alarm())
        self.assertEqual(statuses(), before + 1)  # only changes are sent
        manager._expire_alarms(time.monotonic())
        self.assertTrue(alarm())
        manager._expire_alarms(time.monotonic() + 60)
        self.assertFalse(alarm())
        self.assertEqual(statuses(), before + 2)
        manager._on_activity(manager.detection, 1)
        manager._on_status(thread, False, "lost")
        self.assertFalse(alarm())
        manager._on_status(thread, True, "ok")
        manager._on_activity(manager.detection, 1)
        manager.set_detection(1, False)
        self.assertFalse(alarm())

    async def test_detection_thread_reports_activity(self):
        from web.workers import DetectionThread
        seen = []
        worker = DetectionThread({}, on_detected=None, on_status=None,
                                 on_activity=lambda *args: seen.append(args))
        worker._emit_activity(1)
        self.assertEqual(seen, [(worker, 1)])

    async def test_a_stream_that_gave_up_waits_for_a_new_start(self):
        self.watch(1)
        thread = self.manager.threads[1]
        thread.gone.set()
        await self.gone(thread)
        self.assertNotIn(1, self.manager.threads)
        self.manager.reconcile()
        self.assertNotIn(1, self.manager.threads)
        self.watch()
        self.watch(1)
        self.assertIn(1, self.manager.threads)

    async def test_a_new_address_restarts_the_stream(self):
        self.watch(1)
        old = self.manager.threads[1]
        self.manager.edit_camera(1, {"name": "Garden", "uid": "", "url": "rtsp://192.168.1.99/x"})
        self.assertTrue(old._stop_requested)
        await self.gone(old)
        self.assertIn("192.168.1.99", self.manager.threads[1].url)

    async def test_ptz_stops_without_a_sign_of_life(self):
        self.manager.client_message(self.client, {"type": "ptz_move", "camera": 1, "direction": "left"})
        self.ptz.move.assert_called_once_with("left")
        self.ptz.stop.assert_not_called()
        self.client.ptz_deadline = time.monotonic() - 1
        await asyncio.sleep(0.8)
        self.ptz.stop.assert_called_once_with()
        self.manager.client_message(self.client, {"type": "ptz_move", "camera": 1, "direction": "up"})
        self.manager.remove_client(self.client)
        self.assertEqual(self.ptz.stop.call_count, 2)

    async def test_settings_keep_secrets(self):
        self.assertNotIn("mailsecret", json.dumps(self.manager.public_settings()))
        email = {"enabled": True, "smtp_host": "mail.example", "smtp_port": 587, "smtp_username": "me",
                 "use_tls": True, "from": "x@y", "to": ["c@d"]}
        self.manager.update_email(email)
        self.assertEqual(self.manager.config["email"]["smtp_password"], "mailsecret")
        for change in ({"smtp_host": "evil.example"}, {"smtp_port": 25}, {"use_tls": False}):
            with self.assertRaises(ValueError):
                self.manager.update_email({**email, **change})
        detection = {**self.manager.public_settings()["detection"]}
        self.manager.update_detection(detection)
        for model in ("/tmp/evil.pt", "../evil.pt", "other.pt"):
            with self.assertRaises(ValueError):
                self.manager.update_detection({**detection, "model": model})

    async def test_files_stay_in_their_folders(self):
        (self.recordings / "a.avi").write_bytes(b"x")
        (self.data / "secret.jpg").write_bytes(b"x")
        (self.recordings / "link.jpg").symlink_to(self.data / "secret.jpg")
        self.assertEqual([f["name"] for f in self.manager.list_files("recordings")], ["a.avi"])
        self.assertTrue(self.manager.file_path("recordings", "a.avi"))
        for kind, name in (("recordings", "../data/secret.jpg"), ("recordings", "link.jpg"),
                           ("other", "a.avi"), ("recordings", "auth.json"), ("snapshots", "..")):
            with self.assertRaises(LookupError):
                self.manager.file_path(kind, name)

    async def test_delete_files(self):
        for name in ("a.avi", "b.avi", "open.avi", "keep.avi", "notes.txt"):
            (self.recordings / name).write_bytes(b"x")
        (self.recordings / "snapshots" / "a.avi").write_bytes(b"x")
        (self.recordings / "folder.avi").mkdir()
        (self.data / "secret.jpg").write_bytes(b"x")
        (self.recordings / "link.jpg").symlink_to(self.data / "secret.jpg")
        self.watch(1)
        self.manager.threads[1].writing = [str(self.recordings / "open.avi")]
        result = await self.manager.delete_files("recordings", [
            "a.avi", "a.avi", "b.avi", "open.avi", "gone.avi", "notes.txt", "folder.avi", "link.jpg",
            "../data/secret.jpg", "snapshots/a.avi", "..", ""])
        self.assertEqual(result, {"deleted": ["a.avi", "b.avi"], "busy": ["open.avi"], "failed": []})
        self.assertEqual({path.name for path in self.recordings.iterdir()} - {"snapshots", "events"},
                         {"open.avi", "keep.avi", "notes.txt", "folder.avi", "link.jpg"})
        self.assertTrue((self.data / "secret.jpg").exists())
        self.assertTrue((self.recordings / "snapshots" / "a.avi").exists())
        with patch.object(Path, "unlink", side_effect=PermissionError):
            result = await self.manager.delete_files("recordings", ["keep.avi"])
        self.assertEqual(result, {"deleted": [], "busy": [], "failed": ["keep.avi"]})
        with self.assertRaises(LookupError):
            await self.manager.delete_files("other", ["keep.avi"])
        for bad in ([], "keep.avi", [1], None, ["keep.avi"] * 501):
            with self.assertRaises(ValueError):
                await self.manager.delete_files("recordings", bad)
        self.assertTrue((self.recordings / "keep.avi").exists())

    async def test_open_recordings_and_clips_are_known(self):
        from stream_core import CameraStreamCore
        core = CameraStreamCore()
        core._init_stream(1, "rtsp://192.0.2.1/live", "", False, 0.0)
        self.assertEqual(core.files_being_written(), [])
        core.cap = MagicMock()
        core.cap.get.return_value = 25
        with patch("stream_core.cv2.VideoWriter") as writer:
            writer.return_value.isOpened.return_value = True
            recording = core.start_recording(str(self.recordings))
            clip = core.start_event_clip(str(self.recordings / "events"), "person")
            self.assertEqual(core.files_being_written(), [recording, clip])
            core.stop_recording()
            self.assertEqual(core.files_being_written(), [clip])
            core._release_event_writer_locked()
        self.assertEqual(core.files_being_written(), [])

    async def test_add_reorder_remove(self):
        added = self.manager.add_camera({"name": "New", "connection": {
            "type": "rtsp", "host": "192.168.1.20", "port": 554, "username": "u", "password": "p", "path": "x"}})
        self.assertEqual(added["id"], 3)
        with self.assertRaises(ValueError):
            self.manager.add_camera({"url": "rtsp://u:p@192.168.1.20:554/x"})
        self.manager.reorder([3, 1, 2])
        with self.assertRaises(ValueError):
            self.manager.reorder([1, 2])
        self.manager.remove_cameras({1})
        saved = json.loads((self.data / "camera_config.json").read_text())
        self.assertEqual([c["id"] for c in saved["cameras"]], [3, 2])
        self.assertEqual(stat.S_IMODE(os.stat(self.data / "camera_config.json").st_mode), 0o600)


class HttpTests(ServiceCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        app = server_module.create_app(self.data, self.recordings)
        self.manager = app[server_module.MANAGER]
        self.password = (self.data / "initial-password.txt").read_text().strip()
        self.http = TestClient(TestServer(app))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.origin = str(self.http.make_url("/")).rstrip("/")

    def post(self, path, data=None, **headers):
        return self.http.post(path, json=data or {}, headers={"Origin": self.origin, **headers})

    async def login(self):
        response = await self.post("/api/login", {"password": self.password})
        self.assertEqual(response.status, 200)
        return response

    async def test_everything_needs_a_session(self):
        for path in ("/ws", "/api/settings", "/api/files/recordings", "/api/files/recordings/a.avi", "/api/scan",
                     "/static/app.js", "/static/index.html"):
            self.assertEqual((await self.http.get(path)).status, 401, path)
        for path in ("/api/cameras", "/api/cameras/1/stop", "/api/password", "/api/scan"):
            self.assertEqual((await self.post(path)).status, 401, path)
        response = await self.http.get("/", allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/login"))
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])

    async def test_login_cookie_and_logout(self):
        cookie = (await self.login()).headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)
        secure = await self.post("/api/login", {"password": self.password}, **{"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", secure.headers["Set-Cookie"])

    async def test_logout_ends_the_session_and_its_socket(self):
        await self.login()
        ws = await self.http.ws_connect("/ws", headers={"Origin": self.origin})
        self.assertEqual((await self.http.get("/api/settings")).status, 200)
        await self.post("/api/logout")
        async with asyncio.timeout(5):
            while (await ws.receive()).type == WSMsgType.TEXT:
                pass
        self.assertTrue(ws.closed)
        self.assertEqual((await self.http.get("/api/settings")).status, 401)

    async def test_wrong_passwords_are_limited_per_visitor(self):
        for _ in range(MAX_FAILURES):
            response = await self.post("/api/login", {"password": "wrong"}, **{"X-Real-IP": "203.0.113.1"})
            self.assertEqual(response.status, 401)
        locked = await self.post("/api/login", {"password": self.password}, **{"X-Real-IP": "203.0.113.1"})
        self.assertEqual(locked.status, 429)
        other = await self.post("/api/login", {"password": self.password}, **{"X-Real-IP": "203.0.113.2"})
        self.assertEqual(other.status, 200)

    async def test_other_origins_are_refused(self):
        for headers in ({}, {"Origin": "https://evil.example"}, {"Origin": "null"}):
            response = await self.http.post("/api/login", json={"password": self.password}, headers=headers)
            self.assertEqual(response.status, 403)
        await self.login()
        response = await self.http.get("/ws", headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status, 403)

    async def test_bad_requests_show_no_traceback(self):
        await self.login()
        for path, data, expected in (("/api/cameras/99/stop", {}, 404), ("/api/cameras/1/record", {}, 400),
                                     ("/api/cameras", {"url": "file:///etc/passwd"}, 400)):
            response = await self.post(path, data)
            self.assertEqual(response.status, expected, path)
            self.assertIn("error", await response.json())
        self.assertEqual((await self.http.get("/api/files/recordings/..%2F..%2Fdata%2Fauth.json")).status, 404)

    async def test_frames_wait_for_acknowledgement(self):
        await self.login()
        ws = await self.http.ws_connect("/ws", headers={"Origin": self.origin})
        await ws.send_json({"type": "watch", "cameras": [1]})
        await ws.send_json({"type": "views", "views": [
            {"id": 7, "camera": 1, "half": "full", "crop": None, "width": 300, "fps": 25}]})
        async with asyncio.timeout(5):
            while 1 not in self.manager.threads:
                await asyncio.sleep(0.01)
        thread = self.manager.threads[1]
        received, texts = [], []

        async def read():
            async for message in ws:
                (received if message.type == WSMsgType.BINARY else texts).append(message.data)

        reader = asyncio.create_task(read())
        self.addCleanup(reader.cancel)

        async def frames(count):
            for _ in range(count):
                await asyncio.to_thread(self.manager._frame_from_thread, thread, np.zeros((90, 160, 3), np.uint8))
                await asyncio.sleep(0.06)

        await frames(6)
        self.assertEqual(len(received), manager_module.MAX_INFLIGHT)
        header = received[0][:8]
        self.assertEqual((int.from_bytes(header[:4], "big"), int.from_bytes(header[4:6], "big"),
                          int.from_bytes(header[6:8], "big")), (7, 160, 90))
        self.assertEqual(received[0][8:10], b"\xff\xd8")
        await ws.send_json({"type": "ack", "view": 7})
        await frames(3)
        self.assertEqual(len(received), manager_module.MAX_INFLIGHT + 1)
        everything = "".join(texts)
        self.assertIn('"Garden"', everything)
        for secret in ("s3cret", "hidden", "mailsecret"):
            self.assertNotIn(secret, everything)

    async def test_bad_messages_do_not_end_the_connection(self):
        await self.login()
        ws = await self.http.ws_connect("/ws", headers={"Origin": self.origin})
        for message in ("no json", "[]", '{"type":"watch","cameras":5}', '{"type":"views","views":[{}]}',
                        '{"type":"ptz_move","camera":99,"direction":"left"}', '{"type":"ack","view":[]}'):
            await ws.send_str(message)
        await ws.send_json({"type": "watch", "cameras": [1]})
        async with asyncio.timeout(5):
            while 1 not in self.manager.threads:
                await asyncio.sleep(0.01)
        self.assertFalse(ws.closed)

    async def test_password_change_signs_everybody_out(self):
        await self.login()
        self.assertEqual((await self.post("/api/password", {"current": "no", "new": "a new password"})).status, 400)
        ok = await self.post("/api/password", {"current": self.password, "new": "a new password"})
        self.assertEqual(ok.status, 200)
        self.assertEqual((await self.http.get("/api/settings")).status, 401)
        self.assertEqual((await self.post("/api/login", {"password": "a new password"})).status, 200)

    async def test_delete_needs_a_session_and_the_own_origin(self):
        (self.recordings / "a.avi").write_bytes(b"x")
        path, data = "/api/files/recordings/delete", {"names": ["a.avi"]}
        self.assertEqual((await self.post(path, data)).status, 401)
        await self.login()
        self.assertEqual((await self.post(path, data, Origin="https://evil.example")).status, 403)
        self.assertEqual((await self.post(path)).status, 400)
        self.assertEqual((await self.post("/api/files/other/delete", data)).status, 404)
        self.assertTrue((self.recordings / "a.avi").exists())
        response = await self.post(path, data)
        self.assertEqual(await response.json(), {"deleted": ["a.avi"], "busy": [], "failed": []})
        self.assertFalse((self.recordings / "a.avi").exists())

    async def test_download(self):
        await self.login()
        (self.recordings / "Ü 1.avi").write_bytes(b"video")
        response = await self.http.get("/api/files/recordings/%C3%9C%201.avi")
        self.assertEqual(await response.read(), b"video")
        self.assertIn("filename*=UTF-8''%C3%9C%201.avi", response.headers["Content-Disposition"])


if __name__ == "__main__":
    unittest.main()
