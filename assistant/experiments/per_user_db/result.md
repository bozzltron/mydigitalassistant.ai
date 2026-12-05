# Result — can one encrypted DB per user replace the shared brain?

**Verdict: yes for the model; option A holds on the real brain.** The admin's memory
survives the split with identical counts and identical retrieval, and each DB refuses the
other user's key.

## H1 — rows preserved (MET)

The admin's scope (owned by them, plus the unowned rows assigned to them) on the source and
in `brains/user-1.db`:

| table | source | split |
|---|---|---|
| frames | 4907 | 4907 |
| slots | 8459 | 8459 |
| slot_history | 16222 | 16222 |
| associations | 5193 | 5193 |
| sessions | 54 | 54 |
| episodes | 4388 | 4388 |
| conflicts | 1155 | 1155 |
| feedback | 0 | 0 |
| frame_embeddings | 8206 | 8206 |
| episode_embeddings | 4388 | 4388 |
| frame_aliases | 63 | 63 |
| working_memory | 50 | 50 |
| metadata | 2 | 2 |

Every count matched; no row was lost or duplicated. The synthetic second user's DB is empty,
as expected.

## H2 — key isolation (MET)

With two distinct passphrases, each direction was refused:

- user 1's DB opened with user 2's passphrase → `DatabaseError`, refused.
- user 2's DB opened with user 1's passphrase → `DatabaseError`, refused.

The first run of this check was **vacuous**: the dev brain has one user, so "the other key"
was the same key. The spike now adds a synthetic second account to the copy so the check is
between two real keys. That correction is recorded rather than hidden.

## H3 — retrieval preserved (MET)

Ten admin frames with a `qwen3-embedding:0.6b` vector, top-5 by cosine distance, source vs
`user-1.db`: **10/10 probes returned the same five names in the same order.**

## H4 — associations (MET)

Association counts matched (5,193), and the copy rule is structural: an association is kept
iff both endpoints are in the destination. With one real user there was no cross-user
association to drop; a multi-user brain will drop those by construction, and the count is
reportable.

## What this does not measure

- **Registration and key wrapping.** The spike used fixed passphrases; T1 must create/derive
  the real keys (password-derived vs separate), and the **auth DB's** key is a separate
  decision — it must open at login, so it cannot be locked to one user's passphrase. The
  spike used the admin's as a placeholder.
- **The scheduler/alerts per-user loop.** The plan's bar did not include it; T1/T3 must run
  the daily tick and alert backstop per user.
- **A second real user's non-empty brain.** The synthetic account has no data, so H1/H3 are
  measured for the admin only.
- **Foreign keys.** Inserts ran with FKs off (the source's references are preserved by id),
  so the migration must re-enable them and verify with `PRAGMA foreign_key_check`.
- **Embedding model drift.** All vectors are the current model; a re-embed is not part of
  this spike.

## Consequence

T0 passes: proceed with option A (one encrypted DB per user) for T1–T5. The next decision is
the key source at registration and the auth DB's key, which T1 must settle; the scheduler
per-user loop is an implementation requirement, not a re-decision.
