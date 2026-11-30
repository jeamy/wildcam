# WildCam web service. Build from the repository root:
#   docker build --network host -f docker/Dockerfile -t wildcam-web .
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-web.txt LICENSE ./
RUN pip install --no-cache-dir -r requirements-web.txt

# The modules shared with the desktop app, without the Qt ones
COPY camera_entries.py camera_utils.py config.py detection_core.py discovery_core.py i18n.py \
     netvue.py notifications.py onvif.py proxy_status.py ptz.py reolinkproxy_manager.py \
     stream_core.py sysstats.py v380.py ./
COPY web ./web
# Readable for any uid, also from a checkout with a strict umask
RUN chmod -R a+rX /app

# /data: configuration, password, AI runtime; also the home directory because
# the container runs as the caller's uid with a read-only image. That uid has no
# passwd entry; PyTorch asks for a user name and needs LOGNAME instead.
# No pip cache: the AI runtime is installed once, its downloads are not needed again.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/data XDG_DATA_HOME=/data/share TMPDIR=/data/tmp \
    LOGNAME=wildcam USER=wildcam PIP_NO_CACHE_DIR=1 YOLO_CONFIG_DIR=/data/share \
    WILDCAM_DATA=/data WILDCAM_RECORDINGS_DIR=/recordings
EXPOSE 8099
CMD ["python", "-m", "web"]
