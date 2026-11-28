"""Readable report of an ingestion run: per message, what the model asked to read, what was
fetched and what it wrote; then the final graph.

  python3 tools/ingest_report.py <memory_dir> <output.md>

The server must have run with MEMORY_DEBUG=1. tools/run_ingest.py does all of it.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from graph import TYPES, Graph  # noqa: E402
from store import MessageStore, render  # noqa: E402

FIELDS = ("type", "kind", "name", "detail", "time", "priority", "status")


def build(memory_dir: str, data: str = "data/dev/persona_a") -> str:
    store = MessageStore(memory_dir)
    graph = Graph(store)
    with open(os.path.join(data, "stream.jsonl"), encoding="utf-8") as f:
        messages = {m["id"]: m for m in map(json.loads, f)}
    with open(os.path.join(memory_dir, "ingest.jsonl"), encoding="utf-8") as f:
        log = [json.loads(line) for line in f]

    state: dict[str, dict] = {}  # node id -> fields as of this point in the run

    def name(key, refs=None):
        key = (refs or {}).get(key, key)
        return f"{state[key].get('name')} ({key})" if key in state else str(key)

    def write(op, refs):
        kind = op["op"]
        source = f"  _(from {op['source_message']})_" if op.get("source_message") else ""
        if kind == "add":
            node = op.get("assigned")
            if not node:
                return f"- ADD (not applied) {op.get('name')}"
            state[node] = {f: op[f] for f in FIELDS if f in op}
            refs[op.get("ref")] = node
            extra = f"/{op['kind']}" if op.get("kind") else ""
            when = f" · time {op['time']}" if op.get("time") else ""
            when += "".join(f" · {f} {op[f]}" for f in ("priority", "status") if op.get(f))
            return f"- **ADD** `{node}` [{op['type']}{extra}] **{op['name']}**: {op.get('detail', '')}{when}{source}"
        if kind == "update":
            node = refs.get(op["id"], op["id"])
            lines = [f"- **UPDATE** {name(node)}{source}"]
            old = state.setdefault(node, {})
            for field in FIELDS:
                if field in op and op[field] != old.get(field):
                    lines.append(f"    - {field}: {old.get(field, '(empty)')}  \n      → {op[field]}")
                    old[field] = op[field]
            lines += [f"    - {field}: erased" for field in op.get("clear") or []]
            return "\n".join(lines if len(lines) > 1 else [lines[0] + " (no change)"])
        if kind in ("link", "unlink"):
            return f"- **{kind.upper()}** {name(op['from'], refs)} —_{op['label']}_→ {name(op['to'], refs)}{source}"
        if kind == "delete":
            return f"- **DELETE** {name(op['id'])}"
        if kind == "redact":
            return f"- **REDACT** from {op['message_id']} (words not repeated here)"
        return f"- **DELETE MESSAGE** {op['message_id']}"

    body = []
    for r in log:
        m = messages.get(r["id"], {})
        body += [f"## {r['id']} · {m.get('ts', '')[:16].replace('T', ' ')} · {m.get('type', '')}", ""]
        body += ["> " + line for line in render(m).split("\n")] + [""]
        if len(r["batch"]) > 1:
            body += [f"Also ingested here (queued earlier): {', '.join(r['batch'][:-1])}", ""]
        request, fetched = r.get("request"), r.get("fetched")
        if request is not None:
            asked = [f"{k}: {', '.join(v) if isinstance(v, list) else v}" for k, v in request.items() if v]
            body += ["**Call 1 asked to read:** " + ("; ".join(asked) or "nothing"), ""]
        if fetched:
            got = []
            if fetched["nodes"]:
                got.append("nodes " + ", ".join(name(i) for i in fetched["nodes"]))
            if fetched["messages"]:
                got.append("messages " + ", ".join(fetched["messages"]))
            if fetched["not_found"]:
                got.append("not found: " + ", ".join(fetched["not_found"]))
            body += ["**Fetched:** " + ("; ".join(got) or "nothing"), ""]
        if "ops" in r:
            refs: dict = {}
            ordered = sorted(r["ops"], key=lambda o: ["add", "update", "link", "unlink", "redact",
                                                      "delete", "delete_message"].index(o["op"]))
            body += ["**Call 2 wrote:**", ""] + ([write(op, refs) for op in ordered] or ["- nothing"]) + [""]
        if r.get("unread_writes"):
            body += [f"⚠ Changed without reading in full: {', '.join(r['unread_writes'])}", ""]
        body += [f"⚠ ERROR: {e}" for e in r["errors"]]
        if r.get("queued"):
            body += ["⚠ Queued for the next message" + (f" (given up: {r['given_up']})" if r.get("given_up") else ""), ""]
        body += [f"_{r['calls']} calls · {r['input_tokens']} input tokens · {r['seconds']} s_", ""]

    seconds = [r["seconds"] for r in log] or [0]
    head = ["# Ingestion report", "",
            "| Messages | Calls | Avg seconds | Max seconds | Max input tokens | Queued | With errors |",
            "|---|---|---|---|---|---|---|",
            f"| {len(log)} | {sum(r['calls'] for r in log)} | {sum(seconds) / len(seconds):.2f} | {max(seconds)} "
            f"| {max((r['input_tokens'] for r in log), default=0)} | {sum(bool(r.get('queued')) for r in log)} "
            f"| {sum(bool(r['errors']) for r in log)} |", "",
            "Final graph is at the end of this file.", ""]

    nodes = sorted(graph.nodes(), key=lambda n: n["num"])
    names = {n["id"]: n["name"] for n in nodes}
    tail = [f"# Final graph ({len(nodes)} nodes)", ""]
    for node_type in TYPES:
        group = [n for n in nodes if n["type"] == node_type]
        if not group:
            continue
        tail += [f"### {node_type}", ""]
        for n in group:
            kind = f" [{n['kind']}]" if n["kind"] else ""
            when = f" · time {n['time']}" if n["time"] else ""
            tail.append(f"- **{n['name']}** `{n['id']}`{kind}: {n['detail'] or ''}{when} · from "
                        f"{', '.join(graph.sources(n['id']))}")
        tail.append("")
    tail += ["### links", ""]
    tail += [f"- {names.get(s, s)} —_{label}_→ {names.get(d, d)}"
             for s, label, d in graph.edges(list(names))]
    tail += ["", "# Proposed deletions (preview mode: nothing was deleted)", ""]
    tail += [f"- from {a}: {b} {names.get(c, c)} `{c}`"
             for a, b, c in store.db.execute("SELECT * FROM proposed_deletions")] or ["- none"]
    return "\n".join(head + body + tail) + "\n"


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    with open(sys.argv[2], "w", encoding="utf-8") as out:
        out.write(build(sys.argv[1]))
    print("wrote", sys.argv[2])
