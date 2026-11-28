"""The read step shared by /message and /answer: fit text to a token budget, and fetch what a
model's read request asks for (nodes from the graph, raw messages from the message store).
"""
from __future__ import annotations

import os

from agent import tokens
from graph import Graph, describe
from store import MessageStore

PROMPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")

SEARCH_HITS = 5         # messages per search term
SNIPPET = 400           # characters of a message found by search


def prompt_file(name: str) -> str:
    with open(os.path.join(PROMPTS, name), encoding="utf-8") as f:
        return f.read()


def fit(lines: list[str], budget: int) -> list[str]:
    """Take lines in order until the token budget is full."""
    out = []
    for line in lines:
        budget -= tokens(line) + 1
        if budget < 0:
            break
        out.append(line)
    return out


def cost(lines: list[str]) -> int:
    return sum(tokens(x) + 1 for x in lines)


def sections(parts: list[tuple[str, list[str]]]) -> str:
    return "\n\n".join(f"# {title}\n" + ("\n".join(lines) or "(none)") for title, lines in parts)


def index_lines(nodes: list[dict]) -> list[str]:
    return [f"{n['id']} | {n['type']}{'/' + n['kind'] if n['kind'] else ''} | {n['name']}" for n in nodes]


def _line(row: dict, limit: int) -> str:
    return f"{row['id']} {row['ts'][:16]} {' '.join(row['text'].split())[:limit]}"


def fetch(store: MessageStore, graph: Graph, request: dict, budget: int, *,
          exclude: set[str] = frozenset(), list_others: bool = True) -> tuple[str, dict]:
    """What the read request asked for, within `budget`.

    `exclude`: message ids the model already has. `list_others`: also name the nodes that
    were not asked for (the writing step needs them to avoid duplicates).
    """
    nodes, missing = {}, []
    wanted = list(request["messages"])
    for key in request["nodes"]:
        if store.get([key]):  # a message id listed under nodes
            wanted.append(key)
            continue
        found = graph.find(key)
        if not found:
            missing.append(key)
        nodes.update({n["id"]: n for n in found})
    wanted = [i for i in dict.fromkeys(wanted) if i not in exclude]

    everything = graph.nodes()
    others = [n for n in everything if n["id"] not in nodes] if list_others else []
    reserve = min(cost(index_lines(others)), budget // 4)  # room to show what else exists
    # nodes and links leave room for messages only if any were asked for
    share = (budget - reserve) * (65 if wanted or request["search"] else 100) // 100

    node_lines = fit([f"{describe(n)}  <- {','.join(graph.sources(n['id']))}" for n in nodes.values()], share)
    shown = list(nodes)[:len(node_lines)]
    names = {n["id"]: n["name"] for n in everything}

    def label(key: str) -> str:
        return f"{key} ({names[key]})" if key in names else key

    edge_lines = fit([f"{label(s)} -[{text}]-> {label(d)}" for s, text, d in graph.edges(shown)],
                     share - cost(node_lines))

    room = budget - reserve - cost(node_lines) - cost(edge_lines)
    found: dict[str, str] = {}
    rows = store.get(wanted)
    missing += [i for i in wanted if i not in {r["id"] for r in rows}]
    per_message = max(SNIPPET, room * 4 // max(1, len(rows)) - 40)
    for r in rows:  # asked for by id: in full as far as the budget allows
        found[r["id"]] = _line(r, per_message)
    for term in request["search"]:
        hits = [r for r in store.search(term, limit=SEARCH_HITS + len(exclude)) if r["id"] not in exclude]
        if not hits:
            missing.append(term)
        for r in hits[:SEARCH_HITS]:
            found.setdefault(r["id"], _line(r, SNIPPET))
    message_lines = fit(list(found.values()), room)
    missing = fit(missing, max(0, room - cost(message_lines)) + 100)

    parts = [("NODES YOU ASKED FOR (in full)", node_lines), ("THEIR LINKS", edge_lines),
             ("EARLIER MESSAGES", message_lines), ("NOT FOUND", missing)]
    if list_others:
        index = fit(index_lines(others), budget - cost(node_lines + edge_lines + message_lines + missing))
        parts.append(("OTHER NODES (id | type | name; not read in full)", index))
    return sections(parts), {"nodes": shown, "messages": list(found)[:len(message_lines)],
                             "not_found": missing}
