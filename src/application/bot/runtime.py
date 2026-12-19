"""Shared model transport and token estimate for the group-query plugin."""
from __future__ import annotations

import json
from typing import Any

# Compatibility exports for existing bounded-read callers.
from src.application.read_execution import RunStopped, bounded_call as bounded_call, check_run as check_run
from src.infrastructure.openai_chat_completions import create_chat_completion
from src.infrastructure.openai_responses import create_response


def token_estimate(value: Any) -> int:
    # Conservative UTF-8 bound; no provider usage from a different input is reused.
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) // 2 + 1


def request_model(*, settings, api_key: str, messages: list[dict], tools: list[dict], timeout: float, require_tool: bool = False) -> dict:
    common = dict(api_key=api_key, base_url=settings.base_url, model=settings.model,
                  timeout=timeout, max_output_tokens=settings.max_output_tokens, temperature=None,
                  tool_choice="required" if require_tool else "auto")
    if settings.api_kind == "openai-completions":
        schemas = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                    "parameters": t["input_schema"]}} for t in tools]
        raw = create_chat_completion(**common, messages=messages, tools=schemas,
                                     thinking={"type": "disabled"} if settings.provider == "deepseek" else None)
        choices = raw.get("choices") or []
        if not choices or not isinstance(choices[0].get("message"), dict):
            raise RunStopped("MODEL_ERROR", "invalid_response")
        return {"message": choices[0]["message"], "finish_reason": choices[0].get("finish_reason"), "usage": raw.get("usage", {})}
    items = []
    for message in messages:
        if message["role"] == "system":
            continue
        if message["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": message["content"]})
        elif message.get("tool_calls"):
            for call in message["tool_calls"]:
                items.append({"type": "function_call", "call_id": call["id"], **call["function"]})
        else:
            items.append({"role": message["role"], "content": message.get("content") or ""})
    schemas = [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["input_schema"]} for t in tools]
    raw = create_response(**common, input_items=items, instructions="\n\n".join(m["content"] for m in messages if m["role"] == "system"), tools=schemas)
    calls, texts = [], []
    for item in raw.get("output", []):
        if item.get("type") == "function_call":
            calls.append({"id": item["call_id"], "type": "function", "function": {"name": item["name"], "arguments": item["arguments"]}})
        elif item.get("type") == "message":
            texts.extend(c.get("text", "") for c in item.get("content", []) if c.get("type") == "output_text")
    if raw.get("status") == "incomplete" and (raw.get("incomplete_details") or {}).get("reason") != "max_output_tokens":
        raise RunStopped("MODEL_ERROR", "incomplete_response")
    reason = "length" if raw.get("status") == "incomplete" else "tool_calls" if calls else "stop"
    if raw.get("status") not in {"completed", "incomplete"}:
        raise RunStopped("MODEL_ERROR", "invalid_response")
    return {"message": {"role": "assistant", "content": "".join(texts), "tool_calls": calls}, "finish_reason": reason, "usage": raw.get("usage", {})}
