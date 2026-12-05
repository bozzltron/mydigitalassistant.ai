# Experiment: can one encrypted DB per user replace the shared brain?

## Status

**PRE-REGISTERED. No data collected yet. No result may be written until this
document is committed.**

## Question

P4 chose **per-user keys** as **one encrypted DB per user**. Does that split preserve the
admin's memory (rows, associations, retrieval) while making another user's DB unreadable
without that user's key?

## Hypotheses

- **H1 (rows).** Every source row owned by the admin, plus every unowned row assigned to
  them, lands in the admin's DB with the same count; no row is lost or duplicated.
- **H2 (keys).** A DB opens only with its own user's key: user 2's passphrase on user 1's
  DB fails to open, and vice versa.
- **H3 (retrieval).** For the admin, the top-5 frame neighbours of a probe frame's vector are
  identical before and after the split.
- **H4 (associations).** An association survives iff both endpoints are in the destination
  DB; a cross-user association is counted and reported, not silently kept or dropped.

## Variables

- Source: a **read-only copy** of the dev brain (`/source/assistant.dev.db`), digest recorded.
- Destination: `auth.db` (users/sessions) + `brains/user-<id>.db` per user, encrypted with
  distinct test passphrases.
- Unowned frames (`owner_user_id IS NULL`) are assigned to the admin.
- Probes: 10 admin frames with at least one embedding; top-5 by cosine distance.

## What counts as evidence

- **H1:** exact counts for frames, slots, associations, episodes, conflicts, embeddings.
- **H2:** opening the other user's DB with the wrong key raises a database error.
- **H3:** 10/10 probes return the same five frame names in the same order.
- **H4:** associations with both endpoints present are copied; a count of dropped
  cross-user associations is reported.

## Falsification conditions

1. Any H1 count mismatch → the split is lossy; the model is wrong.
2. The wrong key opens a DB → the isolation claim is false; stop.
3. Retrieval overlap below 5/5 on any probe → per-user DBs degrade memory; re-decide the
   model before writing production code.
4. An unowned frame disappears → the migration rule is wrong.

## Method

`experiment.py` runs inside a container with the live brain volume mounted **read-only** at
`/source` and a work volume at `/work`; it copies the source first and opens only the copy.
It uses `sqlcipher3` directly with per-DB keys (the spike does not implement registration),
`SCHEMA_SQL` for the destination, and `sqlite_vec` for the cosine probes. No production code
is touched; the result decides whether T1–T5 proceed with option A or return to option C.
