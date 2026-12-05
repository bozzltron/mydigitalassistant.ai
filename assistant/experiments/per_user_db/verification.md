# Verification — per-user DB split spike

**Run:** `2026-12-05-p4-t0` · Plan committed at `341f0f9` before the result.

## Safety

- The live dev brain volume was mounted **read-only** at `/source`; the script copied it to
  `/work/source.db` and opened only the copy. The source was never opened directly.
- Source SHA-256: `7be43a2b…` (recorded in `result.json`); the copy matched before any read.
- The destination (`/work/auth.db`, `/work/brains/user-*.db`) was encrypted with the
  per-user passphrases; the source copy with the dev `DB_KEY`.
- No production brain, endpoint or code was touched; the destination is a scratch volume.

The container preflight (`assistant/experiments/preflight.py`) expects `/live` + `/backups`
mounts. This spike achieved the same guarantees directly: a read-only source mount plus a
digest-verified copy, which is stronger than a same-file check. The deviation is recorded
rather than silently skipped.

## Result

`result.json` in `/work` on the spike host (the counts are reproduced in `result.md`).

## What would falsify it

A row-count mismatch, a wrong key opening a DB, or a retrieval probe whose top-5 differs.
None fired.
