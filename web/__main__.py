"""Start the web service: ``python -m web`` (``python -m web set-password`` sets the password)."""
import getpass
import os
import sys
from pathlib import Path

# Before cv2 is imported, as in main.py.
os.environ["OPENCV_FFMPEG_LOGLEVEL"] = "-8"
os.environ["OPENCV_LOG_LEVEL"] = "SILENT"
os.environ["AV_LOG_FORCE_NOCOLOR"] = "1"
os.environ["AV_LOG_FORCE_LEVEL"] = "-8"
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|loglevel;quiet"


def main():
    os.umask(0o077)
    data_dir = Path(os.environ.get("WILDCAM_DATA", "web-data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    for name in ("TMPDIR", "YOLO_CONFIG_DIR"):  # pip unpacks the AI runtime in TMPDIR
        if os.environ.get(name):
            Path(os.environ[name]).mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["set-password"]:
        from .auth import PasswordStore

        password = getpass.getpass("New password: ")
        if password != getpass.getpass("Repeat: "):
            sys.exit("The passwords differ")
        try:
            PasswordStore(data_dir).set(password)
        except ValueError as exc:
            sys.exit(str(exc))
        print("Password set. Restart the service to end open sessions.")
        return
    if sys.argv[1:]:
        sys.exit("Usage: python -m web [set-password]")

    recordings = Path(os.environ.get("WILDCAM_RECORDINGS_DIR", data_dir / "recordings")).resolve()
    recordings.mkdir(parents=True, exist_ok=True)

    from aiohttp import web

    from .server import create_app

    web.run_app(create_app(data_dir, recordings),
                host=os.environ.get("WILDCAM_BIND", "0.0.0.0"),
                port=int(os.environ.get("WILDCAM_PORT", "8099")),
                access_log=None, shutdown_timeout=5, print=None)


if __name__ == "__main__":
    main()
