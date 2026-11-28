"""Does full-text search find the messages each practice question depends on?

  python3 tools/retrieval_eval.py [data/dev/persona_a]

For each question, only the messages up to its `after` id are loaded, the question text is
used as the query, and the listed `evidence` ids are looked for in the top results.
No model calls. Forgotten messages are not scored (nothing here deletes them yet).
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from store import MessageStore  # noqa: E402

data = sys.argv[1] if len(sys.argv) > 1 else "data/dev/persona_a"


def lines(name):
    with open(os.path.join(data, name), encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


stream, questions = lines("stream.jsonl"), lines("questions.jsonl")
KS = (5, 10)
found, total = {k: 0 for k in KS}, 0
with tempfile.TemporaryDirectory() as directory:
    store = MessageStore(directory)
    for q in questions:
        wanted = [i for i in q.get("evidence", []) if i not in q.get("forgotten", [])]
        if q.get("expect_abstain") or not wanted:
            continue
        store.reset()
        for message in stream:
            store.add(message)
            if message["id"] == q["after"]:
                break
        ranked = [r["id"] for r in store.search(q["question"], limit=max(KS))]
        total += len(wanted)
        for k in KS:
            found[k] += len(set(wanted) & set(ranked[:k]))
        missed = sorted(set(wanted) - set(ranked))
        if missed:
            print(f"{q['id']} {q['category']:<20} missed {missed}  | {q['question']}")
for k in KS:
    print(f"recall@{k}: {found[k]}/{total} = {found[k] / total:.0%}")
