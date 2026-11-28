"""What matters most right now: nodes ranked by entity relevance, time and recency, and the
context built from that ranking for the model calls.

score = 3 x entity relevance (names and words shared with the message, rarer words count more)
      + 2 x temporal relevance (a date the message mentions, or coming up soon)
      + 1 x recency (how recently the node changed)
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from graph import Graph, describe
from recall import CLOSED, HORIZON_DAYS, address_lines, fit, user_addresses, words as _words

W_ENTITY, W_TIME, W_RECENT = 3.0, 2.0, 1.0
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
def dates_in(text: str, ts: str) -> set[str]:
    """Dates a message points at: written dates, today / tonight / tomorrow, weekdays, next week."""
    today, low = date.fromisoformat(ts[:10]), text.lower()
    found = set(re.findall(r"\d{4}-\d{2}-\d{2}", text)) - {ts[:10]}
    days = set()
    if re.search(r"\b(today|tonight)\b", low):
        days.add(today)
    if "tomorrow" in low:
        days.add(today + timedelta(1))
    for number, name in enumerate(WEEKDAYS):
        if name in low:
            days.add(today + timedelta((number - today.weekday()) % 7))
    if "next week" in low:
        monday = today + timedelta(7 - today.weekday())
        days.update(monday + timedelta(i) for i in range(7))
    return found | {d.isoformat() for d in days}


def rank(graph: Graph, now: str, text: str = "") -> list[tuple[float, float, dict]]:
    """(score, relevance to this text, node), best first."""
    nodes = graph.nodes()  # most recently updated first
    words, mentioned = _words(text), dates_in(text, now)
    today = date.fromisoformat(now[:10])
    indexed = [(_words(n["name"]), _words(n["detail"])) for n in nodes]
    seen: dict[str, int] = {}
    for name, detail in indexed:
        for w in name | detail:
            seen[w] = seen.get(w, 0) + 1
    out = []
    for position, (node, (name, detail)) in enumerate(zip(nodes, indexed)):
        entity = min(1.0, sum(3 / seen[w] for w in words & name) + sum(1 / seen[w] for w in words & detail))
        timely = 0.0
        try:
            due = date.fromisoformat((node["time"] or "")[:10])
            ahead = (due - today).days
            if due.isoformat() in mentioned:
                timely = 1.0
            elif 0 <= ahead <= HORIZON_DAYS:
                timely = 1.0 - ahead / (2 * HORIZON_DAYS)
            elif ahead > HORIZON_DAYS or ahead >= -3:
                timely = 0.25
        except ValueError:
            pass
        recent = 1.0 - position / len(nodes)
        score = W_ENTITY * entity + W_TIME * timely + W_RECENT * recent
        if (node["priority"] or "").lower() == "noise":
            score -= 10
        relevance = entity + (1.0 if timely == 1.0 else 0.0)
        out.append((score, relevance, node))
    return sorted(out, key=lambda r: -r[0])


def _second_selves(graph: Graph) -> list[str]:
    """Hint at person nodes that look like the user (name equals the user's handle)."""
    nodes = graph.nodes()
    own = " ".join(f"{n['name']} {n['detail']}" for n in nodes if (n["kind"] or "") == "self").lower()
    handles = set(re.findall(r"@([a-z0-9_]+)(?![a-z0-9_.]*\.[a-z])", own)) | set(re.findall(r"([a-z0-9_]+)@[a-z]", own))
    handles |= {a.lstrip("@").split("@")[0].lower() for a in user_addresses(graph.store)}
    return [f"(possible second node for the user: {n['id']} {n['name']}. Unless the messages show a different "
            f"person, move its facts to the self node and set its status to retired.)"
            for n in nodes if n["type"] == "person" and (n["kind"] or "") != "self" and n["name"].lower() in handles]


def context(graph: Graph, now: str, text: str, budget: int) -> tuple[str, list[str]]:
    """The most important memory for a message, in full, within `budget` tokens:
    the user and their rules; carried-forward and upcoming items; what the message touches.
    Returns (text, node ids shown)."""
    ranked = rank(graph, now, text)
    today = now[:10]

    def closed(n):
        return (n["status"] or "").lower() in CLOSED

    def is_rule(n):
        kind = (n["kind"] or "").lower()
        return kind == "self" or (("rule" in kind or "preference" in kind) and not closed(n))

    def is_pending(n):
        upcoming = (n["time"] or "")[:10] >= today and (n["status"] or "").lower() != "cancelled"
        return (n["type"] == "carry" and not closed(n)) or upcoming

    rules = sorted((n for _, _, n in ranked if is_rule(n)), key=lambda n: (n["kind"] or "") != "self")
    pending = [n for _, _, n in ranked
               if is_pending(n) and not is_rule(n) and (n["priority"] or "").lower() != "noise"]
    related = [n for _, relevance, n in ranked if relevance > 0.2 and not is_rule(n) and not is_pending(n)]

    parts, ids, left = [], [], budget
    # pending is listed last so that it sits right next to the new message
    for title, nodes, share in (("THE USER AND THEIR RULES", rules, 25), ("MOST RELEVANT TO THIS MESSAGE", related, 55),
                                ("CARRIED FORWARD AND UPCOMING (does this message settle or change any?)", pending, 100)):
        lines = fit([f"{describe(n)}  <- {','.join(graph.sources(n['id']))}" for n in nodes], left * share // 100)
        left -= sum(len(line) // 4 + 2 for line in lines) + 20
        ids += [n["id"] for n in nodes[:len(lines)]]
        if title.startswith("THE USER"):
            if not any((n["kind"] or "") == "self" for n in rules):
                lines.insert(0, '(no node of kind "self" yet: add it as soon as you learn who the user is)')
            lines = address_lines(graph.store) + lines + _second_selves(graph)
        parts.append(f"# {title}\n" + ("\n".join(lines) or "(none)"))
    return "\n\n".join(parts), ids
