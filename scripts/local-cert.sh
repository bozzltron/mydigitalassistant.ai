#!/usr/bin/env bash
# Issue a locally-trusted TLS certificate for the localhost Caddy sites (B-44).
#
# Before this, `.data/caddy/localhost.crt` was a hand-made self-signed leaf with no
# SAN: browsers warned on every visit, curl needed -k, and the Electron shell carried
# an 8-line certificate-error override to get past it. mkcert issues a leaf signed by
# a local CA, and `mkcert -install` trusts that CA once in the system store, so the
# warning and the overrides both go away.
#
# Run once per machine (and again if the cert expires — it lasts ~2 years):
#   ./scripts/local-cert.sh
# Then restart Caddy so it reads the new files:
#   docker compose restart caddy
#   docker compose -f docker-compose.prod.yml restart caddy
set -euo pipefail

cd "$(dirname "$0")/.."

if ! command -v mkcert >/dev/null 2>&1; then
  echo "local-cert: mkcert is required — install it with 'brew install mkcert' first" >&2
  exit 1
fi

# Trust the local CA (idempotent). On macOS this writes to the system keychain,
# which asks for your login password.
mkcert -install

mkdir -p .data/caddy
mkcert \
  -cert-file .data/caddy/localhost.crt \
  -key-file .data/caddy/localhost.key \
  localhost 127.0.0.1 ::1

echo "local-cert: issued .data/caddy/localhost.{crt,key} signed by the local mkcert CA"
echo "local-cert: restart Caddy to pick them up:"
echo "  docker compose restart caddy && docker compose -f docker-compose.prod.yml restart caddy"
