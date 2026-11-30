"""What the browser may see and change of a camera entry.

Passwords and keys only go in, never out. A stored password is reused only
while the camera address stays the same: otherwise somebody with a session
could have it sent to a host of their own.
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote, urlparse

from camera_entries import has_split_lenses, is_battery_entry
from camera_utils import _build_rtsp_url, is_proxy_stream_url
from netvue import DEFAULT_PORT as NETVUE_PORT, build_netvue_url, is_netvue_url, parse_netvue_url
from ptz import camera_has_ptz
from v380 import DEFAULT_PORT as V380_PORT, build_v380_url, is_v380_url, parse_v380_url

# cv2/FFmpeg would also open local files, "concat:" and the like.
ALLOWED_SCHEMES = ("rtsp://", "rtsps://", "netvue://", "v380://")
MAX_SCAN_HOSTS = 1024


def redact(text) -> str:
    """Remove credentials from messages that may contain a URL (e.g. requests errors)."""
    text = re.sub(r"(//)[^/@\s]+@", r"\1***@", str(text))
    return re.sub(r"(?i)\b(password|passwd|pwd|user|username|token|key)=[^&\s'\")]*", r"\1=***", text)


def connection_fields(url: str) -> dict:
    """URL split into form fields, including the password (server side only)."""
    if is_v380_url(url):
        p = parse_v380_url(url)
        return {"type": "v380", "host": p["host"], "port": p["port"], "username": p["user"],
                "password": p["password"], "path": "", "device_id": str(p["device_id"] or ""),
                "quality": p["quality"]}
    if is_netvue_url(url):
        p = parse_netvue_url(url)
        return {"type": "netvue", "host": p["host"], "port": p["port"], "username": p["user"],
                "password": p["key"], "path": "", "device_id": "", "quality": p["quality"]}
    u = urlparse(url.replace("#", "%23"), allow_fragments=False)
    path = u.path.lstrip("/") + (f"?{u.query}" if u.query else "")
    return {"type": "rtsps" if u.scheme.lower() == "rtsps" else "rtsp", "host": u.hostname or "",
            "port": u.port or 554, "username": unquote(u.username or ""),
            "password": unquote(u.password or ""), "path": path, "device_id": "", "quality": ""}


def public_connection(camera: dict) -> dict:
    try:
        fields = connection_fields(camera.get("url", ""))
    except Exception:
        return {"type": "rtsp", "host": "", "port": 554, "username": "", "path": "", "device_id": "",
                "quality": "", "has_password": False, "proxied": False}
    fields["has_password"] = bool(fields.pop("password"))
    fields["path"] = redact(fields["path"])
    fields["proxied"] = is_proxy_stream_url(camera.get("url", ""))
    return fields


def public_camera(camera: dict) -> dict:
    return {
        "id": camera["id"],
        "name": camera.get("name", ""),
        "uid": camera.get("uid", ""),
        "model": camera.get("model", ""),
        "manufacturer": camera.get("manufacturer", ""),
        "detection_enabled": bool(camera.get("detection_enabled")),
        "ptz": camera_has_ptz(camera),
        "split": has_split_lenses(camera),
        "battery": is_battery_entry(camera),
        "connection": public_connection(camera),
    }


def check_stream_url(url) -> str:
    url = str(url or "").strip()
    if len(url) > 2000 or not url.lower().startswith(ALLOWED_SCHEMES) or re.search(r"[\x00-\x20]", url):
        raise ValueError("Only rtsp://, rtsps://, netvue:// and v380:// URLs are allowed")
    if is_v380_url(url):
        parse_v380_url(url)
    elif is_netvue_url(url):
        parse_netvue_url(url)
    elif not urlparse(url.replace("#", "%23"), allow_fragments=False).hostname:
        raise ValueError("The URL has no host")
    return url


def build_url(fields: dict, current_url: str = "") -> str:
    """Build a camera URL from form fields; an empty password keeps the stored one."""
    kind = str(fields.get("type") or "rtsp")
    host = str(fields.get("host") or "").strip()
    if not host or not re.fullmatch(r"[A-Za-z0-9._:\-]+", host):
        raise ValueError("Invalid camera address")
    default_port = {"v380": V380_PORT, "netvue": NETVUE_PORT}.get(kind, 554)
    port = int(fields.get("port") or default_port)
    if not 0 < port < 65536:
        raise ValueError("Invalid port")
    username = str(fields.get("username") or "").strip()
    password = str(fields.get("password") or "")
    current = connection_fields(current_url) if current_url else None
    same_target = bool(current) and (current["type"], current["host"], int(current["port"])) == (kind, host, port)
    if not password and current and current["password"]:
        if not same_target:
            raise ValueError("The camera address changed: please enter the password again")
        password = current["password"]
    quality = current["quality"] if same_target else None
    if kind == "v380":
        url = build_v380_url(host, username, password, str(fields.get("device_id") or "").strip(),
                             port, quality or "hd")
    elif kind == "netvue":
        url = (build_netvue_url(host, username, password, port, quality)
               if quality is not None else build_netvue_url(host, username, password, port))
    elif kind in ("rtsp", "rtsps"):
        if "***" in str(fields.get("path") or ""):
            raise ValueError("The path contains a hidden password: please enter the full path again")
        url = _build_rtsp_url(host=host, port=port, username=username, password=password,
                              path=str(fields.get("path") or "").strip(), scheme=kind)
    else:
        raise ValueError("Unknown camera type")
    return check_stream_url(url)


def check_network(value) -> str:
    network = ipaddress.ip_network(str(value or "").strip(), strict=False)
    if network.version != 4 or not network.is_private or network.num_addresses > MAX_SCAN_HOSTS:
        raise ValueError(f"Only private IPv4 networks with at most {MAX_SCAN_HOSTS} addresses can be scanned")
    return str(network)
