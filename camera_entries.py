"""Camera entry helpers shared by the desktop app and the web service (no Qt)."""
from camera_utils import (
    _build_rtsp_url,
    _is_battery_camera,
    normalize_reolinkproxy_camera,
    with_credentials,
)
from i18n import tr
from netvue import is_netvue_url
from v380 import is_v380_url


def has_split_lenses(camera):
    """D57: one native frame holds the fixed (upper) and the movable (lower) lens."""
    return bool(camera and is_v380_url(camera.get('url', ''))
                and str(camera.get('model', '')).upper() == 'D57')


def is_battery_entry(camera: dict) -> bool:
    proxy = camera.get('proxy') or {}
    if proxy.get('type') == 'reolinkproxy' and proxy.get('battery'):
        return True
    return _is_battery_camera(camera.get('model', ''), camera.get('name', ''))


def event_clip_timing(detection_config: dict) -> tuple[float, float, float]:
    """(clip, pre, post) seconds for detection event clips."""
    clip_seconds = min(180.0, max(1.0, float(detection_config.get("event_clip_seconds", 30))))
    pre_seconds = min(clip_seconds - 1.0, max(0.0, float(detection_config.get("pre_event_seconds", 8))))
    return clip_seconds, pre_seconds, max(1.0, clip_seconds - pre_seconds)


def discovered_camera_entry(camera_id: int, camera_info: dict, username: str, password: str) -> dict:
    ports = camera_info.get('ports', [])
    is_reolink = (camera_info.get('manufacturer') or '').lower() == 'reolink'
    if is_netvue_url(camera_info.get('stream_uri', '')) or is_v380_url(camera_info.get('stream_uri', '')):
        # Proprietary URLs already contain their protocol-specific fields.
        url = camera_info['stream_uri']
    elif camera_info.get('stream_uri'):
        # Exact RTSP URL reported by the camera via ONVIF GetStreamUri.
        url = with_credentials(camera_info['stream_uri'], username, password)
    else:
        if 554 in ports:
            port = 554
        elif 8554 in ports:
            port = 8554
        elif is_reolink and 9000 in ports:
            # Battery/WLAN Reolink without RTSP -> normalized to ReolinkProxy below.
            port = 9000
        else:
            port = 554
        url = _build_rtsp_url(
            host=camera_info['ip'],
            port=port,
            username=username,
            password=password,
            path="h264Preview_01_main" if is_reolink else "",
        )
    camera_entry = {
        'id': camera_id,
        'url': url,
        'name': camera_info['name'],
        'uid': camera_info.get('uid', ''),
        'model': camera_info.get('model', ''),
        'manufacturer': camera_info.get('manufacturer', ''),
        'detection_enabled': False,
    }
    if camera_info.get('mac'):
        camera_entry['mac'] = camera_info['mac']
    normalize_reolinkproxy_camera(camera_entry, username=username, password=password)
    return camera_entry


def manual_camera_entry(camera_id: int, url: str, name: str, uid: str) -> dict:
    camera_entry = {
        'id': camera_id,
        'url': url,
        'name': name if name else tr("camera.default_name.id", id=camera_id),
        'uid': uid,
        'model': '',
        'detection_enabled': False,
    }
    normalize_reolinkproxy_camera(camera_entry)
    return camera_entry
