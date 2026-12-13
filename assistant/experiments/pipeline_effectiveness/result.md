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

The answer names its own evidence: `confidence 0.65 for location, 0.50 for …`, and
that was the whole story I first reported. Replaying it against a fresh probe
account and reading the stored rows showed it was one visible symptom of **three**
defects, and the confidence comparison was the least of them:

1. **The same fact landed on three frames.** The three statements produced
   `spare_key_location`, `user_identity` and `location`, so two of the three had
   no slot to contradict — there was no conflict to lose. The extractor folded
   the attribute into the frame name ("spare_key_location"), and the follow-ups
   were named from the sentence rather than from the thing.
2. **A correction arrived as the least trusted source in the store.** The
   assistant's `upsert_slot` tool labels what it stores `conversation`, which had
   no entry in `DEFAULT_RELIABILITY` and therefore resolved to 0.5 — the same
   reliability as a search result — while the extractor wrote `user`/0.95. The
   ladder was ordering correctly on the provenance it was handed.
3. **The tool defaulted `priority` to 0, which is `FORGOTTEN_PRIORITY`.**
   Retrieval skips `priority <= 0`, so every fact stored through that tool was
   invisible the moment it landed. The model also supplied `priority: 7.0`,
   which was accepted unvalidated — and priority is one of the ladder's
   tiebreaks.

So this was three correctness defects, not one: frame stability, provenance, and
an unvalidated priority. All three contradict the project's rule that the user is
authoritative about their own world, because together they gave the user's
correction the weakest possible standing in the store.

## Re-measurement (after B-46 — same harness, same bars)

Run 2026-12-13, `HEAD` with the three fixes, 12 tasks × 3 repeats, fresh probe
account, nothing else changed.

| task | baseline | after |
|---|---|---|
| `recall` | 1/3 | **3/3** |
| `summarise` | 1/3 | **3/3** |
| the other ten | 3/3 each | 3/3 each |
| **overall** | 29/33 = 88 % | **33/33 = 100 %** |
| waste counters | all 0 | all 0 |

The falsifier also passes directly at the store: one frame (`spare_key`), slot
`location` = `brass tin`, both corrections recorded and resolved to the new value.

### The residue this run exposes — 100 % is too generous

`recall` repeat 3 answered:

> I'm not sure — my memory has two conflicting entries for your spare key:
> **Brass tin** (confidence 0.88) and **Green box** … The most recent update I
> have is that it's in the **brass tin**.

The expected value is present, so the binary scorer counted it — but a duplicate
entry survived on a second frame and the model had to hedge between them. Frame
naming is now stable enough that a correction lands on the slot it corrects (the
defect that caused B-46), yet a second frame can still hold the older value, and
the answer then reports a conflict instead of a fact.

Recorded as **B-47** rather than folded in as success. Hedging is the honest
answer when the store genuinely holds two entries; the defect is that it holds
two. Consolidation is the mechanism meant to merge them, and it did not resolve
these two within the run.

That is the limit of this measurement: **33/33 is the pre-registered bar met, not
a claim that the pipeline is correct.**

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
