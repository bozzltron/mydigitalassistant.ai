// B-44: the Electron `certificate-error` override existed only because Caddy
// served an untrusted self-signed leaf. `scripts/local-cert.sh` now issues a
// mkcert-signed cert and trusts the local CA, so the override is gone.
//
// Pinned here so it cannot creep back: an override silently accepts *any*
// certificate for localhost — including one that is not ours — which is worse
// than a warning. If the cert ever becomes untrusted again, fix the cert, not
// this test.
const test = require('node:test')
const assert = require('node:assert')
const fs = require('node:fs')
const path = require('node:path')

test('the desktop shell carries no certificate-error override', () => {
  const main = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8')
  assert.ok(
    !main.includes("certificate-error"),
    'main.js handles certificate-error again; the local cert is trusted, so this should ' +
      'not be needed — and an override disables TLS verification for localhost',
  )
})
