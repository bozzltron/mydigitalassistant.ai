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
    -- Host-held scheduler escrow: lets the 09:00 run open the brain without a
    -- login. A DB file stolen without this key file stays unreadable.
    wrapped_key_scheduler TEXT,
    scheduler_nonce TEXT,
    -- Set when an admin disables the account; login refuses and T5 revokes
    -- sessions. `deleted_at` retires an account while keeping its row, and
    -- therefore the only copies of its wrapped data key: the brain file is
    -- unreadable without them, so a hard delete is only ever `--purge`.
    disabled_at TEXT,
    deleted_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Server-side sessions. The token is stored hashed; the raw value lives only in
-- the client's HttpOnly cookie. `remember` sets the absolute cap to 30 days;
-- otherwise the session expires after an hour idle (sliding `last_seen`).
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    remember INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
"""

# Argon2id parameters for the key-encryption key. The password hash carries its
# own parameters in the Argon2 string; these are for the KEK, so a change is a
# migration (they are stored per user).
KEY_PARAMS = {"time_cost": 3, "memory_cost": 65536, "parallelism": 4, "hash_len": 32}

_PWHASH = PasswordHasher()


class AccountDisabledError(ValueError):
    """Raised by `authenticate` after the password is correct but the account is off.

    Covers both a disabled account and a retired (soft-deleted) one.
    """


@dataclass(frozen=True)
class Account:
    id: int
    name: str
    display_name: str | None
    role: str
    disabled_at: str | None = None
    deleted_at: str | None = None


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

    def __init__(
        self, db_path: str | Path, key: str, scheduler_key: bytes | None = None
    ) -> None:
        if not key:
            raise RuntimeError("IDENTITY_KEY is not set; the identity DB cannot open")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._key = key
        self._scheduler_key = scheduler_key
        self._conn = self._open()
        self._migrate()

    def _open(self):
        import sqlcipher3

        # The store is used from the event loop and, under TestClient, from a
        # worker thread; one connection at a time, so cross-thread use is safe.
        conn = sqlcipher3.connect(str(self.db_path), check_same_thread=False)
        conn.execute(f"PRAGMA key = '{self._key}'")
        conn.executescript(SCHEMA)
        return conn

    def _migrate(self) -> None:
        """Add columns to an identity DB created before they existed."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(users)")}
        for column in (
            "wrapped_key_scheduler",
            "scheduler_nonce",
            "disabled_at",
            "deleted_at",
        ):
            if column not in columns:
                self._conn.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")
        self._conn.commit()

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

        wrapped_scheduler = scheduler_nonce = None
        if self._scheduler_key is not None:
            wrapped_scheduler, scheduler_nonce = _wrap(self._scheduler_key, data_key)

        try:
            cur = self._conn.execute(
                "INSERT INTO users (name, display_name, password_hash, role, "
                "password_salt, password_params, wrapped_key_password, "
                "password_nonce, wrapped_key_recovery, recovery_nonce, "
                "wrapped_key_scheduler, scheduler_nonce) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    wrapped_scheduler,
                    scheduler_nonce,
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
            "password_params, wrapped_key_password, password_nonce, "
            "wrapped_key_scheduler, scheduler_nonce, disabled_at, deleted_at "
            "FROM users WHERE name = ?",
            (name.strip(),),
        ).fetchone()
        if row is None:
            return None
        try:
            _PWHASH.verify(row[4], password)
        except VerifyMismatchError:
            return None
        # Only someone with the correct password learns that the account is
        # off; a wrong password is indistinguishable from an unknown name.
        if row[11] or row[12]:
            raise AccountDisabledError(f"the account {row[1]!r} is not active")
        kek = derive_kek(password, row[5], json.loads(row[6]))
        try:
            data_key = _unwrap(kek, row[7], row[8])
        except Exception:
            return None
        # Lazy escrow: wrap the data key now that the password has unwrapped it.
        # This covers an account created before the scheduler key existed, and a
        # key file that was regenerated (a moved install): an escrow that no
        # longer unwraps with the current key is rewritten, so unattended runs
        # recover at the next login instead of being skipped forever.
        if self._scheduler_key is not None:
            escrow_ok = False
            if row[9] and row[10]:
                try:
                    _unwrap(self._scheduler_key, row[9], row[10])
                    escrow_ok = True
                except Exception:
                    escrow_ok = False
            if not escrow_ok:
                wrapped, nonce = _wrap(self._scheduler_key, data_key)
                self._conn.execute(
                    "UPDATE users SET wrapped_key_scheduler = ?, scheduler_nonce = ? "
                    "WHERE id = ?",
                    (wrapped, nonce, row[0]),
                )
                self._conn.commit()
        return Account(row[0], row[1], row[2], row[3], row[11], row[12]), data_key.hex()

    def data_key_for_scheduler(self, name: str) -> str | None:
        """Unwrap a user's data key with the host scheduler key (unattended runs)."""
        if self._scheduler_key is None:
            return None
        row = self._conn.execute(
            "SELECT wrapped_key_scheduler, scheduler_nonce FROM users WHERE name = ?",
            (name.strip(),),
        ).fetchone()
        if row is None or not row[0] or not row[1]:
            return None
        try:
            return _unwrap(self._scheduler_key, row[0], row[1]).hex()
        except Exception:
            return None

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
            "SELECT id, name, display_name, role, wrapped_key_recovery, recovery_nonce, "
            "disabled_at, deleted_at FROM users WHERE name = ?",
            (name.strip(),),
        ).fetchone()
        if row is None:
            raise ValueError("no such account")
        if row[6] or row[7]:
            # Recovery would succeed and still leave no access. Refuse before it
            # rewrites the password, so "recovered" never means "still locked out".
            raise AccountDisabledError(f"the account {row[1]!r} is not active")
        try:
            data_key = _unwrap(
                bytes.fromhex(recovery_key_hex), row[4], row[5]
            )
        except Exception as exc:
            raise ValueError("that recovery key does not open this account") from exc
        account = Account(row[0], row[1], row[2], row[3], row[6], row[7])
        return self._rewrap(account, data_key.hex(), new_password)

    # -- sessions ---------------------------------------------------------

    IDLE_SECONDS = 3600
    REMEMBER_SECONDS = 30 * 24 * 3600

    def create_session(self, user_id: int, remember: bool = False) -> tuple[str, int]:
        """Create a session. Returns (raw_token, max_age_seconds).

        The raw token is never stored; only its SHA-256. `remember` caps the
        session at 30 days; otherwise it is idle-expired after an hour.
        """
        import hashlib
        import secrets
        from datetime import UTC, datetime, timedelta

        token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        expires = now + timedelta(
            seconds=self.REMEMBER_SECONDS if remember else self.IDLE_SECONDS
        )
        self._conn.execute(
            "INSERT INTO auth_sessions (token_hash, user_id, created_at, last_seen, "
            "expires_at, remember) VALUES (?, ?, ?, ?, ?, ?)",
            (
                hashlib.sha256(token.encode()).hexdigest(),
                user_id,
                now.isoformat(),
                now.isoformat(),
                expires.isoformat(),
                1 if remember else 0,
            ),
        )
        self._conn.commit()
        return token, (self.REMEMBER_SECONDS if remember else self.IDLE_SECONDS)

    def resolve_session(self, token: str) -> Account | None:
        """Return the account for a live session, or None (and prune an expired one)."""
        import hashlib
        from datetime import UTC, datetime, timedelta

        if not token:
            return None
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        row = self._conn.execute(
            "SELECT s.user_id, s.last_seen, s.expires_at, s.remember, u.id, u.name, "
            "u.display_name, u.role, u.disabled_at, u.deleted_at "
            "FROM auth_sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ?",
            (token_hash,),
        ).fetchone()
        if row is None:
            return None
        if row[8] or row[9]:
            # Disabling/retiring revokes sessions, so this is a defensive
            # backstop: a session must never outlive the account's active state.
            self._conn.execute(
                "DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,)
            )
            self._conn.commit()
            return None
        now = datetime.now(UTC)
        last_seen = datetime.fromisoformat(row[1])
        expires = datetime.fromisoformat(row[2])
        idle_cap = timedelta(seconds=self.IDLE_SECONDS)
        if (not row[3] and now - last_seen > idle_cap) or now > expires:
            self._conn.execute(
                "DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,)
            )
            self._conn.commit()
            return None
        self._conn.execute(
            "UPDATE auth_sessions SET last_seen = ? WHERE token_hash = ?",
            (now.isoformat(), token_hash),
        )
        self._conn.commit()
        return Account(row[4], row[5], row[6], row[7], row[8], row[9])

    def revoke_session(self, token: str) -> None:
        import hashlib

        self._conn.execute(
            "DELETE FROM auth_sessions WHERE token_hash = ?",
            (hashlib.sha256(token.encode()).hexdigest(),),
        )
        self._conn.commit()

    def revoke_user_sessions(self, user_id: int) -> None:
        self._conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
        self._conn.commit()

    def list_accounts(
        self, include_disabled: bool = False, include_deleted: bool = False
    ) -> list[Account]:
        """Accounts, active only by default.

        The scheduler iterates this list, so a disabled or retired member's
        tasks stop firing. The admin CLI opts into the other states to manage
        them.
        """
        query = "SELECT id, name, display_name, role, disabled_at, deleted_at FROM users"
        clauses = []
        if not include_disabled:
            clauses.append("disabled_at IS NULL")
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        rows = self._conn.execute(query + " ORDER BY id").fetchall()
        return [Account(*row) for row in rows]

    def get_account(self, name: str) -> Account | None:
        row = self._conn.execute(
            "SELECT id, name, display_name, role, disabled_at, deleted_at "
            "FROM users WHERE name = ?",
            (name.strip(),),
        ).fetchone()
        return Account(*row) if row else None

    def set_disabled(self, name: str, disabled: bool) -> Account:
        """Turn an account off (or back on). Disabling revokes every session."""
        account = self.get_account(name)
        if account is None:
            raise ValueError(f"no account named {name!r}")
        from datetime import UTC, datetime

        stamp = datetime.now(UTC).isoformat() if disabled else None
        self._conn.execute(
            "UPDATE users SET disabled_at = ? WHERE id = ?", (stamp, account.id)
        )
        self._conn.commit()
        if disabled:
            self.revoke_user_sessions(account.id)
        return self.get_account(name)  # type: ignore[return-value]

    def delete_account(
        self,
        name: str,
        purge: bool = False,
        *,
        brain_file: str | Path | None = None,
    ) -> Account:
        """Retire an account, or remove it outright with `purge`.

        A plain delete keeps the row (and therefore the wrapped data key) so the
        brain file stays recoverable: deleting the row would leave an encrypted
        file with no way to unwrap it.

        `purge` is the irreversible one. The caller must first move the brain
        file out of the way and pass its path: deleting the row while the file
        still sits at the brain path would orphan it with no key, and a failed
        unlink after the commit could never be retried. The store refuses the
        half-done state.
        """
        account = self.get_account(name)
        if account is None:
            raise ValueError(f"no account named {name!r}")
        if purge:
            if brain_file is None:
                raise ValueError("purge requires the brain file path")
            if Path(brain_file).exists():
                raise ValueError(
                    "the brain file is still in place; move it before deleting the row"
                )
        self.revoke_user_sessions(account.id)
        if purge:
            # SQLite foreign keys are not enabled on this connection, so the
            # sessions are deleted explicitly rather than by ON DELETE CASCADE.
            self._conn.execute("DELETE FROM users WHERE id = ?", (account.id,))
        else:
            from datetime import UTC, datetime

            # Only the retirement flag: a disable an admin set separately must
            # survive a later restore. Login already refuses either state.
            self._conn.execute(
                "UPDATE users SET deleted_at = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), account.id),
            )
        self._conn.commit()
        return account

    def restore_account(self, name: str) -> Account:
        """Undo a plain delete. A separate admin disable is left in place."""
        account = self.get_account(name)
        if account is None:
            raise ValueError(f"no account named {name!r}")
        self._conn.execute(
            "UPDATE users SET deleted_at = NULL WHERE id = ?",
            (account.id,),
        )
        self._conn.commit()
        return self.get_account(name)  # type: ignore[return-value]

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
        # A password change or recovery invalidates every other session.
        self.revoke_user_sessions(account.id)
        return account, data_key.hex()


def load_or_create_scheduler_key(path: str | Path) -> bytes:
    """The host-held escrow key: read it, or generate a 0600 file on first use.

    It lives on the brain volume, separate from the identity DB. A stolen DB file
    without this file stays unreadable; a stolen whole volume is not protected —
    that is the escrow's stated limit.
    """
    key_path = Path(path)
    if key_path.exists():
        data = bytes.fromhex(key_path.read_text(encoding="utf-8").strip())
        if len(data) != 32:
            raise ValueError(f"scheduler key at {key_path} is not 32 bytes")
        return data
    key = os.urandom(32)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(key.hex(), encoding="utf-8")
    key_path.chmod(0o600)
    return key
