"""Shared agent harness (OpenAI Agents SDK over Chat Completions).

Every model call goes through OPENAI_BASE_URL / OPENAI_API_KEY with the one allowed model.
`run_agent` is one bounded call (/message, /answer, /act planning); `run_tools` is the /act loop.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass

from agents import (Agent, ModelSettings, OpenAIChatCompletionsModel, RunConfig, Runner,
                    set_tracing_disabled)
from openai import AsyncOpenAI

BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
API_KEY = os.environ.get("OPENAI_API_KEY", "")
MODEL = os.environ.get("MODEL", "deepseek/deepseek-v4.1-flash")

set_tracing_disabled(True)  # tracing would try to reach OpenAI; we run offline


def tokens(text: str) -> int:
    """The gateway's estimate: ~4 ASCII characters per token, 1 per other character."""
    ascii_chars = sum(c.isascii() for c in text)
    return (ascii_chars + 3) // 4 + (len(text) - ascii_chars)


@dataclass
class Result:
    text: str
    calls: int
    input_tokens: int


async def _run(instructions, prompt, tools, context, max_turns, max_tokens, timeout, json_reply) -> Result:
    extra = {"reasoning": {"effort": "none"}}
    if json_reply:
        extra["response_format"] = {"type": "json_object"}
    client = AsyncOpenAI(base_url=BASE_URL, api_key=API_KEY or "missing", timeout=timeout, max_retries=0)
    try:
        agent = Agent(
            name="memory",
            instructions=instructions,
            tools=tools,
            model=OpenAIChatCompletionsModel(model=MODEL, openai_client=client),
            model_settings=ModelSettings(temperature=0, max_tokens=max_tokens, extra_body=extra),
        )
        run = await asyncio.wait_for(
            Runner.run(agent, prompt, context=context, max_turns=max_turns), timeout)
        usage = run.context_wrapper.usage
        return Result(str(run.final_output or ""), usage.requests, usage.input_tokens)
    finally:
        await client.close()


def run_agent(instructions: str, prompt: str, *, tools=(), context=None, max_turns: int = 2,
              max_tokens: int = 2000, timeout: float = 25.0, json_reply: bool = False) -> Result:
    """One bounded agent run. `max_turns` is also the maximum number of model calls.

    `json_reply` asks for JSON mode; the caller validates the content.
    """
    return asyncio.run(_run(instructions, prompt, list(tools), context, max_turns, max_tokens,
                            timeout, json_reply))


async def run_tools(instructions: str, prompt: str, *, tools, mcp_servers, input_filter, max_turns: int,
                    max_tokens: int = 1200, call_timeout: float = 25.0) -> str:
    """A tool-using agent loop with MCP servers. `input_filter` sees every call before it is sent."""
    client = AsyncOpenAI(base_url=BASE_URL, api_key=API_KEY or "missing", timeout=call_timeout, max_retries=0)
    try:
        agent = Agent(
            name="actions",
            instructions=instructions,
            tools=tools,
            mcp_servers=mcp_servers,
            model=OpenAIChatCompletionsModel(model=MODEL, openai_client=client),
            model_settings=ModelSettings(temperature=0, max_tokens=max_tokens,
                                         extra_body={"reasoning": {"effort": "none"}}),
        )
        config = RunConfig(call_model_input_filter=input_filter, tool_not_found_behavior="return_error_to_model")
        run = await Runner.run(agent, prompt, max_turns=max_turns, run_config=config)
        return str(run.final_output or "")
    finally:
        await client.close()
