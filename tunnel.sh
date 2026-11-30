#!/bin/bash
# Starts and stops the SSH tunnel that makes WildCam public (docs/web.md).
# The web service itself keeps running here either way.
#   ./tunnel.sh start    start now and at every boot
#   ./tunnel.sh stop     stop now and stay off, also after a reboot
#   ./tunnel.sh restart  restart a running tunnel
#   ./tunnel.sh status   show the service and check it from the server
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

UNIT=wildcam-tunnel.service
SOURCE=docker/$UNIT
TARGET="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$UNIT"
# Server and port as in the unit file.
SERVER=big
URL=http://127.0.0.1:8099/healthz

# Asks the server for the service at home, so the whole way is checked.
reachable() {
    ssh -n -o BatchMode=yes -o ConnectTimeout=10 "$SERVER" \
        "curl -fsS -m 5 -o /dev/null $URL" 2>/dev/null
}

wait_reachable() {
    echo "Waiting for the tunnel (after a connection loss up to about 90 s) ..."
    local end=$((SECONDS + 90))
    while [ "$SECONDS" -lt "$end" ]; do
        if systemctl --user is-active --quiet "$UNIT" && reachable; then
            echo "Tunnel is up: WildCam answers on $SERVER."
            return 0
        fi
        sleep 2
    done
    echo "WildCam does not answer on $SERVER. Is the container running (./start_web.sh)?" >&2
    echo "Log: journalctl --user -u $UNIT -n 30" >&2
    return 1
}

case "${1:-}" in
    start)
        # An installed unit is kept: it may have been adapted.
        if [ ! -e "$TARGET" ]; then
            install -D -m 644 "$SOURCE" "$TARGET"
            echo "Installed: $TARGET"
        elif ! cmp -s "$SOURCE" "$TARGET"; then
            echo "Note: $TARGET differs from $SOURCE and is kept." >&2
        fi
        systemctl --user daemon-reload
        systemctl --user enable --now "$UNIT"
        if [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ]; then
            echo "Note: without a login the tunnel only runs after: loginctl enable-linger" >&2
        fi
        wait_reachable
        ;;
    stop)
        if [ ! -e "$TARGET" ]; then
            echo "The tunnel is not installed."
            exit 0
        fi
        systemctl --user disable --now "$UNIT"
        echo "Tunnel stopped; it stays off until ./tunnel.sh start."
        ;;
    restart)
        if ! systemctl --user is-active --quiet "$UNIT"; then
            echo "The tunnel is not running. Start it with: $0 start" >&2
            exit 1
        fi
        systemctl --user restart "$UNIT"
        wait_reachable
        ;;
    status)
        echo "Service:  $(systemctl --user is-active "$UNIT" 2>/dev/null || true)"
        echo "At boot:  $(systemctl --user is-enabled "$UNIT" 2>/dev/null || true)"
        if reachable; then
            echo "On $SERVER:  WildCam answers"
        else
            echo "On $SERVER:  no answer (tunnel, container or SSH access)"
            exit 1
        fi
        ;;
    *)
        echo "Usage: $0 start|stop|restart|status" >&2
        exit 2
        ;;
esac
