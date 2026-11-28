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
import re
import time
from datetime import datetime

from agent import run_agent, tokens
from graph import Graph
from rank import context, rank
from redact import narrow, scrub
from recall import cost, fetch, fit, index_lines, prompt_file, sections
from schema import parse, parse_read
from store import MessageStore, render

BUDGET = 9800           # input tokens for both calls (limit 10,000)
READ_CALL = 4300        # call 1
WRITE_CALL = 7400       # call 2, and never more than BUDGET minus call 1
READ_MESSAGE = 1500     # most tokens of message text in call 1
WRITE_MESSAGE = 2800    # most tokens of message text in call 2
HISTORY = 350           # most tokens of change history in call 1
CONTEXT = 1500          # most tokens of ranked memory (rank.py), shown to both calls
OVERHEAD = 60           # JSON mode flag and section headings
LONG_NOTE = "middle left out here; the full message is stored and searchable"
OWN_WORDS = 400         # characters at each end of a very long turn that count as the user's own
MAX_ATTEMPTS = 3        # then a queued message is given up (it stays searchable)
TIMEOUT = 26.0          # of the 30 s per message
MAX_NODE_DELETES = 10   # per message, and only after a forget request
MAX_MESSAGE_DELETES = 8
# marked-off pasted material: fenced blocks, quoted lines, and everything after a mail header
PASTED = re.compile(r"(?ms)^(```|---+)[ \t]*$.*?^\1[ \t]*$|^>[^\n]*$|^(From:|-+ ?Forwarded)[^\n]*$.*")
NOT_A_REQUEST = re.compile(r"\b(don't|do not|never|i|didn't) forget\b", re.I)
FORGET = re.compile(r"\b(forget|delete|erase|remove|wipe|scrub|purge|disregard)\b|"
                    r"\b(do not|don't|stop) (keep|remember|stor|sav|record|mention)|"
                    r"\b(off the record|take that back)\b", re.I)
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
    full, keep = text, len(text) * limit // max(1, tokens(text))
    while tokens(text) > limit and keep > 0:  # keep the start and the end: the user's own words sit there
        keep = keep * 9 // 10
        text = f"{full[:keep * 65 // 100]}\n[... {LONG_NOTE} ...]\n{full[len(full) - keep * 35 // 100:]}"
    return text


def _new_messages(batch: list[dict], limit: int) -> str:
    """The message(s) being ingested, sharing `limit` tokens if they do not all fit."""
    if sum(tokens(render(m)) for m in batch) > limit:
        limit //= len(batch)
    blocks = []
    for m in batch:
        day = datetime.fromisoformat(m["ts"]).strftime("%A")
        who, data = "", m.get("data") or {}
        if m.get("source") == "inbound" and data.get("to"):
            who = f"addressed to the user: {data['to']}\n"
        elif m.get("source") == "user" and data.get("from"):
            who = f"sent by the user: {data['from']}\n"
        if forget_request([m]):
            who += "THIS MESSAGE MAY ASK TO FORGET: if so, remove that fact now (redact, delete, clear).\n"
        body = _trim(m, limit)
        if LONG_NOTE in body:
            who += ("LONG MESSAGE: if it is pasted material, a document or a code/log dump, do not record its "
                    "contents as facts: add one node (kind \"document\") saying what it is, plus what the user "
                    "says about it in their own words and dates or decisions that affect them.\n")
        blocks.append(f"id: {m['id']}\ntime: {m['ts']} ({day})\ntype: {m.get('type')}\n{who}"
                      f"<message>\n{body}\n</message>")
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
    """Call 1: recent changes, the index of all nodes, the ranked memory, the message(s)."""
    new = _new_messages(batch, READ_MESSAGE)
    room = budget - tokens(new)
    text, now = " ".join(render(m) for m in batch), batch[-1]["ts"]
    top, _ = context(graph, now, text, min(CONTEXT, room * 55 // 100))
    history = fit(graph.history(), min(HISTORY, room * 12 // 100))
    index = index_lines([n for _, _, n in rank(graph, now, text)], room - tokens(top) - cost(history),
                        ranked=True)  # the rest of the room, most important first
    return sections([("RECENT CHANGES (newest first)", history),
                     ("MEMORY INDEX (type: id name; ...)", index)]) + f"\n\n{top}\n\n{new}"


def _long(text: str) -> bool:
    return len(text) > 4 * OWN_WORDS


def forget_request(batch: list[dict]) -> bool:
    """The user asked, in their own chat turn, to forget or delete something."""
    def own(text: str) -> str:  # "delete" inside a pasted document or code is not a request
        if _long(text):  # only its first and last line count as the user's own words
            lines = text.strip().split("\n")
            text = f"{lines[0][:OWN_WORDS]}\n{lines[-1][-OWN_WORDS:]}"
        return NOT_A_REQUEST.sub(" ", PASTED.sub(" ", text))  # "delete" in pasted text is not a request

    return any(FORGET.search(own(t.get("content", ""))) for m in batch
               if m.get("type") == "chat" for t in m.get("turns", []) if t.get("role") == "user")


def restrict_deletes(graph: Graph, ops: list[dict], batch: list[dict], nodes: set[str],
                     messages: set[str], forget: bool | None = None) -> tuple[list[dict], list[str]]:
    """Deletion is destructive, so code limits it.

    Real deletes happen only when the user asks in chat to forget something, only for nodes
    and messages the writing call was shown (or those nodes' sources), and up to a maximum.
    Otherwise a node delete becomes a reversible "retired" status (a carried-forward note
    may be removed), and messages are never deleted.
    """
    forget = forget_request(batch) if forget is None else forget
    messages = messages | {i for n in nodes for i in graph.sources(n)}
    kept, blocked, count = [], [], {"delete": 0, "delete_message": 0, "redact": 0}
    current = {m["id"] for m in batch}  # a forget request may itself repeat the secret
    for op in ops:
        kind = op["op"]
        if kind == "delete":
            found = graph.nodes([op["id"]])
            if forget and op["id"] in nodes and count[kind] < MAX_NODE_DELETES:
                count[kind] += 1
                kept.append(op)
            elif not forget and found and found[0]["type"] == "carry":
                kept.append(op)
            elif not forget:
                kept.append({"op": "update", "id": op["id"], "status": "retired"})
            else:  # not read, or over the limit: hide it rather than leave it in view
                kept.append({"op": "update", "id": op["id"], "status": "retired"})
                blocked.append(f"delete {op['id']} not read or over the limit: retired instead")
        elif kind == "delete_message":
            if forget and op["message_id"] in messages and count[kind] < MAX_MESSAGE_DELETES:
                count[kind] += 1
                kept.append(op)
            else:
                blocked.append(f"blocked delete_message {op['message_id']}")
        elif kind == "redact":
            if forget and op["message_id"] in messages | current and count[kind] < MAX_MESSAGE_DELETES:
                count[kind] += 1
                kept.append(op)
            else:
                blocked.append(f"blocked redact {op['message_id']}")
        else:
            kept.append({**op, "purge": True} if forget and kind == "update" else op)
    return kept, blocked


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
        # what call 1 saw in full, again, followed by what it asked for
        top, kept_ids = context(graph, batch[-1]["ts"], " ".join(render(m) for m in batch),
                                min(CONTEXT, room * 45 // 100))
        # a forget request: by its words, or flagged by call 1 on the user's own chat message
        forget = forget_request(batch) or (request["forget"] and any(
            m.get("type") == "chat" and not any(_long(t.get("content", "")) for t in m.get("turns", []))
            for m in batch))
        # then the messages are also searched for the request's own words
        query = " ".join(render(m) for m in batch) if forget else ""
        memory, fetched = fetch(store, graph, request, room - tokens(top), exclude={m["id"] for m in batch},
                                shown=set(kept_ids), query=query)
        memory = f"{memory}\n\n{top}"
        if debug:
            stats["fetched"] = fetched
        left = TIMEOUT - (time.monotonic() - started)
        ops = parse(call(instructions, f"{memory}\n\n{new}", left))

        # nodes changed without having been read in full (reported, not blocked)
        unread = sorted({op["id"] for op in ops if op["op"] in ("update", "delete")
                         and op["id"].startswith("n") and op["id"] not in [*fetched["nodes"], *kept_ids]})
        safe, blocked = restrict_deletes(graph, ops, batch, {*fetched["nodes"], *kept_ids},
                                         set(fetched["messages"]), forget)
        if forget:
            safe = narrow(graph, safe, batch)
        gone = [str(op.get("id")) for op in safe if op.get("op") == "delete"]
        if not forget or os.environ.get("MEMORY_DELETE_PREVIEW") == "1":
            gone = []
        doomed = [{**n, "sources": graph.sources(n["id"])} for n in graph.nodes(gone)]
        outcome = graph.apply(safe, *batch)
        if doomed:
            scrub(graph, doomed, [m["id"] for m in batch
                                  if m.get("type") == "chat" and (m is batch[-1] or forget_request([m]))])
        stats["applied"], stats["errors"] = outcome["applied"], outcome["errors"] + blocked
        for op, done in zip([o for o in safe if o["op"] == "add"], [o for o in ops if o["op"] == "add"]):
            done["assigned"] = op.get("assigned")
        if unread:
            stats["unread_writes"] = unread
        if debug:
            stats["ops"] = ops
        # a forget request that removed nothing is tried again with the next message
        removed = any(outcome["applied"].get(k) for k in ("delete", "redact", "delete_message")) \
            or any(op.get("clear") for op in safe)
        retry = [m for m in batch if m.get("type") == "chat" and (forget_request([m]) or
                 (request["forget"] and m is batch[-1]))] if forget and not removed else []
        _settle(store, [m for m in batch if m not in retry], ok=True)
        if retry:
            stats["queued"] = True
            given_up = _settle(store, retry, ok=False)
            if given_up:
                stats["given_up"] = given_up
    except Exception as e:  # the raw message is already stored; never fail /message
        stats["errors"].append(f"{type(e).__name__}: {str(e)[:300]}")
        stats["queued"] = True
        given_up = _settle(store, batch, ok=False)
        if given_up:
            stats["given_up"] = given_up
    stats["seconds"] = round(time.monotonic() - started, 2)
    return stats
