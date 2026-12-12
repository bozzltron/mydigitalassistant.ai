#!/usr/bin/env python3
"""Encrypt a plain brain in place, with the account key it already has.

Since 2026-12-12 a connection is encrypted when it has a key, so a per-account
brain created while `DB_KEY` was unset is plain but keyed: it has to be encrypted
before it can open again. The brain must not be open by the app while this runs —
the operation renames files.

    docker compose stop assistant
    docker compose run --rm assistant python -m assistant.scripts.encrypt_brain --user alice
    docker compose start assistant

`--path` targets a specific file (the key still comes from the named account);
`--dry-run` reports without writing anything.

The account key is unwrapped with the host scheduler key, so no password is
needed. The original is kept as `<brain>.plain-<timestamp>.db`.
"""

from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request
from pathlib import Path

from assistant.backend.auth.brains import brain_path
from assistant.backend.auth.identity import IdentityStore, load_or_create_scheduler_key
from assistant.backend.config import settings
from assistant.backend.db import sqlcipher
from assistant.backend.memory.encrypt import encrypt_in_place


def _backend_is_up() -> bool:
    """True when the app container answers on the Compose network."""
    try:
        with urllib.request.urlopen("http://assistant:8000/healthz", timeout=1.5) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Encrypt a plain brain in place.")
    parser.add_argument("--user", required=True, help="account whose key encrypts the brain")
    parser.add_argument("--path", help="brain file (defaults to that account's brain)")
    parser.add_argument("--dry-run", action="store_true", help="report, write nothing")
    parser.add_argument(
        "--force",
        action="store_true",
        help="run even if the backend is answering (it must not be holding the file)",
    )
    args = parser.parse_args(argv)

    if args.user:
        if not settings.identity_key:
            print("IDENTITY_KEY is not set; cannot unwrap an account key.", file=sys.stderr)
            return 2
        identity = IdentityStore(
            settings.identity_db_path,
            settings.identity_key,
            scheduler_key=load_or_create_scheduler_key(settings.scheduler_key_file),
        )
        account = identity.get_account(args.user)
        if account is None:
            print(f"No account named {args.user!r}.", file=sys.stderr)
            return 1
        target = Path(args.path) if args.path else brain_path(account.id)
        key = identity.data_key_for_scheduler(args.user)
        if not key:
            print(
                f"{args.user} has no scheduler-wrapped key, so this command cannot open "
                "the brain unattended. Sign in once as that member, then retry.",
                file=sys.stderr,
            )
            return 1
    else:
        # No account: the shared brain, encrypted with the legacy DB_KEY.
        target = Path(args.path) if args.path else Path(settings.database_path)
        key = settings.db_key
        if not key:
            print(
                "No key to encrypt with: pass --user <name>, or set DB_KEY in .env.",
                file=sys.stderr,
            )
            return 2

    if not target.exists():
        print(f"No brain at {target}.", file=sys.stderr)
        return 1

    state = sqlcipher._looks_encrypted(target)
    if state is True:
        print(f"{target} is already encrypted; nothing to do.")
        return 0
    if state is None:
        print(f"{target} is empty or not a database; refusing to touch it.", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"Would encrypt {target} with {args.user}'s key and keep the plain original.")
        return 0

    if _backend_is_up() and not args.force:
        print(
            "The backend is running and may hold this brain open. Stop it first "
            "(`docker compose stop assistant`), or pass --force if you know it does not.",
            file=sys.stderr,
        )
        return 1

    try:
        result = encrypt_in_place(target, key)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1

    rows = ", ".join(f"{table}={count}" for table, count in result["rows"].items() if count > 0)
    print(f"Encrypted {result['path']}")
    print(f"Original kept at {result['backup']}")
    if rows:
        print(f"Verified row counts: {rows}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
