"""The read step shared by /message and /answer: fit text to a token budget, and fetch what a
model's read request asks for (nodes from the graph, raw messages from the message store).
"""
from __future__ import annotations

import os
import re
from datetime import date, timedelta

from agent import tokens
from graph import Graph, describe
from store import MessageStore

# PROMPTS_DIR lets a local run use a frozen copy of the prompts
PROMPTS = os.environ.get("PROMPTS_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")

SEARCH_HITS = 6         # messages per search term or name
SHORT_SNIPPET = 160     # of each message when many match
SNIPPET = 400           # characters of a message found by search
HORIZON_DAYS = 14       # how far ahead (and back, for finished items) reminders look
CLOSED = ("done", "cancelled")
STOP = set("""the and for with that this from your you are was were will have has had not but can just yes
hey okay its his her she him they them their our out about into over then than too very also some any all
what when where which who how why get got let now one two user assistant inbound add update message
channel event email text subject body folder inbox labels unread work thread start end title did does
anything something there been would could should tell please know need want make set send show much many""".split())


def words(text: str) -> set[str]:
    """The meaningful words of a text, for keyword matching."""
    return {w for w in re.findall(r"\w{3,}", (text or "").lower()) if w not in STOP}


def matches(store: MessageStore, text: str, limit: int = SEARCH_HITS, exclude: set[str] = frozenset()) -> list[dict]:
    """Raw messages containing the meaningful words of `text`, best first."""
    keys = words(text)
    ordered = [w for w in dict.fromkeys(re.findall(r"\w{3,}", text.lower())) if w in keys]
    query = " ".join(ordered[:25] + ordered[25:][-15:])  # a long text: words from its start and end
    if not query:
        return []
    return [r for r in store.search(query, limit=limit + len(exclude)) if r["id"] not in exclude][:limit]


def head_start(store: MessageStore, text: str, budget: int) -> list[str]:
    """Keyword matches given to a first call before it asks for anything."""
    return fit([_line(r, 220, words(text)) for r in matches(store, text, 8)], budget)


def user_addresses(store: MessageStore) -> list[str]:
    """The handle and email that messages to the user are sent to. Worked out from the stored
    messages (the most frequent single recipient of each), so deletions apply by themselves."""
    with store.lock:
        rows = store.db.execute(
            "SELECT recipient FROM messages WHERE source = 'inbound' AND recipient != '' "
            "AND recipient NOT LIKE '%,%' GROUP BY recipient ORDER BY COUNT(*) DESC").fetchall()
    handle = next((r[0] for r in rows if r[0].startswith("@")), None)
    email = next((r[0] for r in rows if "@" in r[0][1:]), None)
    return [a for a in (handle, email) if a]


def address_lines(store: MessageStore) -> list[str]:
    found = user_addresses(store)
    return [f"YOUR USER IS {', '.join(found)}. When any note or message mentions this handle or name, it means "
            f"your user: \"{found[0]} is doing X\" means \"you are doing X\". Never treat it as another person."] \
        if found else []


def forget_lines(store: MessageStore, budget: int) -> list[str]:
    """The user's chat messages about forgetting, so no later step repeats what they cover."""
    rows = store.search("forget delete erase", limit=5, type="chat")
    return fit([f"{r['id']} {' '.join(r['text'].split())[:200]}" for r in rows
                if re.search(r"\b(forget|delete|erase)\b", r["text"], re.I)], budget)


def user_lines(graph: Graph) -> list[str]:
    """Who the user is, for every prompt."""
    return address_lines(graph.store) + [describe(n) for n in graph.nodes() if (n["kind"] or "").lower() == "self"]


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


def index_lines(nodes: list[dict], budget: int = 10 ** 6, ranked: bool = False) -> list[str]:
    """Compact index, one line per type: `person: n3 Priya; n9 Nikhil`.

    `ranked`: the nodes are already in order of importance. Otherwise people and
    carried-forward items are taken first, then the rest, most recently updated first.
    """
    first = {"person": 0, "carry": 1}
    groups: dict[str, list[str]] = {}
    for node in nodes if ranked else sorted(nodes, key=lambda n: first.get(n["type"], 2)):
        entry = f"{node['id']} {node['name']}"
        budget -= tokens(entry) + 1 + (0 if node["type"] in groups else 4)
        if budget < 0:
            break
        groups.setdefault(node["type"], []).append(entry)
    return [f"{kind}: {'; '.join(entries)}" for kind, entries in groups.items()]


def standing(graph: Graph, now: str, budget: int, skip: set[str] = frozenset()) -> tuple[list[str], list[str]]:
    """What is always kept in view, in order of importance: who the user is, their rules,
    carried-forward items, what is due soon, high priority and open items, and what was
    recently finished. Returns (lines, node ids shown)."""
    today = date.fromisoformat(now[:10])
    soon, recent = (today + timedelta(HORIZON_DAYS)).isoformat(), (today - timedelta(HORIZON_DAYS)).isoformat()

    def rank(n):
        if (n["priority"] or "").lower() == "noise":
            return None
        kind, status = (n["kind"] or "").lower(), (n["status"] or "").lower()
        due = (n["time"] or "")[:10]
        if kind == "self":
            return 0, "the user"
        if status != "cancelled" and due and today.isoformat() <= due <= soon:
            return 3, "coming up"  # also a booking that is "done" but still ahead
        if status in CLOSED:
            return (6, "recently " + status) if n["updated"][:10] >= recent else None
        if "rule" in kind or "preference" in kind:
            return 1, "rule"
        if n["type"] == "carry":
            return 2, "carried forward"
        if (n["priority"] or "").lower() == "high":
            return 4, "high priority"
        if status in ("open", "tentative") or "routine" in kind:
            return 5, "open, date passed" if due else "open"
        return None

    picked = sorted(((rank(n), n) for n in graph.nodes() if n["id"] not in skip and rank(n)),
                    key=lambda p: (p[0][0], p[1]["time"] or "9"))
    who = address_lines(graph.store)
    lines = fit([f"[{r[1]}] {describe(n)}  <- {','.join(graph.sources(n['id']))}" for r, n in picked],
                budget - cost(who))
    return who + lines, [n["id"] for _, n in picked[:len(lines)]]


def _line(row: dict, limit: int, terms: set[str] = frozenset()) -> str:
    """One message, clipped. A long one shows its start and the part matching `terms`."""
    text = " ".join(row["text"].split())
    if len(text) > limit:
        low = text.lower()
        spots = [m.start() for t in terms for m in list(re.finditer(re.escape(t), low))[:20]]
        best = max(spots, default=0, key=lambda p: sum(t in low[max(0, p - limit // 4): p + limit // 2] for t in terms))
        if best > limit // 2:
            head = limit // 4
            start = max(head, best - limit // 4)
            text = f"{text[:head]} … {text[start:start + limit - head]}"
        text = text[:limit]
    return f"{row['id']} {row['ts'][:16]} {text}"


def fetch(store: MessageStore, graph: Graph, request: dict, budget: int, *,
          exclude: set[str] = frozenset(), list_others: bool = True,
          shown: set[str] = frozenset(), query: str = "") -> tuple[str, dict]:
    """What the read request asked for, within `budget`.

    `exclude`: message ids the model already has. `shown`: node ids it already has in full.
    `query`: the question or job; the messages are searched for its words too.
    The messages are the ground truth, so they are searched whatever the graph holds: for
    every search term, every name asked for (found in the graph or not) and the sources of
    the nodes read. `list_others`: also name the nodes that
    were not asked for (the writing step needs them to avoid duplicates).
    """
    nodes, missing, names_asked = {}, [], []
    wanted = list(request["messages"])
    for key in request["nodes"]:
        if store.get([key]):  # a message id listed under nodes
            wanted.append(key)
            continue
        found = graph.find(key)
        if not re.match(r"\s*n\d+\b", key):
            names_asked.append(key)
        else:  # search the messages for the people and places asked for by id
            names_asked += [n["name"] for n in found if n["type"] in ("person", "place", "organisation")]
        if not found and not matches(store, key, 1, exclude):
            missing.append(key)
        nodes.update({n["id"]: n for n in found})
    wanted = [i for i in dict.fromkeys(wanted) if i not in exclude]

    everything = graph.nodes()
    # temporal search: nodes dated in the range, and messages sent in it
    in_time: list[str] = []
    offset = (store.now() or "")[19:]
    for span in request.get("time", []):
        days = re.findall(r"\d{4}-\d{2}-\d{2}", span)
        if not days:
            missing.append(span)
            continue
        start, end = min(days), max(days)
        dated = [n for n in everything if start <= (n["time"] or "")[:10] <= end]
        nodes.update({n["id"]: n for n in dated})
        sent = [r for r in store.search(since=f"{start}T00:00:00{offset}", until=f"{end}T23:59:59{offset}",
                                        limit=SEARCH_HITS + len(exclude)) if r["id"] not in exclude]
        in_time += [r for r in sent[:SEARCH_HITS]]
        if not dated and not sent:
            missing.append(span)
    others = [n for n in everything if n["id"] not in nodes and n["id"] not in shown] if list_others else []
    reserve = min(cost(index_lines(others)), budget // 4)  # room to show what else exists
    # nodes and links leave room for messages only if any were asked for
    sources = [i for n in nodes for i in graph.sources(n)]
    has_messages = wanted or request["search"] or in_time or names_asked or sources or words(query)
    share = (budget - reserve) * (55 if has_messages else 100) // 100

    fresh = [n for n in nodes.values() if n["id"] not in shown]
    node_lines = fit([f"{describe(n)}  <- {','.join(graph.sources(n['id']))}" for n in fresh], share)
    full = [n["id"] for n in fresh[:len(node_lines)]]
    names = {n["id"]: n["name"] for n in everything}

    def label(key: str) -> str:
        return f"{key} ({names[key]})" if key in names else key

    linked = full + [i for i in nodes if i in shown]
    edge_lines = fit([f"{label(s)} -[{text}]-> {label(d)}" for s, text, d in graph.edges(linked)],
                     share - cost(node_lines))

    room = budget - reserve - cost(node_lines) - cost(edge_lines)
    terms = words(" ".join([query, *request["search"], *names_asked]))
    rows = store.get(wanted)
    missing += [i for i in wanted if i not in {r["id"] for r in rows}]
    groups: list[list[dict]] = []  # one list of matches for each thing looked up
    for term in request["search"]:
        hits = [r for r in store.search(term, limit=SEARCH_HITS + len(exclude)) if r["id"] not in exclude]
        if not hits:
            missing.append(term)
        groups.append(hits[:SEARCH_HITS])
    groups.append(matches(store, query, SEARCH_HITS, exclude))
    groups += [matches(store, name, SEARCH_HITS, exclude) for name in names_asked]
    groups.append(in_time)
    groups.append(store.get([i for i in dict.fromkeys(sources) if i not in exclude])[::-1])  # newest first
    # every lookup gets a turn, best match first, so a broad search cannot crowd out the rest
    merged: dict[str, dict] = {}
    for rank_ in range(max((len(g) for g in groups), default=0)):
        for group in groups:
            if rank_ < len(group):
                merged.setdefault(group[rank_]["id"], group[rank_])
    for r in rows:
        merged.pop(r["id"], None)
    found: dict[str, str] = {}
    share_by_id = room // 2 if merged else room  # messages asked for by id come first, in full if they fit
    per_message = max(SNIPPET, share_by_id * 4 // max(1, len(rows)) - 40)
    for r in rows:
        found[r["id"]] = _line(r, per_message, terms)
    # the more matches there are, the shorter each excerpt
    left = room - cost(list(found.values()))
    snippet = max(SHORT_SNIPPET, min(SNIPPET, left * 4 // max(1, len(merged)) - 40))
    for key, r in merged.items():
        found[key] = _line(r, snippet, terms)
    message_lines = fit(list(found.values()), room)
    if len(message_lines) < len(found):
        message_lines = fit(list(found.values()), room - 25)
        message_lines.append(f"({len(found) - len(message_lines)} more matches not shown: search more narrowly)")
    missing = fit(missing, max(0, room - cost(message_lines)) + 100)

    parts = [("NODES YOU ASKED FOR (in full)", node_lines), ("THEIR LINKS", edge_lines),
             ("EARLIER MESSAGES (ground truth)", message_lines), ("NOT FOUND", missing)]
    if list_others:
        index = index_lines(others, budget - cost(node_lines + edge_lines + message_lines + missing))
        parts.append(("OTHER NODES (type: id name; not read in full)", index))
    return sections(parts), {"nodes": full, "messages": [i for i, line in found.items() if line in message_lines],
                             "not_found": missing}
