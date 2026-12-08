#!/usr/bin/env python3
"""Break-glass account administration (P4 · T2).

Runs outside the app, so a broken login flow or a forgotten password is never a
lockout. It reads the same identity DB the app uses.

    python3 scripts/auth_admin.py list
    python3 scripts/auth_admin.py create --name michael --admin
    python3 scripts/auth_admin.py reset --name michael
    python3 scripts/auth_admin.py recover --name michael
    python3 scripts/auth_admin.py revoke --name michael
    python3 scripts/auth_admin.py disable --name michael
    python3 scripts/auth_admin.py enable --name michael
    python3 scripts/auth_admin.py delete --name michael [--purge]
    python3 scripts/auth_admin.py restore --name michael

`create` prints the recovery key once. `recover` asks for that key; it is the only
alternative to the old password (per-user encryption has no escrow).

`disable` refuses login and revokes sessions, keeping the brain. `delete` retires
the account and keeps both the row and the encrypted brain file — the row holds
the only wrapped copy of the data key, so a hard delete would leave an unreadable
file. `restore` undoes that. `delete --purge` is the irreversible one: it removes
the row and `user-<id>.db`. The member's sandbox files are never deleted here.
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

    disable = sub.add_parser("disable", help="refuse login and revoke sessions")
    disable.add_argument("--name", required=True)

    enable = sub.add_parser("enable", help="allow login again")
    enable.add_argument("--name", required=True)

    restore = sub.add_parser("restore", help="undo a plain delete")
    restore.add_argument("--name", required=True)

    delete = sub.add_parser(
        "delete", help="retire the account; keep the encrypted brain unless --purge"
    )
    delete.add_argument("--name", required=True)
    delete.add_argument(
        "--purge",
        action="store_true",
        help="also delete the member's encrypted brain file (irreversible)",
    )

    args = parser.parse_args(argv)
    store = _store()

    if args.command == "list":
        accounts = store.list_accounts(include_disabled=True, include_deleted=True)
        if not accounts:
            print("No accounts. Create the first admin with: create --name <you> --admin")
            return 0
        for account in accounts:
            if account.deleted_at:
                state = "retired"
            elif account.disabled_at:
                state = "disabled"
            else:
                state = "enabled"
            print(f"{account.id}\t{account.name}\t{account.role}\t{state}")
        return 0

    if args.command == "create":
        password = _password()
        try:
            account, _data_key, recovery = store.create_account(
                args.name,
                password,
                display_name=args.display_name,
                role="admin" if args.admin else "adult",
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Created {account.name!r} (id {account.id}, {account.role}).")
        print("Recovery key (shown once — store it safely):")
        print(f"  {recovery}")
        return 0

    if args.command == "reset":
        old = getpass.getpass("Current password: ")
        new = _password()
        try:
            account, _ = store.change_password(args.name, old, new)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Password changed for {account.name!r}.")
        return 0

    if args.command == "recover":
        key = getpass.getpass("Recovery key: ").strip()
        new = _password()
        try:
            account, _ = store.reset_with_recovery(args.name, key, new)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Recovered {account.name!r}.")
        return 0

    if args.command == "revoke":
        account = store.get_account(args.name)
        if account is None:
            print(f"No account named {args.name!r}.", file=sys.stderr)
            return 1
        store.revoke_user_sessions(account.id)
        print(f"Revoked every session for {account.name!r}.")
        return 0

    if args.command in ("disable", "enable"):
        account = store.get_account(args.name)
        if account is None:
            print(f"No account named {args.name!r}.", file=sys.stderr)
            return 1
        if args.command == "enable" and account.deleted_at:
            print(
                f"{account.name!r} is retired. Use `restore --name {account.name}`.",
                file=sys.stderr,
            )
            return 1
        try:
            account = store.set_disabled(args.name, args.command == "disable")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"{account.name!r} is now {'disabled' if account.disabled_at else 'enabled'}.")
        if account.disabled_at:
            print("Its sessions were revoked and the encrypted brain was kept.")
            _warn_last_admin(store)
        return 0

    if args.command == "restore":
        try:
            account = store.restore_account(args.name)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if account.disabled_at:
            print(
                f"Restored {account.name!r}; it is still disabled. "
                f"Use `enable --name {account.name}`."
            )
        else:
            print(f"Restored {account.name!r}; it can sign in again.")
        return 0

    if args.command == "delete":
        account = store.get_account(args.name)
        if account is None:
            print(f"No account named {args.name!r}.", file=sys.stderr)
            return 1

        from pathlib import Path

        from assistant.backend.auth.brains import brain_path

        path = brain_path(account.id)
        if not args.purge:
            try:
                store.delete_account(args.name)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(
                f"Retired {account.name!r}. Its sessions are revoked and the "
                f"encrypted brain was kept at {path.name}; `restore --name "
                f"{account.name}` undoes this. Use --purge to delete it."
            )
            _warn_last_admin(store)
            return 0

        # Purge, in an order that can never leave a readable file with no row:
        # disable (no login can recreate an empty brain mid-purge), move the
        # files aside, delete the row, then remove the moved files. A failure
        # before the row delete rolls the rename back; after it, the leftover
        # is unreadable because no wrapped key exists.
        try:
            store.set_disabled(args.name, True)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        suffixes = ("", "-wal", "-shm")
        staged: list[tuple[Path, Path]] = []
        try:
            for suffix in suffixes:
                src = Path(f"{path}{suffix}")
                if src.exists():
                    dst = Path(f"{path}{suffix}.purging")
                    dst.unlink(missing_ok=True)
                    src.rename(dst)
                    staged.append((src, dst))
            store.delete_account(args.name, purge=True, brain_file=path)
        except Exception as exc:
            for src, dst in staged:
                try:
                    dst.rename(src)
                except OSError:
                    pass
            print(f"Purge aborted: {exc}", file=sys.stderr)
            return 1

        # Remove what we staged *and* any `.purging` residue from an earlier
        # purge that died between the rename and the row delete. That residue is
        # unreadable (its key row is gone), but it should not accumulate when the
        # operator retries the command.
        for suffix in suffixes:
            leftover = Path(f"{path}{suffix}.purging")
            try:
                leftover.unlink(missing_ok=True)
            except OSError as exc:
                print(f"warning: could not remove {leftover.name}: {exc}", file=sys.stderr)
        print(f"Purged {account.name!r} and {path.name}.")
        _warn_last_admin(store)
        return 0

    return 0


def _warn_last_admin(store: IdentityStore) -> None:
    """Warn when the operation left no enabled admin behind."""
    admins = [
        a
        for a in store.list_accounts(include_disabled=True, include_deleted=True)
        if a.role == "admin" and a.disabled_at is None and a.deleted_at is None
    ]
    if not admins:
        print(
            "Warning: there is no enabled admin left. Create one with "
            "`create --name <you> --admin`.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    raise SystemExit(main())
