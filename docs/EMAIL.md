# Email (P5, outbound only)

The assistant can send email on the user's behalf — from a chat turn, from a
scheduled task, and automatically when a scheduled run fails or raises an alert.
It never reads mail. Everything here is off until `EMAIL_ENABLED=true`.

## What leaves the machine

- the recipient address (the household address, or an allowlisted one),
- the From identity, subject and body the user asked for,
- the SMTP host and account (the provider sees the message like any other mail).

The **SMTP provider is the only third party**. There is no email API vendor
(SendGrid, Mailgun, …), no tracking pixel, and no remote content in the HTML.
Queued messages are stored in the account's encrypted brain, not in a side file.

## Configure it

In `.env` (never in the database):

```bash
EMAIL_ENABLED=true
SMTP_HOST=smtp.example.com
SMTP_PORT=587                 # 465 with SMTP_TLS=ssl
SMTP_USER=you@example.com
SMTP_PASSWORD=...             # an app password, not your account password
SMTP_FROM="My Digital Assistant <assistant@example.com>"
SMTP_TLS=starttls             # starttls | ssl | none (none only for loopback)

EMAIL_TO=you@example.com      # the household inbox; always an allowed recipient
EMAIL_ALLOWED_RECIPIENTS=     # extra addresses the tool may name, comma separated
EMAIL_NOTIFY_EVENTS=task_failure,agent_alert
EMAIL_MAX_ATTEMPTS=5
EMAIL_TIMEOUT=30
```

Then rebuild the backend (the `.env` is read at startup) and test:

```bash
assistant email test          # signed in when AUTH_ENABLED=true
assistant email test --to partner@example.com
```

The test route lives on the backend (`POST /email/test`) because the
`assistant-cli` compose service does not load `.env`.

## The `send_email` tool

Offered to the model only when email is enabled and SMTP is configured. Args:

| arg | meaning |
|---|---|
| `subject` | subject line; newlines are refused |
| `body` | **plain-text body, always required** |
| `html` | optional formatted alternative; the text part is still sent |
| `to` | defaults to `EMAIL_TO`; must be allowlisted |

The model is told to use it only when the user asks to send something, and to say
whether the message was sent or queued. A transport failure is queued and
retried; a refusal (disabled, not configured, not allowlisted, invalid) is
returned to the model and is **not** queued.

**The allowlist is the control against a prompt-injected task** mailing an
arbitrary address. Add an address to `EMAIL_ALLOWED_RECIPIENTS` deliberately.

## Automatic notifications

Only two events, both from a **scheduled** run:

- a task failure (`task_failure`) — the user asked for recurring work and it is
  broken;
- an agent-raised `ALERT:` (`agent_alert`) — **the title only**; the message
  stays in the app, because the household inbox may be read by someone else.

A task completing does not email, and an alert raised during a live conversation
never emails: the presence rule. Both are toggleable with `EMAIL_NOTIFY_EVENTS`.

## Delivery, retries and visibility

Every send writes a row to the account's `email_outbox` (in its brain):

- `pending` rows are drained by the per-account scheduler, at most five per cycle
  (with `SCHEDULER_ENABLED=false` a queued retry waits until it is enabled);
- a failure backs off 1m → 5m → 15m → 1h → 6h, up to `EMAIL_MAX_ATTEMPTS`;
- after the last attempt the row becomes `failed` **and** raises an in-app
  `email_failure` alert, so it is not silent;
- `GET /email/outbox` lists recipient, subject, status, attempts and the last
  error for the signed-in account (never the body).

The test send is rate-limited to one per 30 seconds per account.

## Format rules

- Plain text by default. Every message has a text part; `html` adds an alternative,
  never replaces it.
- HTML is rebuilt from an allowlist: headings, paragraphs, lists, tables,
  emphasis, links (`http`/`https`/`mailto`), code, blockquote. Script, style,
  event handlers and every remote `src` are dropped.
- Caps: 100 KB text, 200 KB HTML.

## Limits and non-goals

- No inbox reading (IMAP), no acting on email, no email-derived memory.
- No daily digest or per-user addresses yet; one household address.
- No attachments.
- Deliverability depends on the provider (SPF/DKIM); the app cannot fix that.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| 400 "Email is disabled" | `EMAIL_ENABLED=false` |
| 400 "not the household address…" | recipient missing from `EMAIL_ALLOWED_RECIPIENTS` |
| 400 "SMTP_HOST is not set" / TLS refusal | config; `none` is refused off-loopback |
| 502 | the provider refused the connection or login; the outbox retries |
| Test arrives but scheduled mail does not | `EMAIL_NOTIFY_EVENTS`, or the event is a task completion (not sent) |
| Everything queues | SMTP credentials/host; check the last outbox error |

Never put the SMTP password anywhere but `.env`; it is not logged.
