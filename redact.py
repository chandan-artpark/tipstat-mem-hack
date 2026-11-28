"""Forgetting one fact and keeping everything else, in the graph and the database.

- The quote is cut wherever it occurs in that message: the clause or sentence holding it.
- A person, place or organisation with other facts is updated, not deleted, and a message
  that other memory rests on is trimmed, not deleted.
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
# where one fact ends: a sentence, a semicolon, or "and / but" starting a new subject
BOUND = re.compile(r"[.!?](?=\s|$)|\n|;|,? (?:and|but) (?=(?:i|my|we|our|also|he|she|they)\b)", re.I)
ENTITIES = ("person", "place", "organisation")
GENERIC = {"forget", "delete", "erase", "remove", "wipe", "please", "dont", "don", "keep", "that", "this",
           "thing", "told", "about", "anything", "anywhere", "records", "record", "memory", "actually",
           "what", "you", "your", "the", "and", "all", "everything", "stuff", "details", "off", "said"}
WHOLE = re.compile(r"\b(message|email|mail|doc|document|file|note|thread|dm|ticket|conversation)s?\b", re.I)


def _pattern(quote: str):
    return re.compile(r"\s+".join(map(re.escape, quote.split())), re.I)


def cut(text: str, quote: str) -> str:
    """`text` without the clauses or sentences that contain `quote`."""
    pattern = _pattern(quote.strip().rstrip(END))
    while (found := pattern.search(text)):
        start = max((b.end() for b in BOUND.finditer(text) if b.end() <= found.start()), default=0)
        after = BOUND.search(text, found.end())
        end = after.end() if after else len(text)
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
        raise ValueError("quote too short")  # never log the words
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
    if len(quote) >= SWEEP_QUOTE and " " in quote:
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


def scrub(graph, deleted: list[dict], requests: list[str]) -> None:
    """Backstop when a forgotten node is deleted but its words were not redacted: in its
    source messages and in the forget request, remove every sentence using a word that is
    particular to it (in its name or detail and in no surviving node)."""
    kept: set[str] = set()
    for node in graph.nodes():
        kept |= words(f"{node['name']} {node['detail'] or ''} {node['kind'] or ''}")
    for node in deleted:
        terms = {w for w in words(f"{node['name']} {node['detail'] or ''}") - kept if len(w) >= 4}
        if not terms:
            continue
        pattern = re.compile(r"\b(" + "|".join(map(re.escape, sorted(terms))) + r")\b", re.I)
        for row in graph.store.get([*node["sources"], *requests]):
            message = json.loads(row["raw"])
            texts = _strings(message)
            changed = False
            for box, key in texts:
                text = _get(box, key)
                while (found := pattern.search(text)):
                    text = cut(text, found.group(0))
                changed |= text != _get(box, key)
                box[key] = text
            if changed:
                _save(graph, message, texts)


def narrow(graph, ops: list[dict], batch: list[dict]) -> list[dict]:
    """Turn deletes that would take other facts with them into targeted updates."""
    said = " ".join(t.get("content", "") for m in batch if m.get("type") == "chat"
                    for t in m.get("turns", []) if t.get("role") == "user")
    asked = words(said) - GENERIC
    quoted = set().union(*[words(str(o.get("text"))) for o in ops if o.get("op") == "redact"] or [set()])
    terms = {w for w in asked | quoted if len(w) >= 4} - GENERIC
    out = []
    for op in ops:
        found = graph.nodes([str(op.get("id"))]) if op.get("op") == "delete" else []
        if found and found[0]["type"] in ENTITIES and not words(found[0]["name"]) & asked:
            parts = [p.strip() for p in re.split(r"(?<=[.!?;])\s+", found[0]["detail"] or "") if p.strip()]
            others = [p for p in parts if not words(p) & terms]
            if others and len(others) < len(parts):  # it holds the fact and other things
                out.append({"op": "update", "id": op["id"], "detail": " ".join(others), "purge": True})
                continue
        out.append(op)
    doomed = {str(o.get("id")) for o in out  # deleted, or meant to be and retired instead
              if o.get("op") == "delete" or o.get("status") == "retired"}
    survivors = [n for n in graph.nodes() if n["id"] not in doomed and n["kind"] != "self"]
    kept = set().union(*[words(f"{n['name']} {n['detail'] or ''}") for n in survivors] or [set()])
    for node in graph.nodes([str(o.get("id")) for o in out if o.get("op") == "delete"]):
        terms |= {w for w in words(f"{node['name']} {node['detail'] or ''}") - kept - GENERIC if len(w) >= 4}
    result = []
    for op in out:
        if op.get("op") == "delete_message" and not WHOLE.search(said):
            mid = op.get("message_id")
            rows = graph.store.get([mid])
            if rows and any(mid in graph.sources(n["id"]) for n in survivors):
                texts = _strings(json.loads(rows[0]["raw"]))
                left, hits = [_get(b, k) for b, k in texts], []
                for t in sorted(terms):  # only the cuts that still find something
                    if len(t) >= MIN_QUOTE and any(_pattern(t).search(x) for x in left):
                        hits.append(t)
                        left = [cut(x, t) for x in left]
                if hits:  # other memory rests on it: cut only the clauses about the fact
                    result += [{"op": "redact", "message_id": mid, "text": t} for t in hits]
                    continue
        result.append(op)
    return result
