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

| task | baseline | after B-46 |
|---|---|---|
| `recall` | 1/3 | **2/3** |
| `summarise` | 1/3 | **3/3** |
| the other ten | 3/3 each | 3/3 each |
| **overall** | 29/33 = 88 % | **32/33 = 97 %** |
| waste counters | all 0 | all 0 |

The falsifier also passes directly at the store: one frame (`spare_key`), slot
`location` = `brass tin`, both corrections recorded and resolved to the new value.

### A correction to my own scoring

I first reported this run as **33/33 = 100 %**. That was wrong, and the reason
matters more than the number: the scorer accepted **any mention** of the expected
value. `recall` repeat 3 answered

> Based on my memory, your spare key is in the **green box** … it was mentioned as
> being in both a "green box" and a "brass tin"

— asserting the superseded value and mentioning the right one only as the thing it
was hedging against. It scored as a success.

The scorer now requires the value the answer *asserts*: one location in the first
sentence, and no competing location in it. Re-scored under that rule, both runs are
**32/33 (97 %)**, `recall` 2/3. The baseline run is unchanged by the correction
(29/33), because its failures asserted the wrong value outright.

A measurement log that keeps its flattering number after the rule changed is worse
than no log, so the inflated figure is recorded here rather than replaced silently.

### The residue this run exposes

`recall` repeat 3 asserted the wrong value while holding the right one in memory.
My first explanation was a duplicate frame surviving on a second slot. Reading the
frames disproved it: the account held **one** frame, `spare_key`, with
`location = brass tin` — no frame anywhere contained "green box". The model had
re-read the transcript, preferred an older message, and presented it as memory.

Recorded as **B-47** rather than folded in as success, and chased to its cause in
the section below.

That is the limit of this measurement: **32/33 is the pre-registered bar met, not
a claim that the pipeline is correct.**

## B-47: three defects behind one wrong answer

The failing `recall` turned out to have three separate causes. Each was found the
same way — by reading the stored state rather than the reply — and each changed
the shape of the fix.

### 1. The correction was filed on the user's own frame

First probe: three statements, then every frame and slot.

```
spare_key     .location = 'brass tin'    src=user
user_identity .location = 'green box'    src=user_correction
```

"my spare key is in the green box" was written **twice**: once correctly onto the
spare key, and once onto the identity frame as though the owner had said where
*they* are. `route_correction` maps subject `user` onto the identity frame, and it
deliberately does not infer the subject from the key or the value — so the subject
is a model judgement, and it read the possessive "my" as the user. The correction
prompt now says a possessive does not make the user the subject, with this very
sentence as the counter-example. After the fix the probe writes one frame, and
both corrections are recorded.

### 2. The prompt told the model to prefer episodes over slots

With one frame the answer still hedged, and the cause was in
`build_system_prompt`'s introspective branch:

> 5. For introspective queries, prefer citing episode content over slot values.

"Where is my spare key?" routes introspective, so the prompt was instructing the
model to prefer the narrative — which mentions the superseded value — over the
slot, which holds the current one. It now says the opposite: cite the frame/slot
that holds the current value, and use episode content for provenance, never over a
newer slot. A `_MEMORY_AUTHORITY_RULE` paragraph states the general rule: memory
is the current state, the transcript is history, and re-deriving recency from the
conversation is not the model's job.

### 3. A question was written as a placeholder fact

With the prompt fixed, recall still broke, and that turn's extraction summary said
why:

```
{"slots_applied": 1, "conflicts_created": 1,
 "slots": [{"frame_name": "spare_key", "key": "location", "value": "unknown"}]}
```

"Where is my spare key?" — a question the assistant answered correctly — was
extracted as `location = "unknown"` and written over the real value. Before B-46
that write lost on confidence; once a same-speaker contradiction began winning on
recency, it won. The fix is that **a placeholder is not a fact**, in the same sense
as the store's blank-value guard: extraction drops a placeholder and reports
`placeholder_dropped`, and `upsert_slot` refuses one from any writer. Two sets,
because the callers face different risks — the store refuses only the "I do not
know" words (`unknown`, `undefined`, `not specified`, `tbd`), since `note = "n/a"`
is a value a person chose and an existing test pins it, while extraction is wider
and also drops the field markers a model emits when it has nothing to fill in
(`n/a`, `null`, `nil`). "none" is in neither set — "allergies: none" is a real
answer.

### Re-measurement after B-47

Same harness, same bars, tightened scorer, fresh probe account.

| | baseline | after B-46 | after B-47 |
|---|---|---|---|
| `recall` | 1/3 | 2/3 | **3/3** |
| `summarise` | 1/3 | 3/3 | **3/3** |
| **overall** | 29/33 | 32/33 | **33/33** |
| hedged recall/summarise answers | — | 1 | **0** |
| waste counters | 0 | 0 | 0 |

All six recall/summarise answers name the value for their repeat and cite the
frame and slot it came from. The direct trace confirms the placeholder path is
closed: `after recall → 'blue drawer'`, unchanged by the question.

### Threats, including the ones that remain

- **Trusting memory has a cost.** If a turn's memory write silently fails, the new
  rule makes the assistant repeat the stale value rather than notice the newer
  message. Writes are attempted every turn and failures are logged, but this is a
  real trade, not a free win.
- **A prompt rule is not a guarantee.** The subject and placeholder rules are model
  judgements; only the store guard is deterministic. The harness measures a class
  of failure, not every phrasing.
- **Twelve tasks, my phrasings, one model, three repeats** — the same limits as the
  baseline run, unchanged.

## Re-measurement after the `_run_turn` split (slices 0-4)

Run 2026-12-13 on the refactored loop, same harness and bars, fresh probe account:
**33/33, zero waste on every counter.** The split moved four stages out of the
988-line body (now 759) and changed nothing the harness can see, which is the
point — the goldens in `test_turn_characterisation.py` pin the events and rows per
scenario, and this pins the end-to-end behaviour across 36 turns.

One `recall` answer was flagged by the hedge counter: it asserted the correct
value (`brass tin`, with the frame and slot) and then added an aside about an
earlier location. The counter is mention-based, so it cannot tell an aside from a
hedge; the pre-registered bar is the asserted value, which was right.

## Re-measurement after the complete `_run_turn` split

Run 2026-12-13 on the finished function (988 → 226 lines, nine stages), same
harness and bars, fresh probe account: **33/33, zero waste on every counter, zero
hedged answers.** The goldens pin the events and rows per scenario; this pins the
end-to-end behaviour across 36 turns, which is what makes "the split changed
nothing" a measured claim rather than an intention.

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
