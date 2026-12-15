# T0 result: do users have nothing to say about their alerts?

**Verdict: the pre-registered bar was NOT met, and the measurement that missed it is
invalid for a structural reason. The premise is not falsified — it is untested, and it
cannot be tested from historical data.**

**Process note.** The pre-registration of record is `plans/2026-12-15-alert-triage.md`
(section T0), written before this run. No separate `plan.md` was created for this
experiment; a plan written after the data is a plan shaped by the data. `result.json` holds
the raw numbers.

## What was asked

Build a one-click acknowledge button only if "most alerts are simple acknowledgements" is
true. Pre-registered bar: **≥80% of resolved alerts closed without any user reply**. Below
that, the plan said the friction is in *the asking* — too many alerts — and the right
response is to trim writers, not to add a button.

## How it was measured

Read-only over a copy of the live per-account brain, taken from the scheduler's own
snapshot (`user-1-pre-scheduled-20261215-103939`), not the live file. Opened with a
`PRAGMA query_only` connection, all statements `SELECT`, and the copy's SHA-256 compared
before and after: identical (`8d6781b1…`), so non-mutation is proved rather than asserted.

`experiments/preflight.py` was **not** run, and this is a real deviation. Its third check
requires a restorable backup matching `*.assistant-brain`, a portable-bundle format this
install cannot produce; the scheduler here writes `*.db` snapshots instead. The gate cannot
pass on the only install that exists. Substituted evidence, recorded rather than asserted:
a same-size app-written snapshot taken the same morning, the digest above, and a
`query_only` connection. `conflict_ladder_value` documented the same deviation. **The gate
needs its backup glob widened to the snapshot naming — that is an open item, not a solved
one.**

The brain is a per-account brain, so it was unwrapped through the host scheduler escrow
(`data_key_for_scheduler`) — the same headless path unattended runs use. No content was
printed: only counts by mechanism kind, word-count buckets, and elapsed hours.

## Numbers (90-day window, 129 alerts)

| Measure | Value |
|---|---|
| Alerts | 129, **all resolved**, 0 open |
| Volume | 85 in Oct, 39 in Nov, 5 in Dec — ~1.4/day and falling |
| Kinds | `task_alert` 105, `task_failure` 17, `correction` 6, `search_result` 1 |
| Closed with no reply at all | 6 (4.65%) |
| Closed in an alert's own thread | **1** |
| Closed in a shared conversation | **122** |
| First "reply" ≤5 words, no question | 17 (13%) |
| First "reply" ≥6 words | 106 (82%) |
| Replies containing a question | 25 |
| Median time open | **27.5 h** (50 at 1–24 h, 58 at 1–7 d, 7 over 7 days) |
| Median time open by kind | `task_failure` 17.4 h, `task_alert` 23.9 h, `correction` 30.7 h |

## Why the bar is not a verdict

**4.65% silent against an 80% bar is a miss of eighteen times.** Taken literally, the
falsification fires: do not build the button, trim the alerts.

It does not survive contact with the venue split. **122 of 129 alerts were attached to a
conversation the user already had** (12 shared conversations account for 120 of them), and
the "first reply after the alert was created" in a shared conversation is, by construction,
just the next message in that conversation. 82% of those "replies" run to six words or more
and a quarter ask a question back — which is what ordinary chat turns look like, not what
answering an alert looks like.

The mechanism that produces this is in the code, and it is the real finding:
`resolve_alerts_for_session` is called on **every** turn in the session
(`orchestrator.py:1993`), unconditionally, with no check that the message addresses the
alert. The alert closes the next time the user says anything at all in that thread. The
median 27.5 h is not "how long it takes to answer an alert" — it is "how long until that
conversation is used again". Latency is flat across kinds (17–31 h), which is what a
"next time this thread is used" clock looks like and not what alert difficulty looks like.

So: **the system already closes alerts silently, on an unrelated message.** The proposed
button does not introduce a fast path that bypasses the conversation — it makes the fast
path that already exists explicit, visible, and attributable.

## The structural reason this could never be measured from history

There is one exit: reply in a conversation. A user who only wants to acknowledge has no
way to do it, so acknowledgements do not appear in the data as acknowledgements — they
appear as the next reply, or as a "Resolve all" click, or they never appear at all and the
alert sits for a day. **You cannot measure demand for a fast path while the slow path is
the only path.** That is an affordance bias, and no amount of digging in this brain removes
it, because the missing field (`resolved_by`) was never written.

This is the same lesson as the connectivity audit: the question was unanswerable from the
archive, not because the archive was small but because the field that would have answered it
was never instrumented.

## What the data *does* establish

- **There is no backlog.** Zero open alerts; every alert in 90 days was closed. This is not
  a triage-emergency, and the acknowledge button is not rescuing a stuck queue.
- **The bell is quiet and thinning** — ~1.4 alerts/day, and the noise writers removed
  earlier are visible as a 17× drop from October to December.
- **Alerts sit about a day.** Whatever the mechanism, an alert is open for ~27 hours on
  median. A one-click close is a real change to that number; a trimmed writer list is a
  different change to it.
- **Mechanism kinds still reach the bell.** 6 `correction` + 1 `search_result` were raised by
  writers this project has already deleted — pre-existing residue, not new noise.

## Consequence for the plan

The premise is untested, so T1 cannot be justified by "most alerts are acknowledgements".
It can be justified by two things the data does show:

1. The current close path is **silent and unattributed** — the alert closes on any turn, and
   nothing records which turn did it. That is a defect independent of the button.
2. The **acknowledge action already exists invisibly**. Making it explicit costs a button
   and removes a fiction.

Therefore: keep T1, but its AC2 (`resolved_by`) is not bookkeeping — it is the measurement
that history could not provide. Pre-register the read-back now: **90 days after ship, the
distribution of `resolved_by` is the first valid answer to "are most alerts acknowledgements?"**
If `acknowledged` stays under ~20% of closes, the premise is finally falsified on clean data
and the response is to trim alert writers, not to add triage.
