"""/act: plan and read memory, then one agent works through the tasks with the world's tools (MCP).

  call 1 (plan)   request -> tasks, what to read from memory, which apps are needed
  code            fetches that, plus rules / events / open items and any "forget" messages
  calls 2..11     one agent takes the tasks one at a time: search (memory_search or app
                  tools), then act
  last call       only if the loop was cut short: report what was done

Budget (SPEC.md): 12 calls, 60,000 input tokens, 8,000 per call, 90 s. Code guards: tool
results are trimmed, older ones shrunk, an identical write is never sent twice. Nothing is
written to memory.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from agents import function_tool
from agents.mcp import MCPServerStreamableHttp
from agents.run_config import ModelInputData
from mcp.types import CallToolResult, TextContent

from agent import run_agent, run_tools, tokens
from graph import Graph
from rank import rank
from recall import (cost, fetch, fit, forget_lines, head_start, index_lines, prompt_file, sections, standing,
                    user_lines)
from schema import parse_plan
from store import MessageStore

PLAN_CALL = 2500        # input tokens of call 1
PLAN_HISTORY = 350
MEMORY_ROOM = 1300      # what call 1 asked for
ALWAYS_ROOM = 900       # rules, events, open items
FORGET_ROOM = 200
SEARCH_ROOM = 900       # one memory_search result
RESULT_LIMIT = 1300     # one tool result
OLD_RESULT = 220        # an older result, once the call is getting large
SOFT_CALL = 6500        # shrink older results above this
HARD_CALL = 7500        # never send more (limit 8,000)
LOOP_BUDGET = 53000     # all loop calls (total limit 60,000, incl. plan and last call)
READ_LIMIT = 10         # app lookups per job; after that the agent must act
HEAD_START = 400        # keyword matches shown to call 1
MAX_TURNS = 10          # model calls in the loop (limit 12 with plan and last call)
TOTAL_SECONDS = 84.0    # of the 90 s
FINAL_SECONDS = 9.0     # kept back for the last call

APPS = ("slack", "calendar", "email", "docs", "tasks", "reminders", "contacts")
ALWAYS_APPS = ("contacts", "reminders")
WRITES = {"slack_send_message", "slack_schedule_message", "calendar_create_event", "calendar_update_event",
          "calendar_cancel_event", "calendar_respond", "email_send", "email_reply", "docs_comment",
          "tasks_update", "reminders_create", "reminders_complete"}


class Stop(Exception):
    """The next model call would not fit the budget."""


def _clip(text: str, limit: int) -> str:
    """`text` within `limit` tokens."""
    if tokens(text) <= limit:
        return text
    note = " ...[cut: narrow the search or read one item]"
    while tokens(text) > limit - 15:
        text = text[: max(0, len(text) * (limit - 15) // tokens(text) - 10)]
    return text + note


class World(MCPServerStreamableHttp):
    """The mock world over MCP, with results trimmed and repeated writes blocked."""

    def __init__(self, url: str, apps: set[str], trace: list) -> None:
        super().__init__(params={"url": url, "timeout": 10}, cache_tools_list=True,
                         client_session_timeout_seconds=10,
                         tool_filter=lambda context, tool: tool.name.split("_", 1)[0] in apps)
        self.trace = trace
        self.done: set[str] = set()
        self.reads = 0

    async def call_tool(self, tool_name, arguments, meta=None):
        key = f"{tool_name} {json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"
        entry = {"step": "tool", "tool": tool_name, "args": arguments}
        self.trace.append(entry)
        if key in self.done:
            entry.update(ok=False, result="blocked: identical write already done")
            return _tool_result("Already done earlier in this job; not repeated.", True)
        if tool_name not in WRITES:
            self.reads += 1
            if self.reads > READ_LIMIT:
                entry.update(ok=False, result="blocked: lookup limit")
                return _tool_result("Lookup limit reached. Act now on what you have, then reply.", True)
        result = await super().call_tool(tool_name, arguments, meta)
        text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
        failed = bool(result.is_error)
        if tool_name in WRITES and not failed:
            self.done.add(key)
        entry.update(ok=not failed, result=text[:200])
        return _tool_result(_clip(text, RESULT_LIMIT), failed)


def _tool_result(text: str, failed: bool):
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=failed)


def _memory_tool(store: MessageStore, graph: Graph, trace: list):
    @function_tool(strict_mode=False)
    def memory_search(nodes: list[str] | None = None, search: list[str] | None = None,
                      messages: list[str] | None = None, time: list[str] | None = None) -> str:
        """Look in the user's memory.

        Args:
            nodes: names of people, things or events (or node ids) to read in full.
            search: words to look up in earlier messages.
            messages: message ids to read word for word.
            time: dates or "from..to" ranges (YYYY-MM-DD): what happens or was sent then.
        """
        request = {"nodes": nodes or [], "search": search or [], "messages": messages or [],
                   "time": time or []}
        text, found = fetch(store, graph, request, SEARCH_ROOM, list_others=False)
        trace.append({"step": "memory_search", **{k: v for k, v in request.items() if v},
                      "found": found["nodes"] + found["messages"]})
        return text

    return memory_search


def _output_text(item: dict) -> str:
    out = item.get("output", "")
    if isinstance(out, str):
        return out
    return "\n".join(str(p.get("text", "")) for p in out if isinstance(p, dict))


def _budget_filter(schema_tokens: int, usage: dict):
    """Runs before every loop call: keep it under the per-call and per-job limits."""
    def apply(data):
        model = data.model_data
        items = [dict(i) if isinstance(i, dict) else i for i in model.input]
        size = lambda: schema_tokens + tokens(model.instructions or "") + sum(
            tokens(json.dumps(i, ensure_ascii=False, default=str)) for i in items)
        latest = len(items)  # the results just received form the tail
        while latest and items[latest - 1].get("type") == "function_call_output":
            latest -= 1
        for target, indexes, keep in ((SOFT_CALL, range(latest), OLD_RESULT),
                                      (HARD_CALL, range(latest, len(items)), 600),
                                      (HARD_CALL, range(len(items)), 80)):
            for i in indexes:
                if size() <= target:
                    break
                if items[i].get("type") == "function_call_output":
                    items[i]["output"] = _clip(_output_text(items[i]), keep)
        total = size()
        if total > HARD_CALL or usage["tokens"] + total > LOOP_BUDGET:
            raise Stop(f"budget: next call {total}, used {usage['tokens']}")
        usage["tokens"] += total
        usage["calls"] += 1
        return ModelInputData(input=items, instructions=model.instructions)

    return apply


async def _loop(store, graph, mcp_url, apps, prompt, trace, usage, seconds) -> str:
    instructions = prompt_file("act_run.md")
    search = _memory_tool(store, graph, trace)
    async with World(mcp_url, apps, trace) as world:
        listed = (await world.session.list_tools()).tools
        schemas = [{"name": t.name, "description": t.description, "parameters": t.input_schema}
                   for t in listed if t.name.split("_", 1)[0] in apps]
        schemas.append({"name": search.name, "description": search.description,
                        "parameters": search.params_json_schema})
        schema_tokens = sum(tokens(json.dumps({"type": "function", "function": s})) for s in schemas)
        return await asyncio.wait_for(
            run_tools(instructions, prompt, tools=[search], mcp_servers=[world],
                      input_filter=_budget_filter(schema_tokens, usage), max_turns=MAX_TURNS), seconds)


def act_on_request(store: MessageStore, graph: Graph, request: str, world: dict) -> dict:
    started = time.monotonic()
    now = store.now() or datetime.now().astimezone().isoformat(timespec="seconds")
    clock = f"{now} ({datetime.fromisoformat(now).strftime('%A')})"
    asked = f"# NOW\n{clock}\n\n# REQUEST\n{request[:3000]}"
    trace: list[dict] = []
    usage = {"calls": 0, "tokens": 0}

    # call 1: plan and read request
    plan = {"tasks": [], "apps": [], "nodes": [], "messages": [], "search": [], "time": []}
    try:
        instructions = prompt_file("act_plan.md")
        room = PLAN_CALL - tokens(instructions) - tokens(asked) - 60
        history = fit(graph.history(), PLAN_HISTORY)
        user = fit(user_lines(graph), 150)
        found = head_start(store, request, HEAD_START)
        index = index_lines([n for _, _, n in rank(graph, now, request)], room - cost(history + user + found),
                            ranked=True)
        prompt = sections([("THE USER", user), ("MESSAGES MATCHING THE REQUEST'S WORDS", found),
                           ("MEMORY INDEX (type: id name; ...)", index),
                           ("RECENT CHANGES (newest first)", history)]) + "\n\n" + asked
        result = run_agent(instructions, prompt, timeout=12, json_reply=True, max_turns=1, max_tokens=700)
        plan = parse_plan(result.text)
        trace.append({"step": "plan", "input_tokens": result.input_tokens, **plan})
    except Exception as e:  # go on with the request as the only task and every app
        trace.append({"step": "plan failed", "error": f"{type(e).__name__}: {str(e)[:300]}"})
        plan["search"] = [request]

    # code: memory for the loop
    memory, fetched = fetch(store, graph, plan, MEMORY_ROOM, list_others=False, query=request)
    trace.append({"step": "fetched", **fetched})
    tasks = plan["tasks"] or [request]
    prompt = "\n\n".join([
        asked,
        "# TASKS (one at a time, in this order)\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(tasks, 1)),
        memory,
        sections([("ALWAYS IN VIEW (the user, rules, coming up, open and recently finished)",
                   standing(graph, now, ALWAYS_ROOM, set(fetched["nodes"]))[0]),
                  ("MESSAGES THAT MENTION FORGETTING", forget_lines(store, FORGET_ROOM))]),
    ])
    apps = {a.lower() for a in plan["apps"]} & set(APPS)
    apps = (apps | set(ALWAYS_APPS)) if apps else set(APPS)
    if apps & {"slack", "email"} or "contacts" in {a.lower() for a in plan["apps"]}:
        apps |= {"slack", "email"}  # messaging someone: the agent must see both to pick the right one

    # the loop
    try:
        left = TOTAL_SECONDS - FINAL_SECONDS - (time.monotonic() - started)
        reply = asyncio.run(_loop(store, graph, world["mcp_url"], apps, prompt, trace, usage, left))
        if not reply.strip():
            raise Stop("empty reply")
    except Exception as e:
        trace.append({"step": "loop stopped", "error": f"{type(e).__name__}: {str(e)[:300]}"})
        reply = _last_report(asked, tasks, memory, trace, TOTAL_SECONDS - (time.monotonic() - started))
    trace.append({"step": "usage", "loop_calls": usage["calls"], "loop_tokens_estimate": usage["tokens"],
                  "apps": sorted(apps), "seconds": round(time.monotonic() - started, 1)})
    return {"reply": reply, "trace": trace}


def _last_report(asked: str, tasks: list[str], memory: str, trace: list, seconds: float) -> str:
    """The loop was cut short: say what was and was not done, from the record of tool calls."""
    done = [f"{t['tool']} {json.dumps(t['args'], ensure_ascii=False)}" for t in trace
            if t.get("tool") in WRITES and t.get("ok")]
    looked = [f"{t['tool']}: {t.get('result', '')}" for t in trace
              if t.get("tool") and t["tool"] not in WRITES]
    prompt = "\n\n".join([asked, _clip(memory, 1000), sections([
        ("TASKS", tasks), ("CHANGES ACTUALLY MADE", fit(done, 900)),
        ("SOME OF WHAT WAS LOOKED UP", fit(looked[::-1], 700))])])
    try:
        return run_agent(prompt_file("act_reply.md"), prompt, timeout=max(3.0, min(seconds, 10.0)),
                         max_turns=1, max_tokens=400).text
    except Exception:
        return ("I could not finish this job. Changes made: " + ("; ".join(done) if done else "none") + ".")[:2000]
