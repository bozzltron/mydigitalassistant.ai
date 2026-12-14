"""SQLCipher connection helpers.

Provides explicit, per-connection encryption factories. Encryption is no longer
applied by globally patching ``sys.modules["sqlite3"]``; callers choose plain or
encrypted connections as needed.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

# Capture the vanilla sqlite3 connect function before anything else can patch it.
_sqlite3_connect = sqlite3.connect


def _sqlcipher_module() -> Any:
    """Return the sqlcipher3 module, raising if unavailable."""
    try:
        import sqlcipher3
    except ImportError as exc:
        raise RuntimeError(
            "DB_KEY is set but sqlcipher3 is not installed. "
            "Install with: pip install sqlcipher3"
        ) from exc
    return sqlcipher3


# Methods that may raise sqlcipher3 exceptions and need translating to the
# stdlib sqlite3 exception classes so callers can catch them uniformly.
_SQLCIPHER_WRAPPED_METHODS = frozenset(
    {
        "backup",
        "close",
        "commit",
        "create_aggregate",
        "create_collation",
        "create_function",
        "create_window_function",
        "cursor",
        "enable_load_extension",
        "execute",
        "executemany",
        "executescript",
        "interrupt",
        "load_extension",
        "rollback",
        "set_authorizer",
        "set_busy_handler",
        "set_busy_timeout",
        "set_key",
        "set_progress_handler",
        "set_trace_callback",
    }
)


def _translate_sqlcipher_exception(exc: BaseException) -> BaseException:
    """Return an equivalent stdlib sqlite3 exception for a sqlcipher3 one."""
    import sqlcipher3

    # Check most-specific classes first so IntegrityError maps to
    # sqlite3.IntegrityError, not sqlite3.DatabaseError or sqlite3.Error.
    for name in (
        "IntegrityError",
        "OperationalError",
        "InternalError",
        "ProgrammingError",
        "NotSupportedError",
        "DataError",
        "DatabaseError",
        "InterfaceError",
        "Error",
        "Warning",
    ):
        if isinstance(exc, getattr(sqlcipher3.dbapi2, name, ())):
            sqlite_exc_cls = getattr(sqlite3, name, None)
            if sqlite_exc_cls is not None:
                return sqlite_exc_cls(*exc.args)
    return exc


class _SqlcipherConnectionWrapper:
    """Wrap a sqlcipher3 connection so it raises stdlib sqlite3 exceptions."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._conn, name)
        if name in _SQLCIPHER_WRAPPED_METHODS and callable(attr):
            if name == "backup":
                return self._backup

            def wrapped(*args: Any, **kwargs: Any) -> Any:
                try:
                    return attr(*args, **kwargs)
                except Exception as exc:
                    raise _translate_sqlcipher_exception(exc) from None

            return wrapped
        return attr

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_conn":
            super().__setattr__(name, value)
        elif hasattr(self._conn, name):
            setattr(self._conn, name, value)
        else:
            super().__setattr__(name, value)

    def _backup(self, dst: Any, *args: Any, **kwargs: Any) -> Any:
        """Unwrap the destination so sqlcipher3 sees a native Connection."""
        raw_dst = dst._conn if isinstance(dst, _SqlcipherConnectionWrapper) else dst
        try:
            return self._conn.backup(raw_dst, *args, **kwargs)
        except Exception as exc:
            raise _translate_sqlcipher_exception(exc) from None

    def __enter__(self) -> _SqlcipherConnectionWrapper:
        self._conn.__enter__()
        return self

    def __exit__(self, *args: Any, **kwargs: Any) -> Any:
        return self._conn.__exit__(*args, **kwargs)


def _connection_key(key: str | None) -> str | None:
    """The key this connection should open with: its own, else the shared DB_KEY.

    One rule for the whole application: **a connection is encrypted if and only if
    it has a key.** A per-account brain passes its data key; a single-brain install
    passes none and inherits `DB_KEY`. `DB_KEY` no longer vetoes an explicit key,
    which is what made per-account encryption depend on an unrelated global switch
    and left brains holding a key while stored as plain SQLite.
    """
    if key:
        return key
    from assistant.backend.config import settings

    return settings.db_key or None


# A plain SQLite database begins with this 16-byte header. SQLCipher replaces it with a
# random salt, so the presence of the header is a definitive "this file is not encrypted".
_SQLITE_HEADER = b"SQLite format 3\x00"

# (path, expected) pairs already checked in this process. The on-disk format cannot
# change while a process runs, but the *expectation* can — a keyless open of a path
# followed by a keyed one used to skip the check because the path was cached, and the
# connection then failed at its first statement with the raw SQLCipher error this
# module exists to translate.
_encryption_checked: set[tuple[str, bool]] = set()


def _looks_encrypted(database: str | Path) -> bool | None:
    """True for an encrypted file, False for plain SQLite, None when undecidable.

    ``None`` means there is nothing to judge: a path that does not exist yet, a file
    under 16 bytes (SQLCipher writes its salt on first use), or a non-file database.
    """
    name = str(database)
    if name == ":memory:" or name.startswith("file:"):
        return None
    path = Path(name)
    try:
        if path.stat().st_size < 16:
            return None
        with path.open("rb") as handle:
            header = handle.read(16)
    except OSError:
        return None
    return header != _SQLITE_HEADER


def _ensure_encryption_matches(
    database: str | Path, *, encrypted: bool, key_source: str = "DB_KEY"
) -> None:
    """Refuse to open a brain whose on-disk format disagrees with the configuration.

    Both mismatch directions fail with a message that names the wrong thing: an
    unencrypted database opened with a key reports ``hmac check failed for pgno=1``, and
    an encrypted one opened without a key reports ``file is not a database``. Neither
    says "your key and your database disagree". The first direction is worse than a bad
    error — if the config says the brain is encrypted and it is not, the user believes
    their most sensitive data is protected when it is not.

    Deliberately not a warning: there is no correct silent behaviour here. Failing at
    startup, once, with the reason and the two ways out, is the whole fix.
    """
    name = str(database)
    if (name, encrypted) in _encryption_checked or name == ":memory:" or name.startswith("file:"):
        return
    state = _looks_encrypted(database)
    if state is None:
        return
    if state and not encrypted:
        raise RuntimeError(
            f"The database at {name} is ENCRYPTED, but no key is available. "
            "Sign in as the account that owns it, or — if this is the shared brain — "
            "set DB_KEY in .env to the key that created it. "
            "See docs/SECURITY.md §'The brain will not open'."
        )
    if not state and encrypted:
        raise RuntimeError(
            f"The database at {name} is NOT encrypted, so {key_source} cannot read it "
            "(the raw error is 'hmac check failed for pgno=1'). It was created before "
            "this key applied. Encrypt it in place with "
            f"`assistant db encrypt --path {name}`, or remove the key if this brain is "
            "meant to stay plain. See docs/SECURITY.md §'The brain will not open'."
        )
    _encryption_checked.add((name, encrypted))


def connect_plain(database: str | Path, **kwargs: Any) -> Any:
    """Open a plain (unencrypted) SQLite connection.

    `key` is accepted and discarded: callers hold a key that may be `None` (the
    per-account brain path) and should not have to branch on encryption before
    opening a connection. Passing it through made plain mode raise
    `TypeError: 'key' is an invalid keyword argument for Connection()`, which the
    plain CI suite caught and the encrypted suite never could.
    """
    kwargs.pop("key", None)
    return _sqlite3_connect(str(database), **kwargs)


def connect_encrypted(
    database: str | Path, *, key: str | None = None, **kwargs: Any
) -> Any:
    """Open an encrypted SQLCipher connection.

    `key` defaults to the configured DB_KEY (the shared brain); a per-user brain
    passes its own data key.
    """
    from assistant.backend.config import settings

    key = key or settings.db_key
    if not key:
        raise ValueError("DB_KEY is not set. Cannot open encrypted database.")

    sqlcipher3 = _sqlcipher_module()
    conn = sqlcipher3.connect(str(database), **kwargs)
    conn.execute(f"PRAGMA key = '{key}'")
    return _SqlcipherConnectionWrapper(conn)


def connect(database: str | Path, *, encrypted: bool | None = None, **kwargs: Any) -> Any:
    """Open a SQLite connection in the format its key asks for.

    ``encrypted`` defaults to ``True`` when the connection has a key — the one passed
    in, or ``DB_KEY`` when none was. A requested encryption that cannot be applied
    raises: it never falls back to plain SQLite, because that would write a brain the
    configuration believes is encrypted.
    """
    connection_key = _connection_key(kwargs.get("key"))
    if encrypted is None:
        encrypted = connection_key is not None

    _ensure_encryption_matches(
        database,
        encrypted=encrypted,
        key_source="this account's key" if kwargs.get("key") else "DB_KEY",
    )
    if encrypted:
        return connect_encrypted(database, **kwargs)
    return connect_plain(database, **kwargs)


def aiosqlite_connect_plain(database: str | Path, **kwargs: Any) -> Any:
    """Open an async plain SQLite connection."""
    import aiosqlite

    def connector() -> Any:
        return _sqlite3_connect(str(database), **kwargs)

    return aiosqlite.Connection(connector, kwargs.pop("iter_chunk_size", 64))


def aiosqlite_connect_encrypted(
    database: str | Path, *, key: str | None = None, **kwargs: Any
) -> Any:
    """Open an async encrypted SQLCipher connection (per-user `key` or DB_KEY)."""
    from assistant.backend.config import settings

    key = key or settings.db_key
    if not key:
        raise ValueError("DB_KEY is not set. Cannot open encrypted database.")

    import aiosqlite

    sqlcipher3 = _sqlcipher_module()

    def connector() -> Any:
        conn = sqlcipher3.connect(str(database), **kwargs)
        conn.execute(f"PRAGMA key = '{key}'")
        return _SqlcipherConnectionWrapper(conn)

    return aiosqlite.Connection(connector, kwargs.pop("iter_chunk_size", 64))


def aiosqlite_connect(
    database: str | Path,
    *,
    encrypted: bool | None = None,
    key: str | None = None,
    **kwargs: Any,
) -> Any:
    """Open an async SQLite connection.

    ``encrypted`` defaults to ``True`` when the connection has a key: ``key`` for a
    per-account brain, ``DB_KEY`` when none was passed.
    """
    connection_key = _connection_key(key)
    if encrypted is None:
        encrypted = connection_key is not None

    _ensure_encryption_matches(
        database,
        encrypted=encrypted,
        key_source="this account's key" if key else "DB_KEY",
    )
    if encrypted:
        return aiosqlite_connect_encrypted(database, key=key, **kwargs)
    return aiosqlite_connect_plain(database, **kwargs)


# SQLite/SQLCipher errors a *fresh* connection can clear on retry.
#
# The one this exists for: SQLCipher derives its key lazily on a connection's
# first read, taking the database salt from page 1. Under concurrent WAL
# checkpoints that read can transiently fail to authenticate — SQLCipher logs
# "hmac check failed for pgno=1" and the failure surfaces as "disk I/O error" —
# then succeed on the next connection. It is a retryable read race, not
# corruption (``PRAGMA cipher_integrity_check`` still passes), so a new
# connection is the right response instead of failing the user's turn.
_TRANSIENT_IO_MARKERS = (
    "disk i/o error",
    "database is locked",
    "database table is locked",
    "unable to open database",
)


def is_transient_io_error(exc: BaseException) -> bool:
    """True for SQLite errors that a fresh attempt can plausibly clear."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _TRANSIENT_IO_MARKERS)


async def aiosqlite_connect_checked(
    database: str | Path,
    *,
    encrypted: bool | None = None,
    key: str | None = None,
    attempts: int = 3,
    base_delay: float = 0.05,
    **kwargs: Any,
) -> Any:
    """Open an async connection and force SQLCipher's lazy key derivation now.

    The first read on an encrypted connection derives the key from page 1, so a
    transient page-1 read failure would otherwise surface in the middle of a
    caller's query. Validating here turns it into a retry on a fresh connection,
    with a warning logged so the event is visible rather than silently swallowed.
    Non-transient errors (and a persistent I/O failure) still raise.
    """
    last_exc: BaseException | None = None
    for attempt in range(attempts):
        db = await aiosqlite_connect(database, encrypted=encrypted, key=key, **kwargs)
        try:
            # Forces the key derivation and the page-1 read.
            await db.execute_fetchall("SELECT count(*) FROM sqlite_master")
            return db
        except sqlite3.OperationalError as exc:
            try:
                await db.close()
            except Exception:
                _logger.debug("Closing a failed DB connection also failed", exc_info=True)
            last_exc = exc
            if attempt >= attempts - 1 or not is_transient_io_error(exc):
                raise
            _logger.warning(
                "Transient DB I/O error opening %s (attempt %d/%d): %s; retrying",
                database,
                attempt + 1,
                attempts,
                exc,
            )
            await asyncio.sleep(base_delay * (2**attempt))

    # Unreachable: the loop either returns or raises.
    assert last_exc is not None
    raise last_exc


@asynccontextmanager
async def open_checked_db(
    database: str | Path,
    *,
    encrypted: bool | None = None,
    key: str | None = None,
    **kwargs: Any,
) -> AsyncGenerator[Any, None]:
    """``aiosqlite_connect_checked`` as an async context manager that closes on exit.

    For the many call sites that used ``async with aiosqlite_connect(...)`` and
    want the transient-I/O retry without managing the connection themselves.
    """
    db = await aiosqlite_connect_checked(
        database, encrypted=encrypted, key=key, **kwargs
    )
    # Foreign keys ON here, not only in `MemoryStore._open` (B-52). Consolidation,
    # metadata and the scheduler write through this helper, and without the pragma
    # a delete can orphan `slot_history` and `episode_embeddings` rows — the audit
    # found 57 + 2 already orphaned. Controlled import/export opens its own
    # connection and sets OFF explicitly (backup.py), so it is unaffected.
    await db.execute("PRAGMA foreign_keys = ON")
    try:
        yield db
    finally:
        await db.close()
