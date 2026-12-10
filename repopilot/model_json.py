"""Read public text or JSON from a tool-free call to the selected provider."""
import json
import re
from contextlib import nullcontext

import httpx

from . import operations, telemetry
from .models import DEEPSEEK_FLASH, uses_responses
from .model_resilience import check_response, TransientFailure
from .stream import IncompleteModelOutput, check_finish_reason, consume_provider_stream


def text_packet(messages, config, max_tokens, *, use_effort=False):
    """Build the provider's wire request so callers can budget and inspect exactly what is sent."""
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
    packet = {**body, "model": model, "stream": True}
    if use_effort:
        effort = config.get("effort", "default")
        if not responses:
            packet["stream_options"] = {"include_usage": True}
        if effort != "default":
            if responses:
                packet["reasoning"] = {"effort": effort}
            elif model == DEEPSEEK_FLASH:
                packet["reasoning_effort"] = effort
    return endpoint, packet


async def request_text(endpoint, packet, config, transport=None, *, timeout=90, on_usage=None, retry=None, on_exchange=None,
                       observation_name="llm.text"):
    """Return complete public text, preserving Markdown and reporting usage before content validation."""
    with telemetry.observation(observation_name, "generation", packet, config["model"], provider=operations.provider_label(config["base"])):
        text = await _read_text(endpoint, packet, config, transport, timeout, on_usage, retry, on_exchange)
        telemetry.capture("output", text)
        return text


async def _read_text(endpoint, packet, config, transport, timeout, on_usage, retry, on_exchange):
    """Read one provider response and account for usage even when validation rejects the text."""
    responses = endpoint == "responses"
    if on_exchange:
        on_exchange("running", packet)
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        with retry.attempt() if retry else nullcontext():
            try:
                async with client.stream("POST", config["base"] + "/" + endpoint,
                                         headers={"Authorization": "Bearer " + config["key"]},
                                         json=packet) as response:
                    if not retry and response.status_code == 429:
                        operations.event("model.rate_limited", status=429, outcome="failed")
                    if retry:
                        await check_response(response)
                    else:
                        response.raise_for_status()
                    if "text/event-stream" in response.headers.get("content-type", ""):
                        data = await consume_provider_stream(response, responses, lambda delta: None)
                    else:
                        data = json.loads(await response.aread())
            except httpx.TransportError as error:
                if retry:
                    raise TransientFailure("无法连接模型服务。") from error
                raise
    if not isinstance(data, dict):
        raise ValueError("模型响应格式无效。")
    if on_exchange:
        on_exchange("received", data)
    telemetry.record_tokens(data.get("usage") or {})
    if on_usage:
        on_usage(data.get("usage") or {})
    if responses:
        if data.get("status") in ("failed", "incomplete"):
            check_finish_reason((data.get("incomplete_details") or {}).get("reason"))
            raise IncompleteModelOutput("模型输出未完成。")
        raw = "".join(part.get("text", "") for item in data.get("output", []) if item.get("type") == "message"
                      for part in item.get("content", []) if part.get("type") == "output_text")
    else:
        choice = data["choices"][0]
        check_finish_reason(choice.get("finish_reason"))
        raw = choice["message"]["content"]
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("模型没有返回可显示的正文。")
    return raw


@telemetry.measured("llm.structured")
async def request_json(messages, config, transport=None, *, max_tokens, timeout=90, on_usage=None, retry=None, on_exchange=None):
    """Read tool-free JSON, optionally checking the chat breaker without retrying auxiliary work."""
    endpoint, packet = text_packet(messages, config, max_tokens)
    raw = await request_text(endpoint, packet, config, transport, timeout=timeout, on_usage=on_usage,
                             retry=retry, on_exchange=on_exchange)
    raw = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw, flags=re.I)
    decoded = json.loads(raw)
    if on_exchange:
        on_exchange("done", {})
    return decoded
