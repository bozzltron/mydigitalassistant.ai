"""P4 · T1 — local accounts, Argon2id passwords, per-user brain keys.

Design (T0 decided one encrypted DB per user):

  - a user's brain DB is encrypted with a random 32-byte **data key**, not with a
    password-derived key directly;
  - the data key is wrapped twice: by a password-derived **KEK** (Argon2id) and
    by a **recovery key** generated at registration and shown to the user once;
  - the identity DB stores only the wrapped forms, never the data key or the
    recovery key;
  - login derives the KEK and unwraps; a password change re-wraps with the same
    data key (no DB rekey); a recovery reset unwraps with the recovery key.

Without the password or the recovery key the data key is gone — that is the
cost of per-user encryption, and the registration flow must say so.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from argon2.low_level import Type, hash_secret_raw
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    display_name TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'adult',
    password_salt TEXT NOT NULL,
    password_params TEXT NOT NULL,
    wrapped_key_password TEXT NOT NULL,
    password_nonce TEXT NOT NULL,
    wrapped_key_recovery TEXT NOT NULL,
    recovery_nonce TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Argon2id parameters for the key-encryption key. The password hash carries its
# own parameters in the Argon2 string; these are for the KEK, so a change is a
# migration (they are stored per user).
KEY_PARAMS = {"time_cost": 3, "memory_cost": 65536, "parallelism": 4, "hash_len": 32}

_PWHASH = PasswordHasher()


@dataclass(frozen=True)
class Account:
    id: int
    name: str
    display_name: str | None
    role: str


def derive_kek(password: str, salt_hex: str, params: dict) -> bytes:
    """Argon2id(password, salt) -> 32-byte key-encryption key."""
    return hash_secret_raw(
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        time_cost=params["time_cost"],
        memory_cost=params["memory_cost"],
        parallelism=params["parallelism"],
        hash_len=params["hash_len"],
        type=Type.ID,
    )


def _wrap(key: bytes, data: bytes) -> tuple[str, str]:
    nonce = os.urandom(12)
    blob = AESGCM(key).encrypt(nonce, data, None)
    return base64.b64encode(blob).decode(), nonce.hex()


def _unwrap(key: bytes, blob_b64: str, nonce_hex: str) -> bytes:
    return AESGCM(key).decrypt(
        bytes.fromhex(nonce_hex), base64.b64decode(blob_b64), None
    )


class IdentityStore:
    """The identity DB. Encrypted with the server's `IDENTITY_KEY`.

    It must open before any user key exists (to check a login), so it is not
    locked to a user. It holds no brain content — only accounts and the wrapped
    data keys.
    """

    def __init__(self, db_path: str | Path, key: str) -> None:
        if not key:
            raise RuntimeError("IDENTITY_KEY is not set; the identity DB cannot open")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._key = key
        self._conn = self._open()

    def _open(self):
        import sqlcipher3

        conn = sqlcipher3.connect(str(self.db_path))
        conn.execute(f"PRAGMA key = '{self._key}'")
        conn.executescript(SCHEMA)
        return conn

    def close(self) -> None:
        self._conn.close()

    # -- accounts ---------------------------------------------------------

    def count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def admin_exists(self) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM users WHERE role = 'admin' LIMIT 1"
        ).fetchone()
        return row is not None

    def create_account(
        self,
        name: str,
        password: str,
        display_name: str | None = None,
        role: str = "adult",
    ) -> tuple[Account, str, str]:
        """Create an account. Returns (account, data_key_hex, recovery_key_hex).

        The recovery key is shown to the user once and is not stored; losing both
        the password and it loses the brain.
        """
        name = name.strip()
        if not name or not password:
            raise ValueError("a name and a password are required")
        data_key = os.urandom(32)
        salt = os.urandom(16).hex()
        params = dict(KEY_PARAMS)
        kek = derive_kek(password, salt, params)
        wrapped_password, password_nonce = _wrap(kek, data_key)

        recovery_key = os.urandom(32)
        wrapped_recovery, recovery_nonce = _wrap(recovery_key, data_key)

        try:
            cur = self._conn.execute(
                "INSERT INTO users (name, display_name, password_hash, role, "
                "password_salt, password_params, wrapped_key_password, "
                "password_nonce, wrapped_key_recovery, recovery_nonce) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    display_name or name,
                    _PWHASH.hash(password),
                    role,
                    salt,
                    json.dumps(params),
                    wrapped_password,
                    password_nonce,
                    wrapped_recovery,
                    recovery_nonce,
                ),
            )
        except Exception as exc:  # sqlcipher raises its own IntegrityError class
            if "UNIQUE" in str(exc).upper():
                raise ValueError(f"the name {name!r} is already taken") from exc
            raise
        self._conn.commit()
        return (
            Account(cur.lastrowid, name, display_name or name, role),
            data_key.hex(),
            recovery_key.hex(),
        )

    def create_first_admin(
        self, name: str, password: str
    ) -> tuple[Account, str, str]:
        if self.admin_exists():
            raise ValueError("an admin already exists")
        return self.create_account(name, password, role="admin")

    def authenticate(self, name: str, password: str) -> tuple[Account, str] | None:
        """Verify the password and return (account, data_key_hex), or None."""
        row = self._conn.execute(
            "SELECT id, name, display_name, role, password_hash, password_salt, "
            "password_params, wrapped_key_password, password_nonce "
            "FROM users WHERE name = ?",
            (name.strip(),),
        ).fetchone()
        if row is None:
            return None
        try:
            _PWHASH.verify(row[4], password)
        except VerifyMismatchError:
            return None
        kek = derive_kek(password, row[5], json.loads(row[6]))
        try:
            data_key = _unwrap(kek, row[7], row[8])
        except Exception:
            return None
        return Account(row[0], row[1], row[2], row[3]), data_key.hex()

    def change_password(self, name: str, old: str, new: str) -> tuple[Account, str]:
        """Re-wrap the data key with a new password KEK (no DB rekey)."""
        auth = self.authenticate(name, old)
        if auth is None:
            raise ValueError("the current password is wrong")
        return self._rewrap(auth[0], auth[1], new)

    def reset_with_recovery(
        self, name: str, recovery_key_hex: str, new_password: str
    ) -> tuple[Account, str]:
        """Recover with the registration key; the old password is not needed."""
        row = self._conn.execute(
            "SELECT id, name, display_name, role, wrapped_key_recovery, recovery_nonce "
            "FROM users WHERE name = ?",
            (name.strip(),),
        ).fetchone()
        if row is None:
            raise ValueError("no such account")
        try:
            data_key = _unwrap(
                bytes.fromhex(recovery_key_hex), row[4], row[5]
            )
        except Exception as exc:
            raise ValueError("that recovery key does not open this account") from exc
        account = Account(row[0], row[1], row[2], row[3])
        return self._rewrap(account, data_key.hex(), new_password)

    def _rewrap(
        self, account: Account, data_key_hex: str, new_password: str
    ) -> tuple[Account, str]:
        if not new_password:
            raise ValueError("a new password is required")
        data_key = bytes.fromhex(data_key_hex)
        salt = os.urandom(16).hex()
        params = dict(KEY_PARAMS)
        kek = derive_kek(new_password, salt, params)
        wrapped_password, password_nonce = _wrap(kek, data_key)
        self._conn.execute(
            "UPDATE users SET password_hash = ?, password_salt = ?, "
            "password_params = ?, wrapped_key_password = ?, password_nonce = ? "
            "WHERE id = ?",
            (
                _PWHASH.hash(new_password),
                salt,
                json.dumps(params),
                wrapped_password,
                password_nonce,
                account.id,
            ),
        )
        self._conn.commit()
        return account, data_key.hex()
