#!/usr/bin/env bash
# The project's gates, in one place, so a runbook and an agent cannot drift.
#
# Usage:
#   scripts/agent-gates.sh --scoped assistant/tests/test_x.py [--frontend] [--desktop]
#   scripts/agent-gates.sh --desktop
#   scripts/agent-gates.sh --full
#
# --scoped   the inner loop: ruff + the garden detector + the named pytest files
#            (all, if none named). Pass every path the run changed, not only the tests:
#            a code finding is filtered by the path it is in.
# --frontend add the frontend gate (lint + typecheck + tests; needs host Node)
# --desktop  add the desktop shell's unit tests (`desktop/lib/*.test.js`, node --test)
# --full     the pre-commit gate: ./run_ci.sh (dead code, frontend build,
#            critical paths, plain AND encrypted suites) plus the security check
#
# The commands are the ones RUNBOOK.md mandates. Do not "simplify" them here: the
# image carries the pinned interpreter, and the named-volume test DB is what keeps
# tests off the repo's data/ directory and roughly 4x faster.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# The gates run inside the built image, and both modes assume the `assistant` tag exists.
# A fresh machine — and CI — has no such tag, and `docker run … assistant` then fails with
# "Unable to find image", which reads as a broken gate rather than a missing prerequisite.
if ! docker image inspect assistant >/dev/null 2>&1; then
  echo "== building the gate image (first run on this machine) =="
  docker build -t assistant .
fi

MODE=""
PATHS=()
FRONTEND=0
DESKTOP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --scoped)   MODE="scoped"; shift ;;
    --full)     MODE="full"; shift ;;
    --frontend) FRONTEND=1; shift ;;
    --desktop)  DESKTOP=1; shift ;;
    -h|--help)  sed -n '2,16p' "$0"; exit 0 ;;
    *)          PATHS+=("$1"); shift ;;
  esac
done
# `--desktop` on its own is a mode: the shell's tests without the backend suite.
if [ -z "$MODE" ] && [ "$DESKTOP" = "1" ]; then MODE="desktop"; fi
[ -n "$MODE" ] || { echo "usage: $0 (--scoped [pytest paths...] [--frontend] [--desktop] | --desktop | --full)" >&2; exit 2; }

if [ "$MODE" = "full" ]; then
  echo "== full gates: evidence hygiene =="
  ./scripts/pii-guard.sh
  # The gardener's mechanical half: long functions, dead symbols, empty tests, doc claims
  # the code has falsified, and a reference doc that is stale against the code. It is a
  # script rather than an agent because it must not depend on someone remembering to run
  # it — the `gardener` agent judges what the script reports.
  echo "== full gates: garden =="
  docker run --rm -v "$ROOT":/app -w /app assistant python scripts/garden.py --check
  # The agent roster's models are one table (`.agents/agent-models.json`) and one set of
  # frontmatter files. Two homes drift; `--check` is the only thing that notices. Without
  # this line a hand-edited `model:` ships a judge nobody chose (run 2026-11-02-oll3, i-03).
  echo "== full gates: agent model table =="
  ./scripts/agents-mode.py --check
  # The ledger's mechanical rules are a script, not a prompt instruction: a gate that
  # cannot be skipped is the difference between a rule and a preference.
  #
  # The run is named by the commit's `Run-ID:` trailer, never by "the newest directory":
  # `.agents/runs/` is gitignored working state, so an abandoned run from last week must
  # not be able to fail a commit that has nothing to do with it.
  run_id="$(git log -1 --format=%B 2>/dev/null | sed -n 's/^Run-ID: *//p' | head -1)"
  if [ -n "$run_id" ]; then
    echo "== full gates: ledger audit ($run_id) =="
    # Fill gates.<gate>.rows/hits from the ledger BEFORE pytest's schema test runs.
    # The verifier writes `hits: null` and nothing filled it, so every run's first
    # log line went red until a human typed the numbers in (B-37). The numbers are
    # derived from the ledger, not self-reported — a fill is a change to log.jsonl,
    # so the gate reports a dirty tree and the commit carries it.
    ./scripts/ledger-audit.py --run "$run_id" --fill-hits
  else
    echo "== full gates: ledger audit — no Run-ID trailer in HEAD, nothing to audit =="
  fi
  echo "== full gates: desktop shell =="
  # The shell's logic (Docker health, update state machine) is plain Node, so it
  # runs here without Electron. `npm ci` on a machine without node_modules.
  (cd desktop && { [ -d node_modules ] || npm ci --silent; } && npm test)
  echo "== full gates: run_ci.sh =="
  ./run_ci.sh
  echo "== full gates: security =="
  docker run --rm -v "$ROOT":/app -w /app assistant \
    python -m assistant.scripts.verify_security
  # Stamp the tree, not the commit: the gate certifies what is on disk, and the tree
  # exists before the commit does. `.githooks/pre-push` reads this stamp so an
  # unverified tree cannot be published. Only a clean tree is certified — otherwise the
  # stamp would vouch for content that is not what will be committed.
  # Untracked files are excluded on purpose: the stamp is a hash of HEAD^{tree},
  # and an untracked file is not in that tree — nor in the push it certifies.
  # Including them made an unrelated scratch file block every stamp.
  if [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    echo "gates: PASS (full) — tree is dirty, NOT stamped; commit, then re-run to certify"
    exit 0
  fi
  stamps="$(git rev-parse --absolute-git-dir)/gate-stamps"
  mkdir -p "$stamps"
  tree="$(git rev-parse HEAD^{tree})"
  : > "$stamps/$tree"
  echo "gates: PASS (full) — stamped tree $(echo "$tree" | cut -c1-8) for pre-push"
  exit 0
fi

if [ "$MODE" = "desktop" ]; then
  echo "== desktop shell =="
  (cd desktop && { [ -d node_modules ] || npm ci --silent; } && npm test)
  echo "gates: PASS (desktop)"
  exit 0
fi

echo "== ruff =="
docker run --rm -v "$ROOT":/app -w /app assistant ruff check .

# The gardener's mechanical half, limited to what this run touched. Doc and drift findings
# are repo-global and are never filtered out — a change cannot make them local, and
# dropping them here is how drift survives a scoped pass.
echo "== garden (scoped) =="
if [ ${#PATHS[@]} -eq 0 ]; then
  docker run --rm -v "$ROOT":/app -w /app assistant python scripts/garden.py --check
else
  docker run --rm -v "$ROOT":/app -w /app assistant \
    python scripts/garden.py --check --scoped "${PATHS[@]}"
fi

echo "== pytest (scoped) =="
if [ ${#PATHS[@]} -eq 0 ]; then
  docker run --rm -v "$ROOT":/app -v assistant-test-data:/app/data -w /app \
    -e DATABASE_PATH=/app/data/assistant-test.db \
    assistant pytest assistant/tests/ --timeout=20
else
  docker run --rm -v "$ROOT":/app -v assistant-test-data:/app/data -w /app \
    -e DATABASE_PATH=/app/data/assistant-test.db \
    assistant pytest "${PATHS[@]}" --timeout=20
fi

if [ "$FRONTEND" = "1" ]; then
  echo "== frontend =="
  (cd frontend && npm run check)
fi

if [ "$DESKTOP" = "1" ]; then
  echo "== desktop shell =="
  (cd desktop && npm test)
fi

echo "gates: PASS (scoped)"
