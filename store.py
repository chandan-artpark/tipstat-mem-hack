"""Message store: every raw message, kept twice.

  messages.jsonl   one message per line, as received (query with jq)
  memory.db        SQLite: one row per message plus a full-text (FTS5) index

The searchable string holds the message text and every other field (sender, channel,
subject, ...). Chat turns keep their role, so "who said it" is never lost.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime

DEFAULT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runs", "memory_store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id        TEXT PRIMARY KEY,
    ts        TEXT NOT NULL,
    epoch     REAL NOT NULL,
    type      TEXT NOT NULL,
    source    TEXT,
    op        TEXT,
    sender    TEXT,
    recipient TEXT,
    channel   TEXT,
    subject   TEXT,
    text      TEXT NOT NULL,
    raw       TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    id UNINDEXED, text, tokenize = 'porter unicode61'
);
"""


def to_epoch(ts: str) -> float:
    return datetime.fromisoformat(ts).timestamp()


def _flat(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ", ".join(_flat(v) for v in value)
    if isinstance(value, dict):
        return ", ".join(f"{k}: {_flat(v)}" for k, v in value.items())
    return json.dumps(value)


def render(message: dict) -> str:
    """The searchable string for one message."""
    if message.get("type") == "chat":
        return "\n".join(f"{t.get('role', '')}: {t.get('content', '')}" for t in message.get("turns", []))
    head = f"{message.get('source', '')} {message.get('op', '')}".strip()
    fields = [f"{k}: {_flat(v)}" for k, v in (message.get("data") or {}).items()]
    return "\n".join([head, *fields])


class MessageStore:
    def __init__(self, directory: str | None = None) -> None:
        self.directory = directory or os.environ.get("MEMORY_DIR") or DEFAULT_DIR
        os.makedirs(self.directory, exist_ok=True)
        self.jsonl_path = os.path.join(self.directory, "messages.jsonl")
        self.db_path = os.path.join(self.directory, "memory.db")
        self.lock = threading.RLock()
        self._open()

    def _open(self) -> None:
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        # Overwrite deleted content instead of leaving it in free pages.
        self.db.execute("PRAGMA secure_delete = ON")
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES('secure-delete', 1)")
        self.db.commit()

    def reset(self) -> None:
        with self.lock:
            self.db.close()
            for path in (self.jsonl_path, self.db_path, self.db_path + "-journal"):
                if os.path.exists(path):
                    os.remove(path)
            self._open()

    def add(self, message: dict) -> None:
        data = message.get("data") or {}
        text = render(message)
        row = (
            message["id"], message["ts"], to_epoch(message["ts"]), message.get("type", ""),
            message.get("source"), message.get("op"),
            _flat(data["from"] if "from" in data else data.get("author", "")),
            _flat(data.get("to", "")),
            _flat(data.get("channel", "")),
            _flat(data.get("subject", data.get("title", ""))),
            text, json.dumps(message, ensure_ascii=False),
        )
        with self.lock:
            if self.get([message["id"]]):  # same id again: replace, never duplicate
                self.delete([message["id"]])
            with self.db:
                self.db.execute(f"INSERT INTO messages VALUES ({','.join('?' * len(row))})", row)
                self.db.execute("INSERT INTO messages_fts(id, text) VALUES (?, ?)", (message["id"], text))
            with open(self.jsonl_path, "a", encoding="utf-8") as f:
                f.write(row[-1] + "\n")

    def get(self, ids: list[str]) -> list[dict]:
        """Rows for these ids, oldest first. Unknown ids are skipped."""
        if not ids:
            return []
        with self.lock:
            rows = self.db.execute(
                f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))}) ORDER BY epoch, id",
                list(ids)).fetchall()
        return [dict(r) for r in rows]

    def search(self, query: str = "", *, limit: int = 10, since: str | None = None,
               until: str | None = None, **equals: str) -> list[dict]:
        """Best full-text matches first; with no query, newest first.

        Any word may match (ranked by BM25). Filters: since / until (ISO timestamps) and
        exact type, source, op, sender, recipient, channel.
        """
        allowed = {"type", "source", "op", "sender", "recipient", "channel"}
        if set(equals) - allowed:
            raise ValueError(f"unknown filter: {sorted(set(equals) - allowed)}")
        where, args = [], []
        for column, value in equals.items():
            where.append(f"m.{column} = ?")
            args.append(value)
        for op, ts in ((">=", since), ("<=", until)):
            if ts:
                where.append(f"m.epoch {op} ?")
                args.append(to_epoch(ts))
        words = re.findall(r"\w+", query)
        if query and not words:
            return []
        if words:
            where.insert(0, "messages_fts MATCH ?")
            args.insert(0, " OR ".join(f'"{w}"' for w in words))
            source = "messages_fts JOIN messages m ON m.id = messages_fts.id"
            order = "bm25(messages_fts), m.epoch DESC"
        else:
            source, order = "messages m", "m.epoch DESC"
        sql = f"SELECT m.* FROM {source}" + (f" WHERE {' AND '.join(where)}" if where else "")
        with self.lock:
            rows = [dict(r) for r in self.db.execute(f"{sql} ORDER BY {order} LIMIT ?", [*args, limit]).fetchall()]
            # Substring fallback for what the word index misses: parts of words and codes
            # ("2134" in "6E2134") and text without spaces between words.
            parts = [w for w in dict.fromkeys(words)
                     if len(w) >= 5 or (len(w) >= 3 and any(c.isdigit() for c in w))
                     or (len(w) >= 2 and not w.isascii())][:20]
            if parts and len(rows) < limit:
                likes = " OR ".join("m.text LIKE ? ESCAPE '!'" for _ in parts)
                extra = [f"({likes})", *where[1:]]
                values = [f"%{p.replace('_', '!_')}%" for p in parts] + args[1:]
                have = {r["id"] for r in rows}
                for r in self.db.execute(f"SELECT m.* FROM messages m WHERE {' AND '.join(extra)} "
                                         "ORDER BY m.epoch DESC LIMIT ?", [*values, limit]).fetchall():
                    if r["id"] not in have and len(rows) < limit:
                        rows.append(dict(r))
        return rows

    def now(self) -> str | None:
        """Timestamp of the latest message received."""
        with self.lock:
            row = self.db.execute("SELECT ts FROM messages ORDER BY epoch DESC LIMIT 1").fetchone()
        return row["ts"] if row else None

    def delete(self, ids: list[str]) -> int:
        """Remove whole messages from the database, the search index and the JSONL file."""
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with self.lock:
            with self.db:
                self.db.execute(f"DELETE FROM messages_fts WHERE id IN ({marks})", list(ids))
                removed = self.db.execute(f"DELETE FROM messages WHERE id IN ({marks})", list(ids)).rowcount
            if removed:
                kept = self.db.execute("SELECT raw FROM messages ORDER BY rowid").fetchall()
                tmp = self.jsonl_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(r["raw"] + "\n" for r in kept)
                os.replace(tmp, self.jsonl_path)
        return removed
