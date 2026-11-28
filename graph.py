"""Knowledge graph, in the same SQLite file as the message store.

  nodes         entities and `other` items
  node_sources  node -> message id + timestamp (the messages are the "message view")
  edges         anything -> anything (node ids or message ids), free-text label
  changes       history of updates, shown to the writing model
  proposed_deletions   filled only when MEMORY_DELETE_PREVIEW=1

`apply` runs the operations the model returns. Deletes really delete, unless preview is on.
"""
from __future__ import annotations

import json
import os
import re

from store import MessageStore

TYPES = ("person", "place", "organisation", "work_item", "event", "media", "carry", "other")
FIELDS = ("type", "name", "kind", "detail", "time", "priority", "status")

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    num     INTEGER PRIMARY KEY AUTOINCREMENT,
    type    TEXT NOT NULL,
    name    TEXT NOT NULL,
    kind    TEXT,
    detail  TEXT,
    time    TEXT,
    priority TEXT,
    status  TEXT,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS node_sources (
    node TEXT NOT NULL, message_id TEXT NOT NULL, ts TEXT NOT NULL,
    PRIMARY KEY (node, message_id)
);
CREATE TABLE IF NOT EXISTS edges (
    src TEXT NOT NULL, dst TEXT NOT NULL, label TEXT NOT NULL, message_id TEXT NOT NULL,
    PRIMARY KEY (src, dst, label)
);
CREATE TABLE IF NOT EXISTS changes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL, ts TEXT NOT NULL, node TEXT NOT NULL, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proposed_deletions (message_id TEXT, op TEXT, target TEXT);
"""


def describe(node: dict) -> str:
    """One line per node, as the model sees it."""
    parts = [node["id"], node["type"] + (f"/{node['kind']}" if node["kind"] else ""), node["name"]]
    if node["detail"]:
        parts.append(node["detail"])
    if node["time"]:
        parts.append(f"time={node['time']}")
    for field in ("priority", "status"):
        if node[field]:
            parts.append(f"{field}={node[field]}")
    return " | ".join(parts)


class Graph:
    def __init__(self, store: MessageStore) -> None:
        self.store = store
        self.init()

    @property
    def db(self):
        return self.store.db  # reopened by store.reset()

    def init(self) -> None:
        with self.store.lock:
            self.db.executescript(SCHEMA)

    # ------------------------------------------------------------ read ----
    def nodes(self, ids: list[str] | None = None) -> list[dict]:
        """All live nodes (or those asked for by id), most recently updated first."""
        with self.store.lock:
            rows = self.db.execute("SELECT * FROM nodes ORDER BY updated DESC, num DESC").fetchall()
        out = [{**dict(r), "id": f"n{r['num']}"} for r in rows]
        if ids is None:
            return [n for n in out if n["status"] != "retired"]
        return [n for n in out if n["id"] in set(ids)]

    def find(self, key: str) -> list[dict]:
        """Nodes for an id or a name. All nodes whose name holds every word of `key`
        (exact name first); if no name does, those whose detail does."""
        by_id = re.match(r"\s*(n\d+)\b", key)  # "n8", or "n8 Name" copied from the index
        if by_id:
            return self.nodes([by_id.group(1)])
        words = set(re.findall(r"\w+", key.lower()))
        if not words:
            return []
        nodes = self.nodes()
        for field in ("name", "detail"):
            found = [n for n in nodes if words <= set(re.findall(r"\w+", (n[field] or "").lower()))]
            if found:
                return sorted(found, key=lambda n: n["name"].lower() != key.lower())
        return []

    def sources(self, node_id: str) -> list[str]:
        with self.store.lock:
            return [r[0] for r in self.db.execute(
                "SELECT message_id FROM node_sources WHERE node = ? ORDER BY ts, message_id", (node_id,))]

    def edges(self, ids: list[str]) -> list[tuple[str, str, str]]:
        """Edges touching any of these ids."""
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self.store.lock:
            return [tuple(r) for r in self.db.execute(
                f"SELECT src, label, dst FROM edges WHERE src IN ({marks}) OR dst IN ({marks})",
                [*ids, *ids])]

    def history(self, limit: int = 200) -> list[str]:
        """Latest changes first."""
        with self.store.lock:
            return [f"{r['message_id']} {r['ts'][:16]} {r['summary']}" for r in self.db.execute(
                "SELECT * FROM changes ORDER BY seq DESC LIMIT ?", (limit,))]

    # ----------------------------------------------------------- write ----
    def apply(self, ops: list, *messages: dict) -> dict:
        """Apply the model's operations. Bad operations are skipped.

        `messages` are those the call covered, the current one last. An operation is
        sourced to its `source_message` if that is one of them, else to the current one.
        """
        stamps = {m["id"]: m["ts"] for m in messages}
        current = messages[-1]["id"]
        preview = os.environ.get("MEMORY_DELETE_PREVIEW") == "1"
        refs: dict[str, str] = {}
        done: dict[str, int] = {}
        # the model sometimes links "a2" without giving refs: then it means the 2nd add
        for number, add in enumerate((o for o in ops if isinstance(o, dict) and o.get("op") == "add"), 1):
            add.setdefault("ref", f"a{number}")
        errors: list[str] = []
        # Deletes run last, so nothing in the same response can bring a target back.
        order = {"add": 0, "update": 1, "link": 2, "unlink": 3, "delete": 4, "redact": 5, "delete_message": 6}
        ops = [o for o in ops if isinstance(o, dict) and o.get("op") in order]
        with self.store.lock:
            for op in sorted(ops, key=lambda o: order[o["op"]]):
                kind = op["op"]
                mid = op.get("source_message") if op.get("source_message") in stamps else current
                ts = stamps[mid]
                try:
                    if (kind.startswith("delete") or kind == "redact") and preview:
                        target = op.get("id") or op.get("message_id")
                        with self.db:
                            self.db.execute("INSERT INTO proposed_deletions VALUES (?,?,?)", (mid, kind, target))
                    elif kind == "redact":
                        from redact import redact  # imported here: redact -> recall -> graph
                        redact(self, op["message_id"], op["text"])
                    elif kind == "delete_message":
                        self.delete_message(op["message_id"])
                    else:
                        with self.db:
                            getattr(self, f"_{kind}")(op, refs, mid, ts)
                    done[kind] = done.get(kind, 0) + 1
                except Exception as e:  # one bad operation must not stop the deletions after it
                    errors.append(f"{kind}: {type(e).__name__} {e}")
        return {"applied": done, "errors": errors}

    def _exists(self, node_id: str) -> bool:
        return bool(self.nodes([node_id]))

    def _resolve(self, key: str, refs: dict) -> str:
        key = refs.get(key, key)
        if self._exists(key) or self.store.get([key]):
            return key
        raise ValueError(f"unknown id {key!r}")

    def _log(self, mid: str, ts: str, node_id: str, verb: str) -> None:
        line = describe(self.nodes([node_id])[0])
        self.db.execute("INSERT INTO changes (message_id, ts, node, summary) VALUES (?,?,?,?)",
                        (mid, ts, node_id, f"{verb} {line}"))

    def _source(self, node_id: str, mid: str, ts: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO node_sources VALUES (?,?,?)", (node_id, mid, ts))

    def _add(self, op: dict, refs: dict, mid: str, ts: str) -> None:
        if op["type"] not in TYPES:
            raise ValueError(f"unknown type {op['type']!r}")
        values = [_text(op.get(f)) for f in FIELDS]
        if not values[1]:
            raise ValueError("add without a name")
        cur = self.db.execute(
            f"INSERT INTO nodes ({','.join(FIELDS)}, updated) VALUES ({'?,' * len(FIELDS)}?)", [*values, ts])
        node_id = f"n{cur.lastrowid}"
        op["assigned"] = node_id  # visible in the debug log
        if op.get("ref"):
            refs[str(op["ref"])] = node_id
        self._source(node_id, mid, ts)
        self._log(mid, ts, node_id, "add")

    def _update(self, op: dict, refs: dict, mid: str, ts: str) -> None:
        node_id = refs.get(op["id"], op["id"])
        if not self._exists(node_id):
            raise ValueError(f"unknown node {node_id!r}")
        changed = {f: _text(op[f]) for f in FIELDS if f in op}
        if "type" in changed and changed["type"] not in TYPES:
            raise ValueError(f"unknown type {changed['type']!r}")
        for field in op.get("clear") or []:  # a targeted erase
            if field in ("kind", "detail", "time", "priority", "status"):
                changed[field] = None
        if op.get("purge"):  # part of a forget request: drop the old values from history
            self.db.execute("DELETE FROM changes WHERE node = ?", (node_id,))
        changed["updated"] = ts
        self.db.execute(f"UPDATE nodes SET {', '.join(f'{f} = ?' for f in changed)} WHERE num = ?",
                        [*changed.values(), int(node_id[1:])])
        self._source(node_id, mid, ts)
        self._log(mid, ts, node_id, "update")

    def _link(self, op: dict, refs: dict, mid: str, ts: str) -> None:
        src, dst = self._resolve(op["from"], refs), self._resolve(op["to"], refs)
        self.db.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?)", (src, dst, str(op["label"]), mid))

    def _unlink(self, op: dict, refs: dict, mid: str, ts: str) -> None:
        self.db.execute("DELETE FROM edges WHERE src = ? AND dst = ? AND label = ?",
                        (op["from"], op["to"], str(op["label"])))

    def _delete(self, op: dict, refs: dict, mid: str, ts: str) -> None:
        node_id = op["id"]
        if not self._exists(node_id):
            raise ValueError(f"unknown node {node_id!r}")
        self._remove_node(node_id)

    def _remove_node(self, node_id: str) -> None:
        self.db.execute("DELETE FROM nodes WHERE num = ?", (int(node_id[1:]),))
        self.db.execute("DELETE FROM node_sources WHERE node = ?", (node_id,))
        self.db.execute("DELETE FROM edges WHERE src = ? OR dst = ?", (node_id, node_id))
        self.db.execute("DELETE FROM changes WHERE node = ?", (node_id,))

    def delete_message(self, message_id: str) -> None:
        """Remove a message and what rests only on it. Nodes with other sources stay."""
        if not self.store.delete([message_id]):
            raise ValueError(f"unknown message {message_id!r}")
        with self.db:
            affected = [r[0] for r in self.db.execute(
                "SELECT node FROM node_sources WHERE message_id = ?", (message_id,))]
            self.db.execute("DELETE FROM node_sources WHERE message_id = ?", (message_id,))
            self.db.execute("DELETE FROM edges WHERE message_id = ? OR src = ? OR dst = ?", (message_id,) * 3)
            self.db.execute("DELETE FROM changes WHERE message_id = ?", (message_id,))
            for node_id in affected:
                if not self.sources(node_id):
                    self._remove_node(node_id)

    def dump(self) -> str:
        """The whole graph as text, for inspection."""
        nodes = sorted(self.nodes(), key=lambda n: n["num"])
        lines = [f"{describe(n)}  <- {','.join(self.sources(n['id']))}" for n in nodes]
        lines += [f"{s} -[{label}]-> {d}" for s, label, d in self.edges([n["id"] for n in nodes])]
        return "\n".join(lines)


def _text(value):
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)
