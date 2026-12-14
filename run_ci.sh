#!/bin/bash
# CI script: dead-code check, frontend gate, critical-path tests, then full
# suite in both plain and encrypted modes.
# Usage: ./run_ci.sh

set -e

# Evidence: a failing run's output must outlive the terminal. A gate failure used
# to be reproducible only by re-running it, and the file that held the two real
# failures (`anim-full2.log`) was not one this script wrote. `set -e` alone would
# let `| tee` mask a failure -- tee's status is the pipeline's -- so the status of
# the command, not the tee, is what decides.
LOG_DIR="${GATE_LOG_DIR:-${TMPDIR:-/tmp}/assistant-gates-$(date +%Y%m%d-%H%M%S)}"
mkdir -p "$LOG_DIR"
trap 'echo ""; echo "gate logs: $LOG_DIR"' EXIT

run_logged() {
  local name="$1"
  shift
  "$@" 2>&1 | tee "$LOG_DIR/$name.log"
  return "${PIPESTATUS[0]}"
}

# The dead-code check runs in the image, not on the host: `ruff` is not guaranteed to be
# installed on the machine running this (CI had none, and failed with exit 127), and the
# image is where the pinned interpreter lives. Build it if this is a fresh checkout.
if ! docker image inspect assistant >/dev/null 2>&1; then
  echo "=== Building the gate image (first run on this machine) ==="
  docker build -t assistant .
fi

echo "=== Checking for dead code (unused imports/variables) ==="
docker run --rm -v "$(pwd)":/app -w /app assistant ruff check --select=F401,F811 .

echo ""
echo "=== Building frontend dev image (guards against baked-node_modules drift) ==="
docker compose build solid-dev

echo ""
echo "=== Running FRONTEND gate: lint, tests, production build ==="
# The repo's build.outDir (assistant/backend/static) is wiped by emptyOutDir
# at build time, so CI builds to a temp dir and discards it.
# The backend source is mounted read-only because `uploadFormats.test.ts` reads
# `SUPPORTED_UPLOAD_EXTS` from `assistant/backend/pipeline/files.py` — the
# cross-tree contract test cannot see the repo without it, and on the host it
# resolves via the normal layout. Without this mount the gate fails on a test
# that is doing its job.
docker compose run --rm --no-deps \
  -v "$(pwd)/assistant/backend/pipeline:/app/assistant/backend/pipeline:ro" \
  -w /app/frontend solid-dev \
  sh -c "npm run lint && npm run test && npx vite build --outDir /tmp/frontend-dist-check && rm -rf /tmp/frontend-dist-check"

echo ""
echo "=== Cleaning up orphan containers ==="
docker compose -f docker-compose.test.yml down --remove-orphans 2>/dev/null || true

echo ""
echo "=== Running CRITICAL-PATH tests (plain mode) ==="
# Voice, run_now, correction, search extraction — must pass before full suite
run_logged critical docker compose -f docker-compose.test.yml run --rm test-critical

echo ""
echo "=== Running FULL test suite in PLAIN mode (DB_KEY unset) ==="
run_logged plain docker compose -f docker-compose.test.yml run --rm test-plain

echo ""
echo "=== Cleaning up between test runs ==="
docker compose -f docker-compose.test.yml down --remove-orphans 2>/dev/null || true

echo ""
echo "=== Running FULL test suite in ENCRYPTED mode (DB_KEY from .env) ==="
run_logged encrypted docker compose -f docker-compose.test.yml run --rm test-encrypted

echo ""
echo "=== All CI checks passed ==="
