"""Web UI access control (v0.3): password, setup code, sessions, throttling.

Decisions (2026-12-15, see docs/v0.3-m2-web.md):

  * Password, hashed with argon2id (RFC 9106 "low memory" profile: 64 MiB,
    t=3, p=4, which is argon2-cffi's default). Passkeys are not possible:
    the UI is plain HTTP on the LAN, not a secure browser context.
  * Password rules: at least 10 characters, no composition rules (NIST
    SP 800-63B), but not one of a short list of common passwords and not
    the node name.
  * First access: the setup page asks for a one-time setup code shown on
    the box (console, `sudo -u onda onda setup-code`; a QR code in M5).
    Without it, whoever reached the page first on the LAN would pick the
    password.
  * Sessions: random 256-bit tokens in an HttpOnly cookie; only their
    SHA-256 is stored. Absolute and idle expiry. Changing the password ends
    every session.

Storage: `<node_dir>/auth.sqlite`, mode 0600, created when the web UI first
starts (never for a node with the web UI off).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_sha256  TEXT PRIMARY KEY,
    created_at    REAL NOT NULL,
    last_seen_at  REAL NOT NULL,
    expires_at    REAL NOT NULL
);
"""

# ---- Password policy ---------------------------------------------------------

MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 1024  # bounds hashing work; far above any real passphrase

# Short list of common passwords of at least MIN_PASSWORD_LEN characters
# (shorter ones fail the length rule anyway). Compared case-insensitively,
# ignoring spaces. Deliberately small: a big breach corpus would add
# megabytes to the package for little gain at this length.
COMMON_PASSWORDS = frozenset(
    {
        "0123456789",
        "0987654321",
        "1111111111",
        "1234567890",
        "12345678910",
        "123456789a",
        "1234567890a",
        "1q2w3e4r5t",
        "1qaz2wsx3edc",
        "a123456789",
        "aaaaaaaaaa",
        "abc1234567",
        "abcdefghij",
        "abcd123456",
        "adminadmin",
        "administrator",
        "changeme123",
        "ciao123456",
        "ciaociao12",
        "football123",
        "iloveyou12",
        "iloveyou123",
        "letmein123",
        "ondaonda12",
        "onda123456",
        "ondapassword",
        "passw0rd123",
        "password10",
        "password12",
        "password123",
        "password1234",
        "passwordpassword",
        "qwerty1234",
        "qwerty123456",
        "qwertyuiop",
        "qwertyuiop123",
        "trustno1234",
        "welcome123",
        "zxcvbnm123",
    }
)


class PasswordRejected(ValueError):
    """A password that does not meet the policy; `code` is stable for the UI."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def normalize_password(password: str) -> str:
    # NFC so the same passphrase typed on two keyboards hashes the same.
    return unicodedata.normalize("NFC", password)


def _squash(text: str) -> str:
    return "".join(text.split()).casefold()


def validate_password(password: object, *, node_name: str) -> str:
    """Return the normalized password, or raise PasswordRejected."""

    if not isinstance(password, str):
        raise PasswordRejected("invalid", "password must be text")
    pw = normalize_password(password)
    if len(pw) < MIN_PASSWORD_LEN:
        raise PasswordRejected("too_short", f"at least {MIN_PASSWORD_LEN} characters")
    if len(pw) > MAX_PASSWORD_LEN:
        raise PasswordRejected("too_long", f"at most {MAX_PASSWORD_LEN} characters")
    squashed = _squash(pw)
    if squashed in COMMON_PASSWORDS:
        raise PasswordRejected("common", "this password is too common")
    if squashed == _squash(node_name):
        raise PasswordRejected("node_name", "the password cannot be the node name")
    return pw


# ---- Setup code ----------------------------------------------------------------

# No 0/O, 1/I/L: the code is read off a screen and typed on a phone.
SETUP_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
SETUP_CODE_LEN = 8  # 31**8 ~ 8.5e11, plus throttling


def new_setup_code() -> str:
    return "".join(secrets.choice(SETUP_CODE_ALPHABET) for _ in range(SETUP_CODE_LEN))


def normalize_setup_code(code: object) -> str:
    if not isinstance(code, str):
        return ""
    return "".join(c for c in code.upper() if c not in " -\t")


def format_setup_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


# ---- Store -----------------------------------------------------------------------


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class AuthStore:
    """Thread-safe wrapper over `auth.sqlite` (created 0600 on first use)."""

    MAX_SESSIONS = 20

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _open(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Created 0600 before SQLite opens it: it holds the password hash.
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
            os.close(fd)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn = conn
        return conn

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._open()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # -- meta

    def _get(self, conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM auth_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _set(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO auth_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # -- password

    def password_hash(self) -> str | None:
        with self._db() as conn:
            return self._get(conn, "password_hash")

    def set_password_hash(self, encoded: str, *, now: float) -> None:
        """Store a new hash; ends every session and retires the setup code."""

        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._set(conn, "password_hash", encoded)
                self._set(conn, "password_set_at", repr(now))
                conn.execute("DELETE FROM auth_meta WHERE key = 'setup_code'")
                conn.execute("DELETE FROM sessions")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def replace_password_hash(self, encoded: str) -> None:
        """Re-hash with new parameters (same password): sessions are kept."""

        with self._db() as conn:
            self._set(conn, "password_hash", encoded)

    # -- setup code

    def setup_code(self) -> str | None:
        with self._db() as conn:
            return self._get(conn, "setup_code")

    def ensure_setup_code(self, make: Callable[[], str] = new_setup_code) -> str | None:
        """The pending setup code (created if needed); None once a password exists."""

        with self._db() as conn:
            if self._get(conn, "password_hash") is not None:
                return None
            code = self._get(conn, "setup_code")
            if code is None:
                code = make()
                self._set(conn, "setup_code", code)
            return code

    # -- sessions

    def create_session(self, *, now: float, ttl_s: float) -> str:
        token = secrets.token_urlsafe(32)
        with self._db() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO sessions(token_sha256, created_at, last_seen_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (_sha256(token), now, now, now + ttl_s),
            )
            # Cap: drop the least recently used beyond MAX_SESSIONS.
            conn.execute(
                "DELETE FROM sessions WHERE token_sha256 NOT IN ("
                "SELECT token_sha256 FROM sessions ORDER BY last_seen_at DESC LIMIT ?)",
                (self.MAX_SESSIONS,),
            )
        return token

    def check_session(self, token: str | None, *, now: float, idle_s: float) -> bool:
        if not token or len(token) > 128:
            return False
        try:
            digest = _sha256(token)
        except UnicodeEncodeError:
            return False
        with self._db() as conn:
            row = conn.execute(
                "SELECT last_seen_at, expires_at FROM sessions WHERE token_sha256 = ?",
                (digest,),
            ).fetchone()
            if row is None:
                return False
            if row["expires_at"] <= now or row["last_seen_at"] + idle_s <= now:
                conn.execute("DELETE FROM sessions WHERE token_sha256 = ?", (digest,))
                return False
            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_sha256 = ?", (now, digest)
            )
        return True

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        with self._db() as conn:
            conn.execute("DELETE FROM sessions WHERE token_sha256 = ?", (_sha256(token),))

    def session_count(self) -> int:
        with self._db() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])


# ---- Throttling ---------------------------------------------------------------------


@dataclass
class _Failures:
    count: int = 0
    last: float = 0.0


@dataclass
class LoginThrottle:
    """Slows down password and setup-code guessing.

    Per client address: the first `free_attempts` failures are free; after
    that each attempt must wait 2**(n - free_attempts) seconds (capped) since
    the previous failure. Globally: past `global_limit` failures within
    `global_window_s`, every client waits `global_lock_s`. In memory only: a
    restart resets it, which costs an attacker a reboot of the box.
    """

    free_attempts: int = 5
    max_delay_s: float = 300.0
    forget_after_s: float = 3600.0
    global_limit: int = 100
    global_window_s: float = 600.0
    global_lock_s: float = 60.0
    max_clients: int = 1024
    _by_client: dict[str, _Failures] = field(default_factory=dict)
    _recent: list[float] = field(default_factory=list)

    def retry_after(self, client: str, now: float) -> float:
        """Seconds the client must wait before trying again (0 = go ahead)."""

        self._recent = [t for t in self._recent if t > now - self.global_window_s]
        wait = 0.0
        if len(self._recent) >= self.global_limit:
            wait = max(wait, self._recent[-1] + self.global_lock_s - now)
        f = self._by_client.get(client)
        if f is not None:
            if now - f.last > self.forget_after_s:
                del self._by_client[client]
            elif f.count >= self.free_attempts:
                delay = min(2.0 ** (f.count - self.free_attempts), self.max_delay_s)
                wait = max(wait, f.last + delay - now)
        return max(0.0, wait)

    def failure(self, client: str, now: float) -> None:
        self._recent.append(now)
        f = self._by_client.get(client)
        if f is None:
            if len(self._by_client) >= self.max_clients:
                oldest = min(self._by_client, key=lambda k: self._by_client[k].last)
                del self._by_client[oldest]
            f = self._by_client[client] = _Failures()
        f.count += 1
        f.last = now

    def success(self, client: str) -> None:
        self._by_client.pop(client, None)


# ---- Authenticator ------------------------------------------------------------------------


class SetupError(Exception):
    """Setup refused; `code` is stable for the UI."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Authenticator:
    """Password + setup-code logic over an AuthStore.

    Hashing runs in a worker thread (64 MiB, a fraction of a second) so it
    never blocks the node's trio loop.
    """

    def __init__(
        self,
        store: AuthStore,
        *,
        node_name: str,
        hasher: PasswordHasher | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.node_name = node_name
        self.hasher = hasher or PasswordHasher()  # RFC 9106 low-memory defaults
        self.clock = clock

    @property
    def setup_required(self) -> bool:
        return self.store.password_hash() is None

    async def set_password(self, password: object) -> None:
        """Set or replace the password (CLI `onda passwd`, password change)."""

        pw = validate_password(password, node_name=self.node_name)
        encoded = await anyio.to_thread.run_sync(self.hasher.hash, pw)
        self.store.set_password_hash(encoded, now=self.clock())

    async def complete_setup(self, setup_code: object, password: object) -> None:
        # ensure_: the code normally exists since the server started, but a
        # request must never meet "no code yet" and read it as "set up".
        pending = self.store.ensure_setup_code()
        if pending is None:
            raise SetupError("already_set_up", "setup already completed")
        given = normalize_setup_code(setup_code)
        if not hmac.compare_digest(given.encode(), pending.encode()):
            raise SetupError("bad_setup_code", "wrong setup code")
        await self.set_password(password)

    async def verify_password(self, password: object) -> bool:
        encoded = self.store.password_hash()
        if encoded is None or not isinstance(password, str):
            return False
        if len(password) > MAX_PASSWORD_LEN:
            return False
        pw = normalize_password(password)
        try:
            await anyio.to_thread.run_sync(self.hasher.verify, encoded, pw)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
        if self.hasher.check_needs_rehash(encoded):
            new = await anyio.to_thread.run_sync(self.hasher.hash, pw)
            self.store.replace_password_hash(new)
        return True


__all__ = [
    "COMMON_PASSWORDS",
    "MIN_PASSWORD_LEN",
    "AuthStore",
    "Authenticator",
    "LoginThrottle",
    "PasswordRejected",
    "SetupError",
    "format_setup_code",
    "new_setup_code",
    "normalize_setup_code",
    "validate_password",
]
