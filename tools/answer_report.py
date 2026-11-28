"""Readable report of the practice questions from a harness run.

  python3 tools/answer_report.py <run_dir> <output.md>
"""
import json
import os
import sys


def build(run_dir: str, data: str = "data/dev/persona_a") -> str:
    def lines(path):
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    expected = {q["id"]: q for q in lines(os.path.join(data, "questions.jsonl"))}
    records = [r for r in lines(os.path.join(run_dir, "graded.jsonl")) if r["kind"] == "question"]
    labels: dict[str, int] = {}
    body, found, wanted_total, rejected = [], 0, 0, 0
    for r in records:
        q = expected[r["id"]]
        labels[r.get("label", "?")] = labels.get(r.get("label", "?"), 0) + 1
        wanted = [i for i in q.get("evidence", []) if i not in q.get("forgotten", [])]
        cited = r.get("evidence_message_ids", [])
        found += len(set(wanted) & set(cited))
        wanted_total += len(wanted)
        calls = r.get("llm_calls", [])
        rejected += sum(c["status"] != 200 for c in calls)
        body += [f"## {r['id']} · {r.get('category', '')} · {r.get('label', '?')}", "",
                 f"**Judge ({r.get('judge', '?')}):** {r.get('label', '?')}, grounding {r.get('grounding', '?')}/2, "
                 f"usefulness {r.get('usefulness', '?')}/2, score {r.get('score', '?')}, votes {', '.join(r.get('votes', []))}  ",
                 f"**Reason:** {r.get('reason', '')}", "",
                 f"**Question** ({r['as_of'][:16].replace('T', ' ')}): {r['question']}", "",
                 f"**Our answer:** {r['answer'] or '(empty)'}", "",
                 f"**Expected:** {q['reference_answer']}", "",
                 f"Evidence cited: {', '.join(cited) or 'none'} · expected: {', '.join(q.get('evidence', [])) or 'none'}", ""]
        for step in r.get("trace", []):
            if step["step"] == "read request":
                asked = "; ".join(f"{k}: {', '.join(step[k])}" for k in ("nodes", "messages", "search", "time") if step.get(k))
                body.append(f"- Asked to read ({step['index_shown']} entities listed): {asked or 'nothing'}")
            elif step["step"] == "fetched":
                got = "; ".join(f"{k}: {', '.join(step[k])}" for k in ("nodes", "messages", "not_found") if step.get(k))
                body.append(f"- Fetched: {got or 'nothing'}")
            elif step["step"] == "error":
                body.append(f"- ⚠ {step['error']}")
        tokens = [c["estimated_tokens"] for c in calls]
        body += [f"- {len(calls)} calls, {sum(tokens)} input tokens {tokens}, {r['latency_s']} s", ""]
    judge = records[0].get("judge", "?") if records else "?"
    score = 100 * sum(r.get("score", 0) * r.get("difficulty", 1) for r in records) / max(1, sum(r.get("difficulty", 1) for r in records))
    head = ["# Answer report", "",
            f"**Question score: {score:.1f} / 100** (judge: {judge})", "",
            f"Labels (from the harness judge): {', '.join(f'{k} {v}' for k, v in sorted(labels.items()))}", "",
            f"Expected evidence messages cited: {found}/{wanted_total}. Calls rejected by the gateway: {rejected}.", "",
            *(["The offline judge only matches keywords: read the answers yourself.", ""] if judge == "offline" else [])]
    return "\n".join(head + body) + "\n"


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    with open(sys.argv[2], "w", encoding="utf-8") as out:
        out.write(build(sys.argv[1]))
    print("wrote", sys.argv[2])
