"""Forgetting one fact inside a stored message: cut the sentences holding the quoted words
and keep the rest.

- The quote is cut wherever it occurs in that message, whole sentences at a time.
- If the words are not found exactly, the chat turn (or event field) sharing the most words
  with them is removed whole: losing a little extra is safer than leaking.
- A specific quote (12+ characters) is also cut from every other message and node.
- A message with nothing left is deleted, with whatever rests only on it.
"""
from __future__ import annotations

import json
import re

from recall import words

MIN_QUOTE = 4       # shorter quotes are refused
SWEEP_QUOTE = 12    # quotes this long are also removed from everything else
END = ".!?\n"


def _pattern(quote: str):
    return re.compile(r"\s+".join(map(re.escape, quote.split())), re.I)


def cut(text: str, quote: str) -> str:
    """`text` without the sentences that contain `quote`."""
    pattern = _pattern(quote.strip().rstrip(END))
    while (found := pattern.search(text)):
        start = max(text.rfind(c, 0, found.start()) for c in END) + 1
        ends = [i for i in (text.find(c, found.end()) for c in END) if i >= 0]
        end = min(ends) + 1 if ends else len(text)
        text = (text[:start] + " " + text[end:]).strip()
    return text


def _get(box, key) -> str:
    """box is a dict (turn, event data) or a list inside the data."""
    return box[key] if isinstance(box, list) else box.get(key, "")


def _strings(message: dict) -> list[tuple]:
    """(container, key) of every text a message holds."""
    if message.get("type") == "chat":
        return [(turn, "content") for turn in message.get("turns", [])]
    out = []

    def walk(value):
        for key, item in (value.items() if isinstance(value, dict) else enumerate(value)):
            if isinstance(item, str) and key not in ("id", "ts", "thread_id", "from", "to"):
                out.append((value, key))
            elif isinstance(item, (dict, list)):
                walk(item)

    walk(message.get("data") or {})
    return out


def redact(graph, message_id: str, quote: str) -> None:
    """Raises ValueError if nothing can safely be removed."""
    store = graph.store
    quote = (quote or "").strip()
    if len(quote) < MIN_QUOTE:
        raise ValueError(f"quote too short: {quote!r}")
    rows = store.get([message_id])
    if not rows:
        raise ValueError(f"unknown message {message_id!r}")
    message = json.loads(rows[0]["raw"])
    texts = _strings(message)
    changed = False
    for box, key in texts:
        after = cut(_get(box, key), quote)
        changed |= after != _get(box, key)
        box[key] = after
    if not changed:  # not word for word: remove the closest turn or field whole
        wanted = words(quote)
        overlap, number = max(((len(wanted & words(_get(b, k))), i) for i, (b, k) in enumerate(texts)),
                              default=(0, 0))
        if not overlap:
            raise ValueError(f"quote does not match {message_id}")
        box, key = texts[number]
        box[key] = ""
    _save(graph, message, texts)
    if len(quote) >= SWEEP_QUOTE:
        _sweep(graph, quote, message_id)


def _save(graph, message: dict, texts: list[tuple]) -> None:
    empty = not any(_get(box, key).strip() for box, key in texts)
    sourced = [r[0] for r in graph.db.execute("SELECT node FROM node_sources WHERE message_id = ?",
                                              (message["id"],))]
    with graph.db:  # old node values in the history may repeat the fact
        graph.db.execute("DELETE FROM changes WHERE message_id = ?", (message["id"],))
        graph.db.executemany("DELETE FROM changes WHERE node = ?", [(n,) for n in sourced])
    if empty:
        graph.delete_message(message["id"])
        return
    if message.get("type") == "chat":
        message["turns"] = [t for t in message["turns"] if t.get("content", "").strip()]
    graph.store.add(message)  # replaces the row, search index and JSON line


def _sweep(graph, quote: str, done: str) -> None:
    """Remove the same words from every other message and every node."""
    store, pattern = graph.store, _pattern(quote.rstrip(END))
    with store.lock:
        rows = store.db.execute("SELECT id, raw FROM messages WHERE id != ?", (done,)).fetchall()
    for row in rows:
        message = json.loads(row["raw"])
        texts = _strings(message)
        if any(pattern.search(_get(b, k)) for b, k in texts):
            for box, key in texts:
                box[key] = cut(_get(box, key), quote)
            _save(graph, message, texts)
    for node in graph.nodes():
        fields = {f: cut(node[f], quote) for f in ("name", "detail") if node[f] and pattern.search(node[f])}
        if fields:
            with graph.db:
                for field, value in fields.items():
                    graph.db.execute(f"UPDATE nodes SET {field} = ? WHERE num = ?",
                                     (value or ("(removed)" if field == "name" else None), node["num"]))
                graph.db.execute("DELETE FROM changes WHERE node = ?", (node["id"],))
