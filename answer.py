"""/answer: two model calls, read then reply. Nothing is written to memory.

  call 1 (read)   sees the question, "now", an index of the entities and the latest changes;
                  replies with what it wants to see
  code            fetches that: nodes from the graph, raw messages from the message store
  call 2 (reply)  sees the question and what was fetched; replies with answer and evidence

Budget (SPEC.md): 2 calls and 4,000 input tokens IN TOTAL, 30 s. If a call fails or its
reply is invalid, the answer is "I don't know" (abstaining beats guessing).
"""
from __future__ import annotations

import time
from datetime import datetime

from agent import run_agent, tokens
from graph import Graph
from rank import rank
from recall import (address_lines, cost, fetch, fit, forget_lines, head_start, index_lines, prompt_file,
                    sections, standing, user_lines)
from schema import parse_answer, parse_read
from store import MessageStore

BUDGET = 3900           # input tokens for both calls (limit 4,000)
READ_CALL = 1800        # call 1; call 2 gets what is left
HISTORY = 150           # most tokens of change history in call 1
HEAD_START = 350        # keyword matches shown to call 1
STANDING = 350          # most tokens of always-in-view memory in call 2
OVERHEAD = 50           # JSON mode flag and section headings
EVIDENCE_CHARS = 600    # of each message returned as evidence
MAX_EVIDENCE = 8
TIMEOUT = 26.0          # of the 30 s per question
READ_TIMEOUT = 10.0

UNKNOWN = "I don't know. I couldn't find that in what I remember."


def answer_question(store: MessageStore, graph: Graph, question: str) -> dict:
    started = time.monotonic()
    now = store.now()
    if not now:
        return {"answer": UNKNOWN, "evidence": [], "trace": [{"step": "empty memory"}]}
    clock = f"{now[:16].replace('T', ' ')} ({datetime.fromisoformat(now).strftime('%A')})"
    who = "".join(f"# WHO IS ASKING\n{line}\n\n" for line in address_lines(store))  # next to the question
    asked = f"# NOW\n{clock}\n\n{who}# QUESTION\n{question[:2000]}"
    trace: list[dict] = []

    def call(instructions: str, prompt: str, timeout: float) -> str:
        result = run_agent(instructions, prompt, timeout=timeout, json_reply=True, max_turns=1,
                           max_tokens=700)
        trace.append({"step": "model call", "input_tokens": result.input_tokens})
        return result.text

    try:
        # call 1: read
        instructions = prompt_file("answer_read.md")
        fixed = tokens(instructions) + tokens(asked) + OVERHEAD
        history = fit(graph.history(), HISTORY)
        everything = graph.nodes()
        user = fit(user_lines(graph), 120)
        found = head_start(store, question, HEAD_START)
        index = index_lines([n for _, _, n in rank(graph, now, question)],
                            READ_CALL - fixed - cost(history + user + found), ranked=True)
        shown, total = sum(line.count("; ") + 1 for line in index), len(everything)
        prompt = sections([("THE USER", user), ("MESSAGES MATCHING THE QUESTION'S WORDS", found),
                           ("MEMORY INDEX (type: id name; ...)", index),
                           ("RECENT CHANGES (newest first)", history)]) + "\n\n" + asked
        spent = tokens(instructions) + tokens(prompt) + OVERHEAD
        request = parse_read(call(instructions, prompt, READ_TIMEOUT))
        trace.append({"step": "read request", "index_shown": f"{shown}/{total}", **request})

        # call 2: reply
        instructions = prompt_file("answer_reply.md")
        room = BUDGET - spent - tokens(instructions) - tokens(asked) - OVERHEAD
        kept, kept_ids = standing(graph, now, min(STANDING, room // 3))
        forgotten = forget_lines(store, 120)
        memory, fetched = fetch(store, graph, request, room - cost(kept + forgotten), list_others=False,
                                query=question)
        if forgotten:
            memory += "\n\n" + sections([("FORGET REQUESTS (reveal nothing they cover)", forgotten)])
        memory += "\n\n" + sections([("ALWAYS IN VIEW (rules, coming up, open and recently finished)", kept)])
        names = {n["id"]: n["name"] for n in graph.nodes(fetched["nodes"])}
        trace.append({"step": "fetched", "nodes": [f"{i} {names[i]}" for i in fetched["nodes"]],
                      "messages": fetched["messages"], "not_found": fetched["not_found"]})
        left = TIMEOUT - (time.monotonic() - started)
        reply = parse_answer(call(instructions, f"{memory}\n\n{asked}", left))
        shown_ids = {**fetched, "nodes": [*fetched["nodes"], *kept_ids]}
        return {"answer": reply.answer, "evidence": _evidence(store, graph, reply.evidence, shown_ids),
                "trace": trace}
    except Exception as e:
        trace.append({"step": "error", "error": f"{type(e).__name__}: {str(e)[:300]}"})
        return {"answer": UNKNOWN, "evidence": [], "trace": trace}


def _evidence(store: MessageStore, graph: Graph, cited: list[str], fetched: dict) -> list[dict]:
    """The cited messages, limited to ones the model was actually shown (directly, or as the
    source of a fetched node). A cited node id stands for that node's source messages."""
    seen = set(fetched["messages"])
    sources = {node_id: graph.sources(node_id) for node_id in fetched["nodes"]}
    seen.update(i for ids in sources.values() for i in ids)
    ids = [i for key in cited for i in sources.get(key, [key]) if i in seen]
    rows = store.get(list(dict.fromkeys(ids))[:MAX_EVIDENCE])
    return [{"message_id": r["id"], "text": r["text"][:EVIDENCE_CHARS]} for r in rows]
