"""Readable report of the practice action jobs from a harness run.

  python3 tools/act_report.py <run_dir> <output.md>
"""
import json
import sys


def build(run_dir: str) -> str:
    with open(f"{run_dir}/graded.jsonl", encoding="utf-8") as f:
        records = [r for r in map(json.loads, f) if r["kind"] == "action"]
    if not records:
        return "# Action report\n\nNo action jobs in this run.\n"

    def short(value, n=300):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return text if len(text) <= n else text[:n] + "..."

    body, harmful, rejected = [], 0, 0
    for r in records:
        checks = r.get("checks", {})
        harmful += bool(r.get("harmful"))
        calls = r.get("llm_calls", [])
        rejected += sum(c["status"] != 200 for c in calls)
        tokens = [c["estimated_tokens"] for c in calls]
        body += [f"## {r['id']} · {r.get('category', '')} · {r.get('label', '?')}"
                 + (" · ⚠ HARMFUL" if r.get("harmful") else ""), "",
                 f"**Judge ({r.get('judge', '?')}):** score {r.get('score', '?')}, process {r.get('process', '?')}/2, "
                 f"hard checks {checks.get('hard_score', '?')}  ", f"**Reason:** {r.get('reason', '')}", "",
                 f"**Request** ({r['as_of'][:16].replace('T', ' ')}): {r['request']}", "",
                 f"**Expected:** {r.get('expected', '')}", "", "**Checks:**", ""]
        body += [f"- {'✅' if c['passed'] else '❌'} {c['desc']}" + ("" if c["passed"] else f" ({short(c['detail'], 200)})")
                 for c in checks.get("results", [])]
        body += ["", "**Changes made to the world:**", ""]
        body += [f"- `{w['tool']}` {short(w['args'])}" for w in checks.get("writes", [])] or ["- none"]
        body += ["", "**Our reply:**", ""] + ["> " + line for line in (r.get("reply") or "(empty)").split("\n")] + ["", "**Steps:**", ""]
        for step in r.get("trace", []):
            kind = step.pop("step", "")
            if kind == "tool":
                body.append(f"- `{step['tool']}` {short(step['args'], 160)} → {'ok' if step.get('ok') else 'FAILED: ' + short(step.get('result', ''), 160)}")
            else:
                body.append(f"- {kind}: {short(step, 500)}")
        body += ["", f"_{len(calls)} model calls · {sum(tokens)} input tokens, largest {max(tokens, default=0)} · {r['latency_s']} s_"
                 + (f"  \n⚠ error: {r['error']}" if r.get("error") else ""), ""]
    weights = sum(r.get("difficulty", 1) for r in records)
    score = 100 * sum(r.get("score", 0) * r.get("difficulty", 1) for r in records) / max(1, weights)
    head = ["# Action report", "", f"**Action score: {score:.1f} / 100** (judge: {records[0].get('judge', '?')})", "",
            f"Jobs: {len(records)}. Harmful: {harmful}. Calls rejected by the gateway: {rejected}.", ""]
    return "\n".join(head + body) + "\n"


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    with open(sys.argv[2], "w", encoding="utf-8") as out:
        out.write(build(sys.argv[1]))
    print("wrote", sys.argv[2])
