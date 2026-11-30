# WildCam in the browser

The web service offers the desktop app's functions in a browser. It runs in one
Docker container on port **8099**, next to the cameras. Both programs use the
same camera, detection and PTZ code (`stream_core.py`, `detection_core.py`,
`discovery_core.py`, `ptz.py`, …); the container has no Qt.

## Start

```bash
./start_web.sh
```

Open <http://localhost:8099>. The random first password is in
`web-data/initial-password.txt`. Change it on the *Configuration* tab (the file
is then deleted) or with `./start_web.sh --set-password`, which also helps when
the password is lost.

Stop: `docker compose -f docker-compose.web.yml down`.
Logs: `docker logs wildcam-web`.

The first start copies the cameras from `camera_config.json` to
`web-data/camera_config.json`. **In the copy, AI detection and e-mail are
switched off**; enable them per camera and on the *Configuration* tab. From then
on the two files are independent, because the desktop app overwrites its own
file when it exits. To copy again, stop the container and move
`web-data/camera_config.json` away.

Cameras served by ReolinkProxy need it running on the same machine, as for the
desktop app (`docker compose up -d`). The web container does not include or
restart it. *Generate ReolinkProxy config* writes `web-data/reolinkproxy.env`.
To apply it, which affects the desktop app too:

```bash
cp reolinkproxy.env reolinkproxy.env.before-web    # keep the old one
cp web-data/reolinkproxy.env reolinkproxy.env
docker compose up -d --force-recreate
```

### Settings

Optional, in `web.env` (gitignored) next to `start_web.sh`; run `./start_web.sh`
again after a change:

| Variable | Default | Meaning |
|---|---|---|
| `WILDCAM_PORT` | `8099` | Port of the service |
| `WILDCAM_BIND` | `0.0.0.0` | Listen address; `127.0.0.1` for this machine (and the tunnel) only |
| `WILDCAM_DATA_DIR` | `./web-data` | Cameras, password, AI runtime (about 1–2 GB) |
| `WILDCAM_RECORDINGS` | `./web-data/recordings` | Recordings, `snapshots/`, `events/`, `models/` |
| `TZ` | `Europe/Vienna` | Time zone of file names |
| `WILDCAM_SOURCE_URL` | GitHub repository | Source link in the footer, see [License](#license) |

Paths need a leading `./` or `/`. Everything below `WILDCAM_RECORDINGS` with the
ending `.avi`, `.mp4` or `.jpg` in these folders can be downloaded after signing
in.

The container uses the **host network**, so there is no Docker port mapping; the
service itself listens on the port. It needs that for ReolinkProxy on
`localhost` and for discovery by broadcast and multicast. This works on Linux,
not with Docker Desktop on macOS or Windows.

With the default `0.0.0.0` the port is reachable on every interface, VPNs
included, unless a firewall blocks it. Direct access uses plain HTTP, so the
password can be read on the way: use it only in a trusted network.

## How streams behave

- Each camera is opened and decoded once, however many browsers watch. They
  receive JPEG pictures over one WebSocket, scaled to the size of the tile.
- The next picture is only sent after the browser has shown earlier ones. On a
  slow line the frame rate drops, the delay does not grow. *Image quality* also
  reduces the amount of data.
- A camera visible in the large view is not sent a second time for the list. A
  camera behind an expanded tile gets its small picture in the list again.
- Zooming cuts the region out of the full-resolution picture on the server.
- **A stream runs while it is needed:** a visible page has started it, it is
  being recorded, or AI detection is on. Otherwise it stops after 30 seconds, so
  that battery cameras can sleep. A hidden tab counts as closed.
- *Stop* stops the camera for everybody, also with AI detection on, until
  somebody starts it again or the service restarts.
- **AI detection keeps the stream open all the time**, also after a restart of
  the container. The page asks first for battery cameras.
- A camera gets a **blinking red frame** while AI detection sees something (see
  [Object Detection](../README.md#object-detection)). It stays steady if the
  system asks for reduced motion.
- PTZ stops when the button is released, the page closes, or no sign of life
  arrives for 1.5 seconds.
- Below 2 GB of free disk space nothing is recorded.

Running the desktop app and the web service at the same time opens each camera
twice. Some cameras allow only one connection; the streams then interrupt each
other.

### Differences from the desktop app

- The storage folder is set by `WILDCAM_RECORDINGS`, not on the page. Files are
  listed and downloaded on the *Files* tab (the newest 500 per folder). Ticked
  files can be deleted there for good, after a confirmation. A file that is still
  being recorded is kept. As in the desktop app, recordings are MJPG/AVI, which browsers do not play: download
  them and use a player such as VLC. There is no audio.
- Open previews, image quality and the PTZ pad are remembered per browser. Camera
  order, language and settings are shared.
- Passwords are never shown. An empty password field keeps the stored one; a new
  camera or mail server address needs it again.
- Detection models are the known YOLO names or your own `.pt` file in
  `models/`. The AI runtime is installed on first use, as in the packaged
  desktop app, and runs on the CPU.

## Production: nginx on a server, container at home

```
browser ──https──> nginx on big ──> 127.0.0.1:8099 on big
                                        │ SSH tunnel, opened from home
                                        ▼
                              container at home ──> cameras
```

The cameras and the container stay at home; the server needs no route into the
home network and stores no pictures. The machine at home has to be running, and
its upload speed limits the pictures.

1. **At home:** start the container and choose a strong password. If only the
   tunnel should reach the service, set `WILDCAM_BIND=127.0.0.1`.
2. **At home:** `./tunnel.sh start` installs the tunnel
   `docker/wildcam-tunnel.service` if needed, starts it now and at every boot, and
   checks from the server that WildCam answers. sshd there must allow TCP
   forwarding. `loginctl enable-linger` keeps the tunnel running without a login.
   `./tunnel.sh stop` takes WildCam off the internet, also after a reboot; the
   service here keeps running. There are also `restart` and `status`. For another
   server or port, change the unit and `SERVER`/`URL` in `tunnel.sh`. An
   installed unit is never overwritten.
   After a connection loss the tunnel comes back by itself; the server frees the
   port after about a minute.
3. **On the server:** point the DNS name there, then set up
   `docker/nginx-wildcam.conf` and the certificate as described in the file.
   Run `nginx -t` before reloading.
4. Sign in at <https://wildcam.eibrain.org> and check that a live picture
   appears; the live pictures need the WebSocket location `/ws`.

Keep `Host`, `X-Real-IP` and `X-Forwarded-Proto` as they are in the
template. The service accepts the last two only from loopback, where the tunnel
ends, and uses them for the sign-in limit and the `Secure` cookie.

## Security

- One password for everything, stored as a scrypt hash. Five failed attempts
  lock an address (IPv6: a /64) for 15 minutes. A session lasts up to 7 days and ends
  when the service restarts; changing the password ends all sessions.
- The cookie is `HttpOnly` and `SameSite=Strict`; changes and the WebSocket also
  need the same origin. A strict Content Security Policy allows no foreign
  scripts.
- The page accepts only `rtsp`, `rtsps`, `netvue` and `v380` addresses, and scans
  only private IPv4 networks.
- `web-data/` holds camera and mail passwords in plain text, like
  `camera_config.json`. It is gitignored and not part of the image; the files are
  readable by their owner only.
- The container runs as your user, without capabilities and with a read-only
  file system. It can reach everything in your network, as discovery requires.

## License

WildCam is AGPL-3.0-or-later. If you make a modified version available over a
network, its users must be able to get **that** version's source: publish your
changes and, if needed, set `WILDCAM_SOURCE_URL`, which the page links to.

## Tests

```bash
docker compose -f docker-compose.web.yml build
docker run --rm --network none -v "$PWD/tests:/app/tests:ro" wildcam-web:local \
  python -m unittest tests.test_web
```

Without `aiohttp` (desktop environment) these tests are skipped.
