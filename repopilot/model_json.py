"""Read a JSON document from a tool-free call to the selected provider."""
import json
import re

import httpx

from . import telemetry
from .models import DEEPSEEK_FLASH, uses_responses
from .stream import consume_provider_stream


@telemetry.measured("llm.structured")
async def request_json(messages, config, transport=None, *, max_tokens, timeout=90, on_usage=None):
    model = config["model"]
    responses = uses_responses(model)
    if responses:
        if model in ("gpt-6.2-sol", "gpt-6.2-astra"):
            messages = [{**messages[0], "role": "developer"}, *messages[1:]]
        endpoint = "responses"
        body = dict(input=messages, store=False, max_output_tokens=max_tokens)
    else:
        endpoint = "chat/completions"
        budget_key = "max_tokens" if model == DEEPSEEK_FLASH else "max_completion_tokens"
        body = {"messages": messages, budget_key: max_tokens}
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        async with client.stream("POST", config["base"] + "/" + endpoint,
                                 headers={"Authorization": "Bearer " + config["key"]},
                                 json={**body, "model": model, "stream": True}) as response:
            response.raise_for_status()
            if "text/event-stream" in response.headers.get("content-type", ""):
                data = await consume_provider_stream(response, responses, lambda delta: None)
            else:
                data = json.loads(await response.aread())
    telemetry.record_tokens(data.get("usage") or {})
    if on_usage:
        on_usage(data.get("usage") or {})
    if responses:
        if data.get("status") in ("failed", "incomplete"):
            raise ValueError("模型输出未完成")
        raw = "".join(part.get("text", "") for item in data.get("output", []) if item.get("type") == "message"
                      for part in item.get("content", []) if part.get("type") == "output_text")
    else:
        choice = data["choices"][0]
        if choice.get("finish_reason") in ("length", "content_filter"):
            raise ValueError("模型输出未完成")
        raw = choice["message"]["content"]
    raw = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw, flags=re.I)
    return json.loads(raw)
