"""Single-user password login."""

from __future__ import annotations

import os
import secrets
import time
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from .db import Database

MIN_PASSWORD_LENGTH = 10
_hasher = PasswordHasher()


def has_password(db: Database) -> bool:
    return bool(db.get_setting("admin_password_hash"))


def password_version(db: Database) -> str:
    return db.get_setting("password_version") or "0"


def set_password(db: Database, password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    db.set_setting("admin_password_hash", _hasher.hash(password))
    # Changing the password signs out every existing session.
    db.set_setting("password_version", secrets.token_hex(8))


def verify_password(db: Database, password: str) -> bool:
    stored = db.get_setting("admin_password_hash")
    if not stored:
        return False
    try:
        _hasher.verify(stored, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    if _hasher.check_needs_rehash(stored):
        db.set_setting("admin_password_hash", _hasher.hash(password))
    return True


def session_secret(data_dir: Path) -> str:
    path = data_dir / "session.key"
    if path.exists():
        return path.read_text().strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_urlsafe(48)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(secret)
    return secret


class LoginThrottle:
    """Lock an IP out for a while after repeated failures (5 tries, then 1, 2, 4... min)."""

    def __init__(self, free_tries: int = 5) -> None:
        self.free_tries = free_tries
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def retry_after(self, ip: str) -> int:
        return max(0, int(self._locked_until.get(ip, 0) - time.monotonic()))

    def failed(self, ip: str) -> None:
        n = self._failures.get(ip, 0) + 1
        self._failures[ip] = n
        if n >= self.free_tries:
            minutes = min(2 ** (n - self.free_tries), 60)
            self._locked_until[ip] = time.monotonic() + minutes * 60

    def succeeded(self, ip: str) -> None:
        self._failures.pop(ip, None)
        self._locked_until.pop(ip, None)
