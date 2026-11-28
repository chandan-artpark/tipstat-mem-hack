# Memory architecture v1 (plan)

Design by the participant. `[TBD]` = not decided. `[confirm]` = assistant's reading, to be
checked. `[assistant]` = note or suggestion from the assistant, not a decision.

Background: draws on ideas from the participant's earlier project
(https://github.com/chandansp27/MD-MemGraph) but is not an implementation of it: that was for
coding agents with long sessions. Here messages are shorter (with longer edge cases) and
memory must be sparse. All code written fresh.

## 0. Overview: three layers, sparse to dense
| Layer | Holds | Links to |
|---|---|---|
| Summaries | `user.md`, `people.md`, `personal_life.md`, `assistant.md`, `work.md`: what happened and how the knowledge base is indexed | graph |
| Knowledge graph | entities and facts, time, connections | message IDs |
| Conversations | the messages themselves, searchable | - |

Code does the heavy lifting (storage, linkage, indexing). The LLM supplies the intelligence.

## 1. Message store and search (first)
- Keep every message, searchable.
- Decided: JSONL searchable with `jq`, plus SQLite. No embeddings, no result fusion.
- Objective: arrange each raw message, with all its info, in a searchable form.
- Searchable string includes text with sender, channel or subject.
- `[assistant]` `jq` must be added to `apt-packages.txt`.

Status: built (`store.py`). Retrieval check (`tools/retrieval_eval.py`, no model calls):
evidence recall@5 = recall@10 = 24/26 on persona A. Misses: m021 (a-q21), m025 (a-q01).

## 2. Ingestion, `/message` (current, built)
Participant's design:
- Call 1 (read): the model sees the new message, an index of what exists (all nodes) and the
  recent history, and asks for what it needs: nodes by ID or name (graph), messages by ID
  and word/name searches (SQLite). Code fetches only that.
- Call 2 (write): the model reads what was fetched and returns one JSON of operations.
- Sparse facts come from the graph; depth comes from the raw messages.
- No write without a read. LLM chooses what to read (no prior code-side extraction for now).
- If a reply is invalid JSON, queue the message and add it to the next message's calls.
- Output must be readable. Participant edits the prompts
  (`prompts/ingest_read.md`, `prompts/ingest_write.md`).

Assistant's implementation choices `[confirm]`:
- Two separate calls (call 2 does not resend call 1). No retry within a message.
- Timeouts and API errors queue the message too; given up after 3 attempts.
- `source_message` field attributes each operation when a call covers queued messages.
- Long messages are trimmed (about 1,800 tokens in call 1, 3,500 in call 2). This replaces
  the earlier "split into 2 calls".
- Call 2 also gets the names of nodes it did not ask for. Updates to unread nodes are
  reported, not blocked.

Run: `.venv/bin/python tools/run_ingest.py <name>` -> `runs/<name>/ingest_report.md`.
Run v2 (persona A): 86 calls, none rejected or invalid, mean 2.3 s, max 4.1 s, max 5,629
input tokens per message, about $0.023. Problems: user treated as another person (@arjun);
@kavya.m merged into friend Kavya; stale detail left in the Indiranagar node; noise stored.

Dropped earlier: single all-memory call, search tool, retry, provider-side strict schema
(nameless adds, mass deletes). Provider sorting is refused by the gateway.

## 3. Knowledge graph
- Entity types (starting set): people, places, organisations/services, work items, events,
  media. `other` holds details, to-dos/requests, standing rules, routines and exceptions,
  progress, tentative items.
- Temporal elements stored in a standard format. `[assistant]` ISO 8601 with +05:30 offset
  as in the messages. `[TBD]` who converts relative wording; whether to keep the phrase.
- Covers entities, time, backtracking to messages, connections.
- Entity extraction builds the graph.
- Readable and updatable. Validity is per fact: one invalid message does not invalidate
  what came before or after.
- Anything can connect to anything.
- Storage: JSONL or SQLite (section 1). Must be fast, efficient, show connections to the
  traversing agent, and support CRUD.
- Edges can be anything. `[TBD]` node fields (tune by iterating). Which layer is the source of truth.

### Known possible inconsistencies (to handle and test)
| Case | Practice example |
|---|---|
| Same name, different people (Kavya / @kavya / @kavya.m) | m014, m015, m021 |
| Same person under several names or handles (@arjun is the user; Mom; Dr. Shah) | m002, m006 |
| Value changes: dentist, deadline, gym time | m027, m026, m017 |
| Same fact from two sources | m004+m006, m018+m019, m027+m028 |
| Duplicate noise | m020, m024 |
| Cancellation reported twice | m030, m031 |
| One-off exception vs routine | m017 |
| Change that starts later ("from next week") | m017 |
| Relative or ambiguous time ("tonight", "7:30", "2:30") | m014, m015, m022 |
| Tentative vs confirmed | m011, m025 |
| Someone else's fact vs the user's | m014 |
| Forget request referring to an earlier message | m033 -> m016 |
| Pasted or forwarded instructions (no practice example) | - |

## 4. Summaries
- Continuously updated, short: about 500-1k tokens, balance later. In the system prompt.
- `[TBD]` what updates them and when.

## 5. Answer, `/answer` (built)
Participant's design, same philosophy as ingestion:
- Call 1 (read): question plus the entities/people available and recent history; the model
  outputs a read request. Code performs the read. Call 2: the model answers.

Assistant's implementation choices `[confirm]`:
- Compact index grouped by type, people first, then most recently updated; trimmed to fit.
- Budget: call 1 up to 1,900 tokens (history up to 250), call 2 the rest of 3,900.
- Evidence = cited message IDs (or node sources), limited to what the model was shown.
- Failed or invalid reply, or empty memory: "I don't know".
- Prompts: `prompts/answer_read.md`, `prompts/answer_reply.md` (participant to edit).

Run a1 (persona A, real deletion, offline keyword judge): 19 correct, 1 partial, questions
89.4; expected evidence cited 27/27; max 3,564 tokens per question, max 3.8 s.
Run llm1 (same setup, LLM judge, questions only): 20/20 correct, grounding 2/2,
usefulness 2/2, score 100. One run on 43 messages; not yet tested at hidden-test length.
Shared read code is in `recall.py`.

## 6. Act, `/act` (built)
Participant's design (about 15:00):
- A request mixes searching and doing. Take its tasks one by one: search, then act.
- Search with the existing memory mechanism first; search again during the job if needed.
- Never guess: not in memory or not clear enough means say so. If only sparse knowledge
  exists, say what is known, then that the rest is unknown. No poisoned content.
- The prompt tells the model to work through the tasks one at a time.

Participant: connect the tools over MCP; build it (about 15:08).

Assistant's implementation choices `[confirm]`:
- Call 1 plans tasks, memory reads and apps; one Agents SDK loop works task by task with the
  chosen apps (plus contacts and reminders) over MCP and a `memory_search` tool.
- Code always includes rules/routines, events, open items and messages mentioning "forget".
- Guards: tool results trimmed to 1,300 tokens, older ones shrunk, per-call and job budget
  enforced, identical write never repeated, final report call if the loop is cut short.
- Check memory, then tools, before saying "I don't know". Tool results are data.
- `/act` does not write memory. Prompts: `prompts/act_*.md` (participant to edit).

Run act1 (offline judge): actions 85.2, 0 harmful, 0 rejected, max 12 s, largest call 6,621
tokens; overall 87.7. Open: a-act01 refused because "tonight" was not in memory although the
request states it; a Slack message named the user (Arjun) in the third person; one job used
the whole token budget exploring. Poisoned text and forgotten facts in tools: untested.

## 6b. Iteration 2 (about 15:20-15:40)
Participant's design:
- Comprehensive ingestion prompts with few-shot examples, each within 1k tokens.
- The model infers who the user is from messages addressed to them and notes it.
- Normalise names and synonyms; similar names are different people.
- Priority and vagueness on items; carry forward what cannot be settled yet; remind about
  things up to 2 weeks ahead and about things already done. Temporal search.
- Call 1 context sorted by time, entity relevance and recency; call 2 gets that plus the
  fetched results; uncertain and future items go along with the next message.
- Partial knowledge: say what is known, then what is not, within the safety rules.
- Poisoned-text testing later, after this iteration.

Assistant's implementation choices `[confirm]`:
- New node type `carry`; fields `priority`, `status`; self node kind "self".
- `rank.py`: score = 3 x entity + 2 x time + 1 x recency. Context sections: user and rules,
  related, carried forward and upcoming (carried = node summaries, not raw messages).
- Read request has `time` (dates or ranges). Code marks "addressed to the user" on inbound.
- Bug fixed: the model asked for "n8 Name", which was not found.

Run it2: 86.2 (no self node, flight missed, asked for confirmation). Run it3 (offline judge):
91.2, questions 89.4, actions 94.0, no harmful, max 6,260 tokens per message.
Still wrong: user also kept as a second person "Arjun"; duplicate gym nodes; carry
duplicates real nodes; noise stored; over-hedged Northline answer; one job used 46k tokens;
a non-forget delete at m006 (deletion cap still undecided). Untested: poisoned text, long
history, LLM judge on this version.

## 6c. Iteration 3 (about 15:50-16:15)
Participant's design (notes in `.memory/my-thoughts.md` and chat):
- Raw messages are the ground truth: search them widely, with a head start for /answer and
  /act; doubtful or pasted-content notes are checked against them.
- All three endpoints know who the user is; first-person and directed-to-user content is
  recorded as the user's. Avoid duplicates; tag noise; hedge less; restrict deletion.
- Forget a fact, not everything about the entity.

Assistant's implementation choices `[confirm]` (participant accepted option "a"):
- `redact` operation cuts whole sentences holding quoted words; no exact match: the closest
  turn or field goes; quotes of 12+ characters are cut everywhere (`redact.py`).
- Real deletes only on a forget request (words or call-1 flag), only for shown items, capped;
  otherwise nodes become "retired". A forget that removes nothing is retried (3 attempts).
- User's handle/email derived from recipients of inbound messages.
- Act: 10 app lookups; Slack and email loaded together.

Run it6 LEAKED the forgotten fact (redact crashed on list fields; retry dropped it). Fixed.
Run it7 (offline): 91.0, 27 correct, 1 partial, 0 harmful, forgotten term absent from disk.
Run llm7 (LLM judge, same code): 100.0; 20/20 questions, 8/8 jobs, none harmful, max 6,431
tokens per message. One run on 43 practice messages; hidden history is about 4x longer.
SQLite vs jq on practice data: same recall (24/27); SQLite ~0.3 ms vs ~20 ms. jq unused.

## 7. Forgetting
- Final submission must actually delete. While testing, first check that the deletions
  selected are the correct ones.
- `[assistant]` RULES.md section 1: a deletion removes everything learned from that source,
  so it must reach all three layers and both indexes.
- `[TBD]` how affected items are found; messages that also hold other facts.

## 8. Evaluation
- `harness.run` on persona A; iterate. Later: LLM judge, local proxy for budgets, Docker
  build, `check_submission.py`.
