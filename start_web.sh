#!/bin/bash
# Builds and starts the WildCam web service (docs/web.md).
#   ./start_web.sh                 build and start
#   ./start_web.sh --set-password  set the sign-in password
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077

# Optional settings (WILDCAM_PORT, WILDCAM_BIND, WILDCAM_RECORDINGS, ...)
if [ -f web.env ]; then
    set -a
    # shellcheck disable=SC1091
    source ./web.env
    set +a
fi

export WILDCAM_UID="${WILDCAM_UID:-$(id -u)}"
export WILDCAM_GID="${WILDCAM_GID:-$(id -g)}"
export WILDCAM_DATA_DIR="${WILDCAM_DATA_DIR:-./web-data}"
export WILDCAM_RECORDINGS="${WILDCAM_RECORDINGS:-$WILDCAM_DATA_DIR/recordings}"
COMPOSE=(docker compose -f docker-compose.web.yml)

# Create the folders first: Docker would create them as root.
mkdir -p "$WILDCAM_DATA_DIR" "$WILDCAM_RECORDINGS"

if [ "${1:-}" = "--set-password" ]; then
    "${COMPOSE[@]}" build
    "${COMPOSE[@]}" run --rm --no-deps web python -m web set-password
    if [ -n "$("${COMPOSE[@]}" ps -q web)" ]; then
        "${COMPOSE[@]}" restart web
    fi
    exit 0
elif [ $# -gt 0 ]; then
    echo "Usage: $0 [--set-password]" >&2
    exit 2
fi

# First start: copy the desktop app's cameras. A copy, because the desktop app
# overwrites its file when it exits. Detection and mail start switched off, so
# that alerts do not come twice and battery cameras are not kept awake.
if [ ! -e "$WILDCAM_DATA_DIR/camera_config.json" ] && [ -f camera_config.json ]; then
    python3 - camera_config.json "$WILDCAM_DATA_DIR/camera_config.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    config = json.load(source)
for camera in config.get("cameras", []):
    camera["detection_enabled"] = False
if isinstance(config.get("email"), dict):
    config["email"]["enabled"] = False
with open(sys.argv[2], "x", encoding="utf-8") as target:
    json.dump(config, target, indent=2)
print(f"{len(config.get('cameras', []))} cameras copied (AI detection and e-mail are off)")
PY
fi

"${COMPOSE[@]}" up -d --build

echo
echo "WildCam: http://localhost:${WILDCAM_PORT:-8099}"
echo "First password: $WILDCAM_DATA_DIR/initial-password.txt (until you change it)"
