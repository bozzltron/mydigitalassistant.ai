#!/usr/bin/env python3
"""Break-glass account administration (P4 · T2).

Runs outside the app, so a broken login flow or a forgotten password is never a
lockout. It reads the same identity DB the app uses.

    python3 scripts/auth_admin.py list
    python3 scripts/auth_admin.py create --name michael --admin
    python3 scripts/auth_admin.py reset --name michael
    python3 scripts/auth_admin.py recover --name michael
    python3 scripts/auth_admin.py revoke --name michael

`create` prints the recovery key once. `recover` asks for that key; it is the only
alternative to the old password (per-user encryption has no escrow).
"""

from __future__ import annotations

import argparse
import getpass
import sys

from assistant.backend.auth.identity import IdentityStore, load_or_create_scheduler_key
from assistant.backend.config import settings


def _store() -> IdentityStore:
    if not settings.identity_key:
        print("IDENTITY_KEY is not set; add it to .env first.", file=sys.stderr)
        raise SystemExit(2)
    return IdentityStore(
        settings.identity_db_path,
        settings.identity_key,
        scheduler_key=load_or_create_scheduler_key(settings.scheduler_key_file),
    )


def _password() -> str:
    first = getpass.getpass("Password: ")
    again = getpass.getpass("Confirm: ")
    if first != again:
        print("The passwords do not match.", file=sys.stderr)
        raise SystemExit(1)
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list accounts")

    create = sub.add_parser("create", help="create an account")
    create.add_argument("--name", required=True)
    create.add_argument("--display-name")
    create.add_argument("--admin", action="store_true")

    reset = sub.add_parser("reset", help="change a password (old password needed)")
    reset.add_argument("--name", required=True)

    recover = sub.add_parser("recover", help="reset with the recovery key")
    recover.add_argument("--name", required=True)

    revoke = sub.add_parser("revoke", help="revoke every session for an account")
    revoke.add_argument("--name", required=True)

    args = parser.parse_args(argv)
    store = _store()

    if args.command == "list":
        accounts = store.list_accounts()
        if not accounts:
            print("No accounts. Create the first admin with: create --name <you> --admin")
            return 0
        for account in accounts:
            print(f"{account.id}\t{account.name}\t{account.role}")
        return 0

    if args.command == "create":
        password = _password()
        account, _data_key, recovery = store.create_account(
            args.name,
            password,
            display_name=args.display_name,
            role="admin" if args.admin else "adult",
        )
        print(f"Created {account.name!r} (id {account.id}, {account.role}).")
        print("Recovery key (shown once — store it safely):")
        print(f"  {recovery}")
        return 0

    if args.command == "reset":
        old = getpass.getpass("Current password: ")
        new = _password()
        account, _ = store.change_password(args.name, old, new)
        print(f"Password changed for {account.name!r}.")
        return 0

    if args.command == "recover":
        key = getpass.getpass("Recovery key: ").strip()
        new = _password()
        account, _ = store.reset_with_recovery(args.name, key, new)
        print(f"Recovered {account.name!r}.")
        return 0

    if args.command == "revoke":
        account = next(
            (a for a in store.list_accounts() if a.name == args.name), None
        )
        if account is None:
            print(f"No account named {args.name!r}.", file=sys.stderr)
            return 1
        store.revoke_user_sessions(account.id)
        print(f"Revoked every session for {account.name!r}.")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
