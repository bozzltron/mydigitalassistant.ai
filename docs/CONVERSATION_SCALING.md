# Conversation scaling — how a long thread keeps its thread

How the assistant carries a long-running, **topical** conversation: what is
verbatim, what is recalled by meaning, what is summarized, and how the user can
see it. The guiding rule: the *facts* survive as memory (frames/slots), and the
*conversation* is carried by three layers that must not leave a gap between them.

## The three layers

| Layer | Scope | What it carries | Home |
|---|---|---|---|
| **Verbatim history** | last `verbatim_history_turns` (6) of the current session | the tail, word-for-word | `orchestrator._run_turn` |
| **Episode recall** | every session, by meaning | "Related past conversations" | `retriever._search_past_conversations` |
| **Summarization** | one `conversation_summary_{session}` frame | a 3–5 sentence narrative | `scheduler/summarizer.py` |

Plus the durable layer: extraction turns conversation into **frames/slots**, so a
fact (a decision, a preference) is retrievable forever regardless of which turns
fall out of the window.

## The rule that makes them compose

**The verbatim window and episode recall must partition the conversation, not
overlap or leave a hole.** The turns carried verbatim are excluded from recall
(re-injecting them is redundant); *every other turn* — including the current
session's own, older than the window — is recallable.

- `verbatim_history_turns` (config) is the window. `_run_turn` reads it for the
  prompt; `_search_past_conversations` excludes exactly those episode ids
  (`exclude_episode_ids`), so a thread can reach its own middle.
- It previously excluded the **whole** current session, on the assumption its
  turns were already verbatim — true only for the last few, so turn 7+ of a
  thread was unreachable.

## Summaries cover every turn, incrementally

`summarize_session` folds **all unsummarized episodes** into the running summary
in bounded chunks (each chunk fits `summarization_max_chars`), oldest-first, and
records `summarized_through_episode_id` as a coverage watermark. The scheduler
uses that watermark to find stale sessions instead of trusting a total
`turn_count`; a legacy frame without a watermark is treated as stale and
re-summarized once.

- It previously read only the recent tail (the tail that fit the budget) while
  writing `turn_count` = the whole session. On 50/100-exchange threads the
  opening and middle facts were silently omitted, and the scheduler believed the
  summary was current (H11, `assistant/experiments/long_conversations/`).
- If a chunk fails partway, the summary is saved through the last successful
  chunk and the next run resumes from the watermark rather than re-reading
  everything or marking skipped turns covered.
- Generated prose is capped at `summarization_max_chars`; `turn_count` is the
  number of episodes actually covered and `total_turns` the session total at the
  last run.
- A manual `POST /summarize` with no pending episodes refreshes from the recent
  tail plus the prior summary, keeping the existing coverage watermark; it is
  the only path that uses `_recent_episodes_text`.

## Transparency — the user can see it

The summary is a memory artifact, made **viewable**, not **pushed** (no new event
type, no alert, no prompt cost):

- `GET /chat/session/{id}/summary` — read-only; never re-summarizes. Owner-scoped
  (`user_id` is required and the summary frame is checked against it), the same
  rule `/chat/session/{id}/messages` follows. It returns `turn_count`,
  `total_turns`, `summarized_through_episode_id`, `unsummarized_turns` and
  `stale` so the reader can see what the summary actually covers.
- The current session's summary (and the same coverage/stale fields) rides the
  turn `meta` (`conversation_summary*`), and the chat's "What I learned" panel
  shows it with its coverage. After a long thread is summarized, the user sees
  it on their next turn in that conversation.

## Still open (design)

- **On-demand injection.** When the live session passes the verbatim window,
  inject its summary as a "where this conversation is" section, rather than
  waiting for retrieval to surface it.
- **Topic-scoped state.** Summaries are session-scoped; a topic spanning sessions
  gets N summaries, none of them "the topic's state". The frames/associations
  graph already gives a topic identity to key on.

## Related

- The history budget and the context window: `docs/CONTEXT_THROUGHPUT.md`.
