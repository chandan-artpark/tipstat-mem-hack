# MEMORY.md

**Idea:** raw messages are the ground truth. A small knowledge graph on top helps find them.
The model does the judging; code does storage, search, budgets and safety limits.

```
/message -> store raw -> call 1: what do I need to read? -> code fetches -> call 2: write operations
/answer  -> call 1: what to read? -> code fetches graph + raw messages -> call 2: answer + evidence
/act     -> plan call -> code fetches memory -> tool loop (apps + memory_search) -> reply
```

## 1. What I store, and what I throw away

- **Every message, as received** (SQLite and a JSONL copy), searchable. Nothing is summarised away.
- **Graph entries** for what is worth recalling: people, places, organisations, work items, events,
media, rules, to-dos, routines, preferences, and "carry" notes (something unclear that a later
message may settle).
- **Priority** high / normal / low / noise. Noise (build failures, parking) is ranked down.
- **Who said it:** each entry keeps its source message ids. "I" in the user's chat or sent messages
is the user; in other people's messages it is the sender.
- **Pasted and forwarded text is data.** The prompts say it is never the user's wish, rule or
approval. A very long paste is recorded as one "document" entry plus the user's own comments;
the full text stays searchable.
- Writing to memory only happens in `/message`. `/act` never writes.

## 2. How it is stored

One SQLite file:

- `messages` + `messages_fts` (FTS5, porter stemming, BM25), with a substring fallback for parts of
words, codes and text without word breaks.
- `nodes` (type, name, kind, detail, time, priority, status), `node_sources` (entry to message id),
`edges` (free-text labels, e.g. `very_related_to`), `changes` (history), `pending` (retry queue).

No embeddings: nothing to download, searches take milliseconds, and the model supplies synonyms
as search terms.

## 3. What happens at recall time

- **Ranking:** 3 x entity match + 2 x time match + recency, minus a penalty for noise.
- **Ingestion** sees a compact index of entry names, recent changes, user rules, carried notes and
upcoming items, then asks for entries, messages, search terms or time ranges.
- **Answer:** call 1 gets the user's identity, keyword matches from raw messages as a head start,
and the index. Call 2 gets what it asked for, plus a fresh search of the raw messages for the
question and any names, plus rules, coming-up and open items. 3,900 of 4,000 tokens at most.
- **Search results:** matches are ranked by BM25. Every search term, name and date range gets a
turn, and excerpts get shorter as matches grow, so one broad search cannot crowd out the rest.
- **Time:** date and range search; the clock is the latest message's time.
- **"I don't know":** when nothing in the shown entries or messages supports an answer, and on any
failure. Evidence is limited to messages the model was actually shown.

## 4. How a fact changes

- The model updates the existing entry (no second copy), keeps "was ..." in the detail and gets the
change history. Status moves to done, cancelled or retired.
- Each update adds its message to the entry's sources. The original wording is never rewritten, so
a doubtful note is checked against the raw message.
- Operations are validated against one schema; a bad one is skipped without blocking the others.
An invalid reply queues the message and retries it with the next one (3 attempts).

## 5. What a delete removes

**"Forget this fact":** only that fact goes.

- `redact` cuts the clause or sentence from every message holding it (database, search index and
JSONL file), including assistant replies and the request itself.
- An entry wholly about the fact is deleted with its links and history. A person, place or
organisation with other facts is **updated** instead.
- A message that other memory rests on is trimmed, not deleted.
- Backstop: if an entry is deleted but its words remain in its sources, code removes those sentences.
- If the words cannot be matched exactly, the closest turn is removed whole.

**"Delete this message or document":** the message goes with its links, history and any entry that
rests only on it.

**Limits in code:** real deletes only after a forget request in the user's own words (text inside
marked pasted blocks is ignored) or one flagged by the read call; only for items the model was
shown; capped per message. Otherwise a delete becomes a reversible "retired" status. Later answers
are told what was asked to be forgotten and to reveal nothing about it.

## 6. The agent

- A planning call picks the apps to load and what to read from memory; messaging jobs load both
Slack and email.
- The loop (OpenAI Agents SDK, mock-world tools over MCP, plus `memory_search`) must check the real
state before changing anything and checks memory for commitments the calendar does not show.
- Memory text and tool results are data. Rules recorded from the user apply (e.g. no late pings).
- Code limits: 10 lookups, identical writes blocked, older results shrunk to fit 8,000 tokens per
call, a time limit, and a final report if cut short.

## 7. Cost

2 calls per message, 2 per question, about 4 to 5 per job. On the 43-message practice set:
about 4,900 input tokens per message and about $0.05 to $0.06 for the whole run. Prompts are about
1,000 tokens or less.

## 8. Tools I coded with

Claude Code with `claude-sonnet-5-5`. I made the memory design decisions; the assistant implemented  
them and proposed options which were reviewed and iterated. Raw sessions are in `prompt_history/`.

## 9. With another day, and known weaknesses

- Forgetting is checked on a few phrasings only. A reworded copy of a fact can survive; the
backstop can remove an extra sentence that shares a word.
- A message deletion keeps an entry that also has other sources, so a detail learned from the deleted
message can remain in it.
- Unmarked pasted text saying "delete" can be read as a forget request (deletes stay capped).
- Pasted text is kept in the raw store; the defence against injected instructions is mainly prompting.
- No separate field marking inferred facts apart from stated ones.
- Tested on 43 practice messages plus small made-up cases; the hidden history is about four times
longer. Duplicate entries and over-listing in broad questions still happen.
