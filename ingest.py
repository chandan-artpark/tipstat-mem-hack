"""/message: two model calls, read then write.

  call 1 (read)   sees the new message, a one-line index of every node and the latest
                  changes; replies with what it wants to see
  code            fetches that: nodes from the graph, raw messages from the message store
  call 2 (write)  sees the new message and what was fetched; replies with graph operations

Budget (SPEC.md): 2 calls, 10,000 input tokens, 8,000 per call. There is no retry. If a call
fails or its reply is invalid, nothing is written and the message is queued: it is added to
the next message's two calls. The raw message is stored and searchable either way.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime

from agent import run_agent, tokens
from graph import Graph
from recall import cost, fetch, fit, index_lines, prompt_file, sections
from schema import parse, parse_read
from store import MessageStore, render

BUDGET = 9800           # input tokens for both calls (limit 10,000)
READ_CALL = 4000        # call 1
WRITE_CALL = 7400       # call 2, and never more than BUDGET minus call 1
READ_MESSAGE = 1800     # most tokens of message text in call 1
WRITE_MESSAGE = 3500    # most tokens of message text in call 2
HISTORY = 1500          # most tokens of change history in call 1
OVERHEAD = 60           # JSON mode flag and section headings
MAX_ATTEMPTS = 3        # then a queued message is given up (it stays searchable)
TIMEOUT = 26.0          # of the 30 s per message
READ_TIMEOUT = 12.0

PENDING = "CREATE TABLE IF NOT EXISTS pending (message_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL)"


# ---------------------------------------------------------------- helpers ----
def _trim(message: dict, limit: int) -> str:
    """The message text within `limit` tokens: assistant turns are cut before user turns."""
    text = render(message)
    if tokens(text) <= limit:
        return text
    if message.get("type") == "chat":
        turns = [dict(t) for t in message.get("turns", [])]
        for t in turns:
            if t.get("role") == "assistant":
                t["content"] = t.get("content", "")[:200]
        text = render({**message, "turns": turns})
    while tokens(text) > limit:
        text = text[: max(0, len(text) * limit // tokens(text) - 20)]
    return text


def _new_messages(batch: list[dict], limit: int) -> str:
    """The message(s) being ingested, sharing `limit` tokens if they do not all fit."""
    if sum(tokens(render(m)) for m in batch) > limit:
        limit //= len(batch)
    blocks = []
    for m in batch:
        day = datetime.fromisoformat(m["ts"]).strftime("%A")
        blocks.append(f"id: {m['id']}\ntime: {m['ts']} ({day})\ntype: {m.get('type')}\n"
                      f"<message>\n{_trim(m, limit)}\n</message>")
    title = "NEW MESSAGE" if len(batch) == 1 else "NEW MESSAGES (oldest first; earlier ones are still unprocessed)"
    return f"# {title}\n" + "\n\n".join(blocks)


# ------------------------------------------------------------------ queue ----
def _take_batch(store: MessageStore, message: dict) -> list[dict]:
    """Queued messages (oldest first, as many as fit, at least one) plus the new one."""
    with store.lock, store.db:
        store.db.execute(PENDING)
        ids = [r[0] for r in store.db.execute("SELECT message_id FROM pending")]
        rows = store.get(ids)
        gone = set(ids) - {r["id"] for r in rows}  # deleted meanwhile
        store.db.executemany("DELETE FROM pending WHERE message_id = ?", [(i,) for i in gone])
    room = WRITE_MESSAGE - tokens(render(message))
    batch = []
    for row in (r for r in rows if r["id"] != message["id"]):
        room -= tokens(row["text"])
        if batch and room < 0:
            break
        batch.append(json.loads(row["raw"]))
    return [*batch, message]


def _settle(store: MessageStore, batch: list[dict], ok: bool) -> list[str]:
    """Dequeue on success; otherwise queue or count another attempt. Returns ids given up."""
    given_up = []
    with store.lock, store.db:
        for m in batch:
            row = store.db.execute("SELECT attempts FROM pending WHERE message_id = ?", (m["id"],)).fetchone()
            attempts = (row[0] if row else 0) + 1
            if ok or attempts >= MAX_ATTEMPTS:
                store.db.execute("DELETE FROM pending WHERE message_id = ?", (m["id"],))
                if not ok:
                    given_up.append(m["id"])
            else:
                store.db.execute("INSERT OR REPLACE INTO pending VALUES (?,?)", (m["id"], attempts))
    return given_up


# ------------------------------------------------------------------ calls ----
def read_prompt(graph: Graph, batch: list[dict], budget: int) -> str:
    """Call 1: the index of all nodes, recent changes, the message(s)."""
    new = _new_messages(batch, READ_MESSAGE)
    room = budget - tokens(new)
    index = fit(index_lines(graph.nodes()), room)  # most recently updated first
    history = fit(graph.history(), min(HISTORY, room - cost(index)))
    return sections([("MEMORY INDEX (id | type | name)", index),
                      ("RECENT CHANGES (newest first)", history)]) + "\n\n" + new


def ingest(store: MessageStore, graph: Graph, message: dict) -> dict:
    """Update the graph for one stored message. Returns stats."""
    started = time.monotonic()
    batch = _take_batch(store, message)
    stats = {"id": message["id"], "batch": [m["id"] for m in batch], "calls": 0, "input_tokens": 0,
             "applied": {}, "errors": []}
    debug = os.environ.get("MEMORY_DEBUG") == "1"  # log requests and operations (local only)

    def call(instructions: str, prompt: str, timeout: float) -> str:
        stats["calls"] += 1
        result = run_agent(instructions, prompt, timeout=timeout, json_reply=True, max_turns=1)
        stats["input_tokens"] += result.input_tokens
        return result.text

    try:
        # call 1: read
        instructions = prompt_file("ingest_read.md")
        fixed = tokens(instructions) + OVERHEAD
        prompt = read_prompt(graph, batch, READ_CALL - fixed)
        spent = fixed + tokens(prompt)
        request = parse_read(call(instructions, prompt, READ_TIMEOUT))
        if debug:
            stats["request"] = request

        # call 2: write
        instructions = prompt_file("ingest_write.md")
        new = _new_messages(batch, WRITE_MESSAGE)
        room = min(WRITE_CALL, BUDGET - spent) - tokens(instructions) - OVERHEAD - tokens(new)
        memory, fetched = fetch(store, graph, request, room, exclude={m["id"] for m in batch})
        if debug:
            stats["fetched"] = fetched
        left = TIMEOUT - (time.monotonic() - started)
        ops = parse(call(instructions, f"{memory}\n\n{new}", left))

        # nodes changed without having been read in full (reported, not blocked)
        unread = sorted({op["id"] for op in ops if op["op"] in ("update", "delete")
                         and op["id"].startswith("n") and op["id"] not in fetched["nodes"]})
        outcome = graph.apply(ops, *batch)
        stats["applied"], stats["errors"] = outcome["applied"], outcome["errors"]
        if unread:
            stats["unread_writes"] = unread
        if debug:
            stats["ops"] = ops
        _settle(store, batch, ok=True)
    except Exception as e:  # the raw message is already stored; never fail /message
        stats["errors"].append(f"{type(e).__name__}: {str(e)[:300]}")
        stats["queued"] = True
        given_up = _settle(store, batch, ok=False)
        if given_up:
            stats["given_up"] = given_up
    stats["seconds"] = round(time.monotonic() - started, 2)
    return stats
