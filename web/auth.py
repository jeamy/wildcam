"""One password, scrypt-hashed, with in-memory sessions and a limit on failed logins."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from pathlib import Path

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 256
SESSION_SECONDS = 7 * 24 * 3600
MAX_SESSIONS = 200
MAX_FAILURES = 5
LOCK_SECONDS = 15 * 60
MAX_TRACKED_CLIENTS = 5000
_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}


def write_private(path: Path, text: str):
    """Replace a file atomically, readable by its owner only."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def check_new_password(password) -> str:
    if not isinstance(password, str) or not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValueError(f"The password needs {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters")
    return password


class PasswordStore:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "auth.json"
        self.initial_path = data_dir / "initial-password.txt"

    def ensure(self) -> bool:
        """Create a random first password if there is none. True if it was created."""
        if self.path.exists():
            return False
        password = secrets.token_urlsafe(18)
        write_private(self.initial_path, password + "\n")
        self._store(password)
        return True

    def set(self, password: str):
        self._store(check_new_password(password))
        self.initial_path.unlink(missing_ok=True)

    def _store(self, password: str):
        salt = secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
        write_private(self.path, json.dumps({
            "salt": base64.b64encode(salt).decode(), "hash": base64.b64encode(digest).decode()}))

    def verify(self, password) -> bool:
        """Slow on purpose; call it off the event loop."""
        if not isinstance(password, str) or len(password) > MAX_PASSWORD_LENGTH:
            return False
        data = json.loads(self.path.read_text(encoding="utf-8"))
        digest = hashlib.scrypt(password.encode(), salt=base64.b64decode(data["salt"]), **_SCRYPT)
        return hmac.compare_digest(digest, base64.b64decode(data["hash"]))


class Sessions:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._expires: dict[str, float] = {}

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def create(self) -> str:
        now = self._clock()
        self._expires = {k: t for k, t in self._expires.items() if t > now}
        while len(self._expires) >= MAX_SESSIONS:
            del self._expires[min(self._expires, key=self._expires.get)]
        token = secrets.token_urlsafe(32)
        self._expires[self._key(token)] = now + SESSION_SECONDS
        return token

    def valid(self, token: str | None) -> bool:
        return bool(token) and self._expires.get(self._key(token), 0) > self._clock()

    def drop(self, token: str | None):
        if token:
            self._expires.pop(self._key(token), None)

    def clear(self):
        self._expires.clear()


def client_key(address: str) -> str:
    """One IPv4 address or one IPv6 /64, the unit a single client can vary freely."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "unknown"
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


class LoginLimiter:
    """An attempt is counted before the password is checked, so parallel
    requests cannot get past the limit; a correct password clears the count."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._attempts: dict[str, list[float]] = {}

    def begin(self, key: str) -> bool:
        now = self._clock()
        recent = [t for t in self._attempts.pop(key, []) if now - t < LOCK_SECONDS]
        allowed = len(recent) < MAX_FAILURES
        if allowed:
            recent.append(now)
        self._attempts[key] = recent
        while len(self._attempts) > MAX_TRACKED_CLIENTS:
            del self._attempts[next(iter(self._attempts))]
        return allowed

    def success(self, key: str):
        self._attempts.pop(key, None)
