"""One command: local gateway + your server + the harness on persona A + readable reports.

  .venv/bin/python tools/run_ingest.py <run-name> [--delete] [extra harness arguments]

Writes runs/<run-name>/ingest_report.md, answer_report.md and act_report.md (plus the memory it built, in
runs/<run-name>/memory). Uses the key in .env and is held to the real budgets by the local
gateway. --delete: really delete (as the submission does), overriding the preview setting.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait(url: str, process, log: str) -> None:
    for _ in range(100):
        if process.poll() is not None:
            break
        try:
            urllib.request.urlopen(url, timeout=1).read()
            return
        except OSError:
            time.sleep(0.2)
    sys.exit(f"did not start; see {log}")


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
        sys.exit(__doc__)
    extra = sys.argv[2:]
    delete = "--delete" in extra
    extra = [a for a in extra if a != "--delete"]
    os.chdir(ROOT)
    out = os.path.join("runs", sys.argv[1])
    memory = os.path.abspath(os.path.join(out, "memory"))
    shutil.rmtree(memory, ignore_errors=True)
    os.makedirs(memory, exist_ok=True)

    env = dict(os.environ)
    if os.path.exists(".env"):
        with open(".env", encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    env.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    env.setdefault("OPENROUTER_API_KEY", env.get("OPENAI_API_KEY", ""))
    if delete:
        env["MEMORY_DELETE_PREVIEW"] = "0"
    prompts = os.path.abspath(os.path.join(out, "prompts"))  # frozen, so edits don't affect this run
    shutil.rmtree(prompts, ignore_errors=True)
    shutil.copytree("prompts", prompts)
    env["PROMPTS_DIR"] = prompts

    proxy_port, port = free_port(), free_port()
    gateway, system = f"http://localhost:{proxy_port}", f"http://localhost:{port}"
    calls = os.path.join(out, "llm_calls.jsonl")
    if os.path.exists(calls):
        os.remove(calls)
    processes = []
    try:
        with open(os.path.join(out, "proxy.log"), "w") as plog, open(os.path.join(out, "server.log"), "w") as slog:
            processes.append(subprocess.Popen(
                [sys.executable, "-m", "harness.proxy", "--port", str(proxy_port), "--log", calls],
                env=env, stdout=plog, stderr=subprocess.STDOUT))
            wait(gateway + "/health", processes[-1], plog.name)
            processes.append(subprocess.Popen(
                [sys.executable, "server.py"],
                env={**env, "OPENAI_BASE_URL": gateway + "/v1", "PORT": str(port),
                     "MEMORY_DEBUG": "1", "MEMORY_DIR": memory},
                stdout=slog, stderr=subprocess.STDOUT))
            wait(system + "/health", processes[-1], slog.name)
            subprocess.run([sys.executable, "-m", "harness.run", "--system", system, "--data",
                            "data/dev/persona_a", "--world", "auto", "--judge", "offline",
                            "--proxy", gateway, "--out", out, *extra], env=env, check=True)
    finally:
        for p in processes:
            p.terminate()

    from act_report import build as build_actions
    from answer_report import build as build_answers
    from ingest_report import build
    answers = os.path.join(out, "answer_report.md")
    with open(answers, "w", encoding="utf-8") as f:
        f.write(build_answers(out))
    actions = os.path.join(out, "act_report.md")
    with open(actions, "w", encoding="utf-8") as f:
        f.write(build_actions(out))
    report = os.path.join(out, "ingest_report.md")
    with open(report, "w", encoding="utf-8") as f:
        f.write(build(memory))
    with open(calls, encoding="utf-8") as f:
        made = [json.loads(line) for line in f]
    print(f"gateway: {len(made)} calls, {sum(c['status'] != 200 for c in made)} rejected, "
          f"${sum(c['cost_usd'] for c in made):.4f}")
    print("reports:", report, answers, actions)


if __name__ == "__main__":
    main()
