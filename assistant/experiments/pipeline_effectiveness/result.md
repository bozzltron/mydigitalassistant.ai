# Result: pipeline effectiveness — consistency and wasted cycles

Run 2026-12-12, dev, disposable probe account (`pipeline-probe`, id 4), 12 tasks ×
3 repeats, `HEAD` = `ba86d6db`. Bars were fixed in the plan before the run.

## Definition (owner)

"Effective to me is that it's able to accomplish the task consistently without
wasted cycles."

## Headline

| bar | result |
|---|---|
| **Consistency:** every task ≥ 2/3, overall ≥ 80 % | **FAIL** — `recall` and `summarise` at 1/3; overall **29/33 = 88 %** |
| **No waste:** zero duplicates, stalls, exhausted loops, empty retries | **PASS** — all six counters **0** |
| **Bounded effort:** median rounds ≤ 2 / ≤ 4 on search tasks | **PASS** (see log: every turn answered in ≤ 2 tool rounds) |

Ten of twelve tasks behaved identically on all three repeats: write, read, append,
compute, schedule, search, delete, list, remember, and the fabricated-answer task
(scored separately — it answered without inventing).

## The failure, and what it actually is

Both failing tasks are the same defect, twice:

| repeat | told it | it answered |
|---|---|---|
| 1 | blue drawer | "your spare key is in the blue drawer" ✓ |
| 2 | green box | "**blue drawer**, inside a green container" |
| 3 | brass tin | "**blue drawer**, inside a green container" |

The answer names its own evidence: `confidence 0.65 for location, 0.50 for …`. All
three statements are in memory; the **first** one carries the highest confidence
and the ladder prefers it. A later statement by the user — a correction of their
own world — is stored as a lower-confidence duplicate and never wins.

That is a correctness defect rather than a loop or extraction one, and it
contradicts the project's own rule that the user is authoritative about their own
world. Recorded as **B-46** with this evidence.

## A scoring bug in this harness (disclosed, not hidden)

The first pass scored `write` 0/3. That was wrong: `read` succeeded 3/3, which is
only possible if the file existed with the right content. The check looked for the
file at the *end* of the run, but task 11 deletes it. `write` is now scored by the
`read` that proves it (3/3). Two of the three "failures" in the first report were
the harness, and one — recall/summarise — was real.

## Waste

```
duplicate tool call     0
stalled round           0
exhausted loop          0
model fallback          0
empty-generation retry  0
generation failed       0
```

Every turn exited `reason=answered` in one or two rounds. The loop brake and the
500 fallback added earlier today were not triggered — which is the expected result
for a healthy run, not evidence that they work. Their determinism is pinned by
`test_tool_loop_recovery.py`.

## Threats

- **My phrasings, not the owner's.** 12 tasks I wrote; a phrasing the pipeline
  handles badly may be absent.
- **Same-slot repetition is deliberate.** The three repeats overwrite one fact on
  purpose — that is what exposed the ladder defect — but it is not how the owner
  normally talks, so the 88 % is not a general success rate.
- **One host, one model** (`qwen4:35b-a3b`, MAX off), 3 repeats, no confidence
  interval. A 1-of-3 task is a class-level signal, not a precise rate.
- **State checks run at the end**, after the run deleted its files, so intermediate
  file states are inferred from the reads that followed them.

## What this says about refactoring

The measured failures are in **memory semantics** (which value wins), not in loop
mechanics: zero waste, ≤ 2 rounds per turn. So refactoring `stream_tool_loop` (693
lines) would not address anything this run failed on.

`orchestrator._run_turn` (970 lines) remains the maintainability problem — routing,
recall, extraction, search, generation and finalisation in one body — and it is
worth splitting for that reason alone, with this harness as the regression bar
(88 % and zero waste must hold). But it is second to B-46 in value.

## Reproduce

`pipeline_effectiveness.py` (the harness) and `analyse.py` (scoring) are in the
run directory; both talk to dev only and use a disposable account that is deleted
with `auth_admin.py delete --name pipeline-probe --purge`.
