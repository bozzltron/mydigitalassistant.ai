# Upgrading a machine

**Short version: `git pull`, rebuild, done — unless the install predates P4.**
An install without an identity DB (auth/identity & per-user brains) needs the
one-time P4 migration below; after that the brain volume is never touched by a
normal upgrade.

```bash
git pull
docker compose up -d --build                    # dev  → https://localhost:8443
docker compose -f docker-compose.prod.yml up -d --build   # prod → https://localhost:8444
```

## Why most upgrades have no migration

- **The brain schema has no migration runner and no `ALTER TABLE`.** Every table is
  `CREATE TABLE IF NOT EXISTS`, and `init_db` runs at startup — a **no-op on an existing
  brain**. A release that changes a table shape would need a real migration; none so far
  has, and this is the place to say so when one does.
- **The volume holds the brain and is not modified by an upgrade.** `docker compose up`
  replaces the container image, not the named volume.
- **No new models to pull.** Roles are added behind env vars and models are opt-in; a
  release that *adds* a required model must say so here (see the fleet in
  `docs/MODEL_SELECTION.md`).

## P4 migration — identity & per-user brains (one time)

This is the exception to "no migration": before P4 the app had one shared brain
(`assistant.db`, or `assistant.dev.db` on dev). P4 gives each household member a
separate encrypted brain (`user-<id>.db`) behind a login, so the existing brain
must be copied to the first admin's file once.

### On an existing install

1. **Back up the volume first.** The migration never modifies the source brain,
   but a copy is one command:

   ```bash
   docker run --rm -v mydigitalassistantai-dev_assistant-data:/brain \
     -v "$PWD":/out alpine \
     tar czf /out/brain-before-p4.tgz -C /brain .
   ```

   (Prod: `mydigitalassistantai_assistant-data`.)

2. **Put the two server keys in `.env`.** `DB_KEY` already exists. Add
   `IDENTITY_KEY=$(openssl rand -hex 32)` (generate once, store it with the volume —
   losing it loses every account). `IDENTITY_DB_PATH=/app/brain/identity.db` and
   `SCHEDULER_KEY_FILE=/app/brain/scheduler.key` are the defaults.

3. **Create the first admin** (prompts for a password; it prints a recovery key
   **once** — store it):

   ```bash
   docker compose up -d --build
   docker exec -it assistant-backend-dev python3 scripts/auth_admin.py \
     create --name michael --admin
   ```

4. **Copy the shared brain into that admin's file.** The script asks for the admin's
   name and password, verifies every table's row counts, and leaves the original
   untouched:

   ```bash
   docker exec -it assistant-backend-dev python3 scripts/migrate_brain.py
   ```

5. **Turn auth on** in `.env` (`AUTH_ENABLED=true`) and restart. Rebuild both
   environments. The app now serves each member from their own brain.

6. **Verify:** `auth_admin.py list` shows the admin; a signed-in `GET /db/size`
   reports `user-<id>.db`; a request without a session is 401. The old
   `assistant.db` remains as the `AUTH_ENABLED=false` route.

The scheduler can open a member's brain without a login through the host escrow
(`scheduler.key`). Keep that file with the volume; a regenerated key is recovered
lazily at the account's next login, but unattended runs in between will be skipped.

### Moving an install to another machine

Copy the **brain volume** and the **two secrets**; nothing else is identity data.

| What | Where | Why |
|---|---|---|
| `identity.db` | brain volume | accounts, password hashes, **wrapped data keys**, sessions |
| `user-<id>.db` | brain volume | each member's encrypted memory |
| `scheduler.key` (0600) | brain volume | escrow for unattended runs; losing it skips them until a login re-wraps |
| `backups/` | brain volume | encrypted snapshots (openable only with the identity DB + a user's key) |
| `IDENTITY_KEY` | `.env` | decrypts the identity DB and therefore everything above |
| `DB_KEY` | `.env` | decrypts the legacy shared brain, kept for rollback |

```bash
# On the old machine (stop the backend first)
docker run --rm -v mydigitalassistantai-dev_assistant-data:/brain \
  -v "$PWD":/out alpine tar czf /out/brain.tgz -C /brain .
# On the new machine, after a normal checkout/rebuild
docker compose down
docker volume create mydigitalassistantai-dev_assistant-data
docker run --rm -v mydigitalassistantai-dev_assistant-data:/brain \
  -v "$PWD":/in alpine \
  sh -c "cd /brain && tar xzf /in/brain.tgz && chown -R 1000:1000 /brain"
docker compose up -d --build
```

Then copy `.env` (or just `IDENTITY_KEY` and `DB_KEY`) over the new machine's
`.env`. **Never regenerate `IDENTITY_KEY` on a machine that already has an identity
DB** — the DB will not open, and every brain is unreachable.

The **file sandbox is separate**: dev defaults to `~/Documents/Agent/Development`,
prod to `~/Documents/Agent/Production` (override with `SANDBOX_DIR_*`). Copy those
directories independently. Account 1's files are at the sandbox root; other
accounts' are under `users/<id>/`.

**Cookies are per machine.** Sessions live in the identity DB, but each browser
holds its own cookie; every machine signs in once. Dev and prod on the same host use
different cookie names (`session_dev` / `session_prod`) so they do not evict each
other.

### If a key is lost

- **`IDENTITY_KEY` lost:** the identity DB cannot open, so no password or key can be
  unwrapped. Restore `identity.db` from a backup; without one, the brains are
  unrecoverable. This is the one secret that must be backed up alongside the volume.
- **`scheduler.key` lost:** unattended runs are skipped until each member signs in
  once; the next login re-wraps the escrow with the new key.
- **A member's brain file lost:** sign-in fails with "Your brain could not be
  opened"; restore `user-<id>.db` from `backups/`.

### Rolling back to the shared brain

Set `AUTH_ENABLED=false` and restart. The app serves the legacy `assistant.db`
again; the per-user files are untouched. This is the break-glass, not a migration:
new turns written while auth is off land in the legacy brain.

## What a release can require of you

| kind of change | what you do |
|---|---|
| code only | `git pull` + rebuild |
| new/changed Compose env | rebuild — `.env` is forwarded wholesale (`env_file`) |
| **new required model** | `ollama pull <model>` (must be listed here) |
| **schema change** | a migration step (must be listed here; none exists yet) |
| new `.env` setting | optional — every setting has a default; `.env.example` documents it |

## Verify the upgrade

```bash
curl -sk https://localhost:8443/health | python3 -m json.tool   # all nine roles
```

Then the manual smoke test in `docs/TESTING.md`. **Remember prod points at the real
brain** — use a throwaway session and files you don't mind touching.

## Optional backfills (a brain write — back up first)

Two fixes apply only to **future** writes. Neither is required; both are repairs.

1. **`source_type` provenance.** The conversational path used to record no `source_type`,
   so facts the user stated sit in a NULL bucket (~950 frames per brain). New facts are
   labelled `"user"`. To repair the history:

   ```bash
   assistant db backup                 # ALWAYS first
   # then, in the container, UPDATE frames/slots SET source_type='user' WHERE source_type IS NULL
   ```

   Nothing depends on it; it makes the user's share measurable.

2. **Stale `updated_at`.** A slot write never bumped its frame, so ~99% of frames carry
   `updated_at == created_at`, and the Files list shows an old date until a file is next
   written. A **file-only** backfill from disk mtime is possible; other frames have no
   source of truth, so leave them.

## Per-machine `.env` (nothing required)

`MATH_MODEL` now **defaults** to `qwen3.5:4b` with `MATH_NUM_CTX=4096` — the warm utility
runner, so compute adds no model load. A machine whose `.env` still names a model no
longer in the fleet should delete those two lines and inherit the default; the old value
still *works*, but it reloads the runner on every compute call.

Also harmless but dead if present: `CONFLICT_AUTO_RESOLVE` (nothing reads it) and
`DATABASE_PATH` (both Compose files set it per environment).

## Rollback

Code rolls back with `git checkout <previous-tag>` + rebuild. A **brain** rolls back with
`assistant db restore`. The two are independent — an upgrade never rewrites the volume, so
a code rollback does not need a brain rollback.
