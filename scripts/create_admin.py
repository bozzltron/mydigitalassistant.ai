#!/usr/bin/env python3
"""Create the first household admin (P4 · T1).

Run inside the backend image (or on the host with the package installed):

    python3 scripts/create_admin.py

The password is not echoed. The recovery key is printed **once**; without the
password or that key, the account's brain cannot be opened.
"""

from __future__ import annotations

import getpass
import sys

from assistant.backend.auth.identity import IdentityStore
from assistant.backend.config import settings


def main() -> int:
    if not settings.identity_key:
        print("IDENTITY_KEY is not set; add it to .env first.", file=sys.stderr)
        return 2
    store = IdentityStore(settings.identity_db_path, settings.identity_key)
    if store.admin_exists():
        print("An admin already exists.", file=sys.stderr)
        return 1

    name = input("Admin name: ").strip()
    password = getpass.getpass("Password: ")
    confirm = getpass.getpass("Confirm: ")
    if password != confirm:
        print("The passwords do not match.", file=sys.stderr)
        return 1

    account, _data_key, recovery = store.create_first_admin(name, password)
    print(f"Admin {account.name!r} created (id {account.id}).")
    print("Recovery key (shown once — store it somewhere safe):")
    print(f"  {recovery}")
    print(
        "Without the password or this key, this account's brain cannot be opened."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
