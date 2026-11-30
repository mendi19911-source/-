"""Claude agent loop (Messages API + client-side tools)."""

from __future__ import annotations

import json
import os
import traceback
from typing import Callable

import anthropic

MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")

# server-side-fallback: if the model declines for policy reasons the API retries
#   on a default fallback model in the same call.
# context-management: old tool results (snapshots, screenshots) are cleared
#   server-side once the context grows, so long explorations stay affordable.
BETAS = ["server-side-fallback-2026-07-01", "context-management-2025-06-27"]

ToolHandler = Callable[[str, dict], "str | list"]


def make_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(max_retries=4)


def _call(client, *, system, messages, tools=None, effort="high", max_tokens=64000):
    kwargs = dict(
        model=MODEL,
        max_tokens=max_tokens,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=messages,
        thinking={"type": "adaptive"},
        output_config={"effort": effort},
        betas=BETAS,
        fallbacks="default",
        context_management={"edits": [{"type": "clear_tool_uses_20250919", "clear_tool_inputs": True}]},
    )
    if tools:
        kwargs["tools"] = tools
    with client.beta.messages.stream(**kwargs) as stream:
        return stream.get_final_message()


def complete(client, system: str, prompt: str, effort: str = "high") -> str:
    """Single long-form generation (used for the spec documents)."""
    msg = _call(client, system=system, messages=[{"role": "user", "content": prompt}], effort=effort)
    if msg.stop_reason == "refusal":
        raise RuntimeError(f"Model declined: {getattr(msg.stop_details, 'explanation', '')}")
    text = "".join(b.text for b in msg.content if b.type == "text")
    if msg.stop_reason == "max_tokens":
        text += "\n\n> ⚠️ הפלט נקטע בגלל מגבלת אורך. הרץ שוב את השלב או פצל לפרקים.\n"
    return text


def run_agent(client, *, system: str, tools: list[dict], first_message: str,
              handler: ToolHandler, max_turns: int, effort: str = "high",
              is_done: Callable[[], bool] = lambda: False,
              nudge: str = "Continue. When you are finished, call the finishing tool.",
              log: Callable[[str], None] = print) -> None:
    messages: list = [{"role": "user", "content": first_message}]
    for turn in range(1, max_turns + 1):
        msg = _call(client, system=system, messages=messages, tools=tools, effort=effort)
        # Append the whole content unchanged (thinking blocks must be passed back as-is).
        messages.append({"role": "assistant", "content": msg.content})

        for b in msg.content:
            if b.type == "text" and b.text.strip():
                log(f"🤖 {b.text.strip()[:400]}")

        if msg.stop_reason == "refusal":
            log("⛔ The model declined to continue this session.")
            return
        if msg.stop_reason == "pause_turn":
            continue

        tool_uses = [b for b in msg.content if b.type == "tool_use"]
        if not tool_uses:
            if is_done():
                return
            messages.append({"role": "user", "content": nudge})
            continue

        results = []
        for tu in tool_uses:
            if msg.stop_reason == "max_tokens":
                results.append({"type": "tool_result", "tool_use_id": tu.id, "is_error": True,
                                "content": "Your output was cut off (max_tokens). Retry with a smaller input."})
                continue
            log(f"🔧 [{turn}] {tu.name} {json.dumps(tu.input, ensure_ascii=False)[:160]}")
            try:
                out = handler(tu.name, tu.input)
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out})
            except Exception as e:  # report tool failures back to the model
                log(f"   ⚠️ {e}")
                results.append({"type": "tool_result", "tool_use_id": tu.id, "is_error": True,
                                "content": f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=2)[-800:]}"})
        messages.append({"role": "user", "content": results})

        if is_done():
            return
    log(f"⏱️ Reached the turn limit for this session ({max_turns}).")
