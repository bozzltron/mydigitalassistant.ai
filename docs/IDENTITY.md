# Identity, sessions and per-user brains (P4)

The assistant can serve a household: each member signs in, and each member's memory
lives in **their own encrypted database** — encrypted because it has a key, whether or not
`DB_KEY` is set (see `docs/SECURITY.md`). This page is the operator's map of that
system. It is not a claim that the app is internet-safe — it is host-only by design
(see `SECURITY.md` and `DEPLOYMENT_MODES.md`).

## The model

| Piece | Where | What it holds |
|---|---|---|
| Identity DB | `IDENTITY_DB_PATH` (`/app/brain/identity.db`) | accounts, Argon2id password hashes, **wrapped** data keys, server-side sessions |
| Member brain | `DATABASE_PATH`'s directory + `user-<id>.db` | that member's frames, slots, associations, episodes, alerts, tasks |
| Legacy brain | `DATABASE_PATH` | the pre-P4 shared brain; read only after migration, and only with `AUTH_ENABLED=false` |
| Scheduler key | `SCHEDULER_KEY_FILE` (`/app/brain/scheduler.key`, 0600) | host escrow that unwraps a brain key for unattended runs |

The identity DB is encrypted with `IDENTITY_KEY`. Losing that key loses every
account's wrapped data key, which loses every brain. Back it up with the brain.

### Keys

A member's brain is encrypted with a random 32-byte **data key**. The data key is
wrapped three ways:

1. by a password-derived **KEK** (Argon2id, per-account salt and parameters);
2. by a **recovery key**, generated at registration and shown once;
3. by the host **scheduler key**, so the 09:00 run can open the brain with nobody
   present.

The plaintext data key is never stored. It is unwrapped at login and held in the
backend process for the session. A password change or recovery reset **re-wraps the
same data key**, so the brain is not re-encrypted and no memory is lost. There is no
other copy: without the password or the recovery key, the brain cannot be opened.

The unwrapped key is cached in memory only; no plaintext key is written to disk. A
backend restart empties that cache, but a **live session recovers its key through the
host escrow** — the same key the scheduler uses for unattended runs — because the
session row is the proof of sign-in and the escrow is only the recovery path. So
`remember me` really lasts its 30 days across rebuilds and restarts. A session that
expires, is revoked, or is logged out has no row to recover from, and a restart with
the escrow file missing asks for the password again.

## Sign-in and sessions

- `POST /auth/login` verifies the password, unwraps the data key, creates a
  server-side session (token stored hashed, raw token in an HttpOnly `SameSite=Lax`
  cookie), and rate-limits repeated failures.
- Sessions idle-expire after **1 hour**; `remember me` caps a session at **30 days**.
  A live session also survives a backend restart: it recovers its data key from the
  host escrow (below).
- `POST /auth/logout` revokes the session and drops the cached key.
- Dev and prod both serve `https://localhost` (ports 8443/8444). Cookies are
  scoped by host, not port, so each environment sets `SESSION_COOKIE_NAME`
  (`session_dev` / `session_prod`); otherwise logging in to one signs you out
  of the other.
- `POST /auth/recover` resets the password with the recovery key.

With `AUTH_ENABLED=true`, every data route requires a session. `/auth/*`, `/health`,
`/healthz`, `/chat-ui`, `/brain-ui` and the SPA shell stay public so the login page can
load. The backend never takes the acting member from a query parameter: `get_store`
resolves the session and opens **that** account's brain.

## Per-account files

Memory is isolated by database. Files are isolated by directory:

- the **first account (id 1)** keeps the original sandbox root (`/app/data`), because
  the migration moved the existing single-user brain — whose file frames point at paths
  relative to that root — to the first admin;
- **every other account** gets `/app/data/users/<id>`.

The root is bound per request/turn (and per scheduled run), so two members in flight at
once cannot see each other's files. Path traversal and symlink checks apply inside each
root.

## The scheduler per member

`start_scheduler(provide_brains)` asks a provider for one brain per account each poll
cycle. New accounts get their tasks on the next tick without a restart. Each account's
brain is opened with the host escrow key. An account whose escrow cannot be unwrapped
is skipped with a warning; the rest of the household keeps running.

Housekeeping (heartbeat, embedding top-up, consolidation, backup, summarization) runs
per brain on its own timer state. Backups land in the brain directory as encrypted
copies; the key is not in them.

## Rollout and break-glass

`AUTH_ENABLED` defaults **false**: the app runs as before against the legacy brain. The
intended sequence on an existing install is:

1. `scripts/migrate_brain.py` — copy the legacy brain into the first admin's
   `user-<id>.db`, verifying every table's row counts, leaving the original untouched.
2. Set `AUTH_ENABLED=true` and restart.
3. Sign in. Data routes now read the per-user brain.

If a login breaks, `scripts/auth_admin.py` is the local break-glass: list accounts,
create one, reset a password, recover with the recovery key, revoke sessions. It talks
to the identity DB directly, so it works when the app cannot. Setting
`AUTH_ENABLED=false` and restarting also restores the legacy route — the migrated file
is not modified by the app until the switch is on.

**The HTTP CLI signs in like a browser.** With `AUTH_ENABLED=true`:

```bash
assistant login            # prompts for name + password, stores the cookie
assistant chat
assistant logout           # revokes the session and deletes the saved cookie
```

The cookie lives in `~/.assistant/sessions.json` (0600), keyed by backend URL, so a
dev and a prod backend keep separate sessions. A command that 401s says to run
`assistant login`. The local scripts (`auth_admin.py`, `migrate_brain.py`) still
work without a session because they talk to the databases directly.

## Account lifecycle

`scripts/auth_admin.py` is the admin surface (there is no UI for it yet):

| Command | Effect |
|---|---|
| `disable --name N` | refuses login (403), revokes every session, stops the scheduler for that account. The brain and key are untouched. |
| `enable --name N` | allows login again. |
| `delete --name N` | **retires** the account: revokes sessions, hides it from login and the scheduler, keeps the identity row and the brain file. `restore` undoes it. |
| `restore --name N` | undoes a plain delete. A separate admin `disable` is left in place, so the account may still need `enable`. |
| `delete --name N --purge` | removes the identity row **and** `brain/user-<id>.db`. Irreversible. |

A plain delete is deliberately not a hard delete. The identity row holds the only
wrapped copies of the data key, so deleting the row would leave an encrypted file
that nothing can unwrap. Retiring the row is what makes "keep the encrypted brain"
mean something. `--purge` is the explicit irreversible path.

Disabling or retiring an account does **not** delete its sandbox files or its
scheduler backups; those are separate on-disk artifacts. Purging the brain removes
`user-<id>.db` and its WAL sidecars only.

`--purge` is ordered so it cannot leave a readable file with no row: the account is
disabled, the brain files are moved to `*.purging`, the row is deleted, then the
moved files are removed. A failure before the row delete renames them back; a failure
after it leaves an unreadable orphan, never a working brain whose key is gone.

## What is not isolated

- The model (Ollama), search (SearXNG/Brave), the scheduler key and the backup
  directory are shared host resources.
- The map file (`GET/PUT /map`) is a sandbox file, so it follows the per-account
  sandbox: account 1's map is at the root, another account's is under its own
  directory. It is not memory, and it is not a household-wide view.
- Another OS user with read access to the brain directory and the scheduler key can
  open the brains. Host-only means the OS account boundary is the trust boundary;
  `docker-compose` keeps the backend off the network and Caddy on loopback.

## Tests

- `assistant/tests/test_per_user_store.py` — the session selects its own brain, a route
  without a session is 401, no fallback to the shared brain, a foreign key cannot open a
  file, tools follow the task, the scheduler opens one brain per account.
- `assistant/tests/test_api.py` (auth section) — login, rate limit, logout, recovery.
- `assistant/experiments/per_user_db/` — the T0 spike that chose one DB per user.
