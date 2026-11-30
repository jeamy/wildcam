"""HTTP and WebSocket interface of the web service."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import WSCloseCode, WSMsgType, web

from . import strings
from .auth import SESSION_SECONDS, LoginLimiter, PasswordStore, Sessions, check_new_password, client_key
from .cameras import redact
from .manager import Client, Manager

COOKIE = "wildcam_session"
STATIC = Path(__file__).parent / "static"
SOURCE_URL = os.environ.get("WILDCAM_SOURCE_URL", "https://github.com/jeamy/wildcam")
MAX_CLIENTS = 20
PUBLIC_PATHS = {"/login", "/api/login", "/api/strings", "/healthz",
                "/static/style.css", "/static/login.js", "/static/favicon.svg"}
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
                               "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

MANAGER = web.AppKey("manager", Manager)
PASSWORDS = web.AppKey("passwords", PasswordStore)
SESSIONS = web.AppKey("sessions", Sessions)
LIMITER = web.AppKey("limiter", LoginLimiter)
SOCKETS = web.AppKey("sockets", dict)
LOGIN_LOCK = web.AppKey("login_lock", asyncio.Semaphore)


def behind_proxy(request) -> bool:
    """nginx reaches us through a tunnel that ends on loopback; only then do
    its headers count. Anybody else could simply invent them."""
    return request.remote in ("127.0.0.1", "::1")


def client_address(request) -> str:
    forwarded = request.headers.get("X-Real-IP", "") if behind_proxy(request) else ""
    return client_key(forwarded or request.remote or "")


def is_https(request) -> bool:
    return behind_proxy(request) and request.headers.get("X-Forwarded-Proto") == "https"


def same_origin(request) -> bool:
    origin = request.headers.get("Origin")
    return bool(origin) and urlsplit(origin).netloc.lower() == request.host.lower()


def error(status: int, message) -> web.Response:
    return web.json_response({"error": redact(message)}, status=status)


@web.middleware
async def guard(request, handler):
    signed_in = request.app[SESSIONS].valid(request.cookies.get(COOKIE))
    if request.method not in ("GET", "HEAD") and not same_origin(request):
        response = error(403, "Wrong origin")
    elif request.path not in PUBLIC_PATHS and not signed_in:
        if request.path == "/":
            response = web.HTTPFound("/login")
            response.headers.update(HEADERS)
            raise response
        response = error(401, "Not signed in")
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            exc.headers.update(HEADERS)
            raise
        except LookupError as exc:
            # KeyError is a missing field in the request, other lookups are unknown ids.
            response = error(400 if isinstance(exc, KeyError) else 404, exc)
        except (ValueError, TypeError, AttributeError) as exc:
            response = error(400, exc)
        except Exception as exc:
            # Never a traceback: it could show a camera URL with its password.
            print(f"{request.method} {request.path}: {type(exc).__name__}: {redact(exc)}", flush=True)
            response = error(500, "Internal error")
    if not response.prepared:
        response.headers.update(HEADERS)
    return response


async def body(request) -> dict:
    data = await request.json()
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def camera_id(request) -> int:
    return int(request.match_info["id"])


async def close_sockets(app, token=None):
    for ws, owner in list(app[SOCKETS].items()):
        if token is None or owner == token:
            with contextlib.suppress(Exception):
                await ws.close(code=WSCloseCode.POLICY_VIOLATION, message=b"signed out")


# ------------------------------------------------------------------ sign-in

async def page(request):
    return web.FileResponse(STATIC / "index.html")


async def login_page(request):
    return web.FileResponse(STATIC / "login.html")


async def login(request):
    app = request.app
    data = await body(request)
    key = client_address(request)
    if not app[LIMITER].begin(key):
        return error(429, strings.page_strings(app[MANAGER].config.get("language", "de"))["web.login_locked"])
    async with app[LOGIN_LOCK]:
        correct = await asyncio.to_thread(app[PASSWORDS].verify, data.get("password"))
    if not correct:
        return error(401, strings.page_strings(app[MANAGER].config.get("language", "de"))["web.login_failed"])
    app[LIMITER].success(key)
    response = web.json_response({"ok": True})
    response.set_cookie(COOKIE, app[SESSIONS].create(), max_age=SESSION_SECONDS, httponly=True,
                        samesite="Strict", secure=is_https(request), path="/")
    return response


async def logout(request):
    token = request.cookies.get(COOKIE)
    request.app[SESSIONS].drop(token)
    await close_sockets(request.app, token)
    response = web.json_response({"ok": True})
    response.del_cookie(COOKIE, path="/")
    return response


async def change_password(request):
    app = request.app
    data = await body(request)
    new = check_new_password(data.get("new"))
    key = client_address(request)
    texts = strings.page_strings(app[MANAGER].config.get("language", "de"))
    if not app[LIMITER].begin(key):
        return error(429, texts["web.login_locked"])
    async with app[LOGIN_LOCK]:
        if not await asyncio.to_thread(app[PASSWORDS].verify, data.get("current")):
            return error(400, texts["web.wrong_password"])
        await asyncio.to_thread(app[PASSWORDS].set, new)
    app[LIMITER].success(key)
    app[SESSIONS].clear()
    await close_sockets(app)
    return web.json_response({"ok": True})


async def get_strings(request):
    language = request.app[MANAGER].config.get("language", "de")
    return web.json_response({"language": language, "strings": strings.page_strings(language),
                              "source": SOURCE_URL})


async def health(request):
    return web.json_response({"ok": True})


# ------------------------------------------------------------------- actions

async def stop_stream(request):
    request.app[MANAGER].stop_stream(camera_id(request))
    return web.json_response({"ok": True})


async def record(request):
    await request.app[MANAGER].set_recording(camera_id(request), bool((await body(request))["enabled"]))
    return web.json_response({"ok": True})


async def snapshot(request):
    return web.json_response({"name": await request.app[MANAGER].snapshot(camera_id(request))})


async def detect(request):
    request.app[MANAGER].set_detection(camera_id(request), bool((await body(request))["enabled"]))
    return web.json_response({"ok": True})


async def add_camera(request):
    return web.json_response(request.app[MANAGER].add_camera(await body(request)))


async def edit_camera(request):
    return web.json_response(request.app[MANAGER].edit_camera(camera_id(request), await body(request)))


async def remove_camera(request):
    manager = request.app[MANAGER]
    manager.remove_cameras({manager.camera(camera_id(request))["id"]})
    return web.json_response({"ok": True})


async def clear_cameras(request):
    manager = request.app[MANAGER]
    manager.remove_cameras({c["id"] for c in manager.config["cameras"]})
    return web.json_response({"ok": True})


async def reorder(request):
    request.app[MANAGER].reorder((await body(request))["ids"])
    return web.json_response({"ok": True})


async def settings(request):
    return web.json_response(request.app[MANAGER].public_settings())


async def save_detection(request):
    request.app[MANAGER].update_detection(await body(request))
    return web.json_response({"ok": True})


async def test_model(request):
    return web.json_response({"message": await request.app[MANAGER].test_model()})


async def save_email(request):
    request.app[MANAGER].update_email(await body(request))
    return web.json_response({"ok": True})


async def test_email(request):
    return web.json_response({"message": await request.app[MANAGER].test_email()})


async def save_language(request):
    request.app[MANAGER].set_language((await body(request))["language"])
    return web.json_response({"ok": True})


async def proxy_config(request):
    return web.json_response({"count": request.app[MANAGER].write_proxy_config()})


def local_network() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))  # sends nothing, only picks the route
            return ".".join(sock.getsockname()[0].split(".")[:3]) + ".0/24"
    except OSError:
        return "192.168.1.0/24"


async def scan_network(request):
    return web.json_response({"network": local_network()})


async def scan_start(request):
    request.app[MANAGER].start_discovery(await body(request))
    return web.json_response({"ok": True})


async def scan_stop(request):
    request.app[MANAGER].stop_discovery()
    return web.json_response({"ok": True})


async def scan_add(request):
    return web.json_response(request.app[MANAGER].add_discovered((await body(request))["ips"]))


async def files(request):
    manager = request.app[MANAGER]
    kind = request.match_info["kind"]
    return web.json_response({"files": await manager.run_job(manager.list_files, kind)})


async def delete_files(request):
    names = (await body(request))["names"]
    return web.json_response(await request.app[MANAGER].delete_files(request.match_info["kind"], names))


async def download(request):
    path = request.app[MANAGER].file_path(request.match_info["kind"], request.match_info["name"])
    response = web.FileResponse(path)
    if path.suffix.lower() != ".jpg":
        response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(path.name, safe='')}"
    response.headers.update(HEADERS)
    return response


# ----------------------------------------------------------------- WebSocket

async def websocket(request):
    app = request.app
    manager = app[MANAGER]
    if not same_origin(request):
        return error(403, "Wrong origin")
    if len(app[SOCKETS]) >= MAX_CLIENTS:
        return error(503, "Too many open pages")
    token = request.cookies.get(COOKIE)
    # heartbeat: a dead line ends the connection and with it the viewer's streams.
    ws = web.WebSocketResponse(heartbeat=15, compress=False, max_msg_size=64 * 1024)
    app[SOCKETS][ws] = token
    client = Client(token)
    pump = expiry = None
    try:
        await ws.prepare(request)
        manager.add_client(client)
        pump = asyncio.create_task(manager.pump(client, ws))
        expiry = asyncio.create_task(watch_session(app, ws, token))
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(message.data)
                manager.client_message(client, data)
            except (ValueError, TypeError, KeyError, LookupError, AttributeError, OverflowError) as exc:
                client.send({"type": "notice", "text": redact(exc), "error": True})
    finally:
        app[SOCKETS].pop(ws, None)
        for task in (pump, expiry):
            if task:
                task.cancel()
        manager.remove_client(client)
    return ws


async def watch_session(app, ws, token):
    while app[SESSIONS].valid(token):
        await asyncio.sleep(30)
    await ws.close(code=WSCloseCode.POLICY_VIOLATION, message=b"signed out")


# ----------------------------------------------------------------------- app

async def on_startup(app):
    await app[MANAGER].start()


async def on_shutdown(app):
    await close_sockets(app)


async def on_cleanup(app):
    await app[MANAGER].stop()


def create_app(data_dir: Path, recordings_dir: Path) -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=256 * 1024)
    app[MANAGER] = Manager(data_dir, recordings_dir)
    app[PASSWORDS] = PasswordStore(data_dir)
    app[SESSIONS] = Sessions()
    app[LIMITER] = LoginLimiter()
    app[SOCKETS] = {}
    app[LOGIN_LOCK] = asyncio.Semaphore(2)
    if app[PASSWORDS].ensure():
        print(f"First start: the password is in {app[PASSWORDS].initial_path}", flush=True)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    camera = r"/api/cameras/{id:\d+}"
    app.add_routes([
        web.get("/", page), web.get("/login", login_page), web.get("/healthz", health),
        web.get("/ws", websocket), web.get("/api/strings", get_strings),
        web.post("/api/login", login), web.post("/api/logout", logout),
        web.post("/api/password", change_password),
        web.post("/api/cameras", add_camera), web.delete("/api/cameras", clear_cameras),
        web.put(camera, edit_camera), web.delete(camera, remove_camera),
        web.post(camera + "/stop", stop_stream), web.post(camera + "/record", record),
        web.post(camera + "/snapshot", snapshot), web.post(camera + "/detection", detect),
        web.put("/api/order", reorder),
        web.get("/api/settings", settings), web.put("/api/settings/detection", save_detection),
        web.put("/api/settings/email", save_email), web.put("/api/settings/language", save_language),
        web.post("/api/test/model", test_model), web.post("/api/test/email", test_email),
        web.post("/api/proxy-config", proxy_config),
        web.get("/api/scan", scan_network), web.post("/api/scan", scan_start),
        web.delete("/api/scan", scan_stop), web.post("/api/scan/add", scan_add),
        web.get("/api/files/{kind}", files), web.get("/api/files/{kind}/{name}", download),
        web.post("/api/files/{kind}/delete", delete_files),
        web.static("/static", STATIC),
    ])
    return app
