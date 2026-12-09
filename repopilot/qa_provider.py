"""Adapt one observable tool exchange to the configured model protocol."""

import asyncio
from time import perf_counter

import httpx

from . import telemetry
from .model_resilience import TransientFailure, check_response, classify_provider_error
from .models import DEEPSEEK_FLASH
from .stream import check_finish_reason, consume_provider_stream


async def request_exchange(client, config, endpoint, body):
    """Return a complete provider response; disconnections after streaming begins must not replay partial output."""
    started = perf_counter()
    streaming = False
    with telemetry.operation("llm.round"):
        try:
            async with asyncio.timeout(120):
                async with client.stream(
                    "POST",
                    config["base"].rstrip("/") + "/" + endpoint,
                    json=body,
                    headers={"Authorization": "Bearer " + config["key"]},
                ) as response:
                    await check_response(response)
                    streaming = "text/event-stream" in response.headers.get("content-type", "")
                    if streaming:
                        data = await consume_provider_stream(
                            response,
                            endpoint == "responses",
                            lambda _: None,
                            capture_reasoning=config["model"] == DEEPSEEK_FLASH,
                        )
                    else:
                        await response.aread()
                        data = response.json()
        except (TimeoutError, httpx.HTTPError) as exc:
            failure = TransientFailure("模型连接中断或请求超时，请稍后重试。")
            failure.stream_started = streaming
            raise failure from exc
        if data.get("error") or data.get("status") == "failed":
            classify_provider_error(data.get("error"))
            raise ValueError("模型响应失败")
        if data.get("status") == "incomplete":
            raise ValueError("模型输出未完成")
        telemetry.record_tokens(data.get("usage") or {})
    return {"response": data, "elapsedMs": round((perf_counter() - started) * 1000)}


def unpack(data, responses):
    """Keep protocol-required continuation items private and return only public text and callable arguments."""
    if responses:
        output = data.get("output") or []
        calls = [
            (o["call_id"], o["name"], o["arguments"]) for o in output if o.get("type") == "function_call"
        ]
        text = "\n".join(
            c.get("text") or c.get("refusal") or ""
            for o in output
            if o.get("type") == "message"
            for c in o.get("content", [])
        )
        return text, calls, output
    choice = (data.get("choices") or [{}])[0]
    check_finish_reason(choice.get("finish_reason"))
    msg = choice.get("message") or {}
    calls = [
        (c["id"], c["function"]["name"], c["function"]["arguments"]) for c in msg.get("tool_calls") or []
    ]
    continuation = {**msg, "role": "assistant"}
    if not calls:
        continuation.pop("tool_calls", None)
    return msg.get("content") or "", calls, [continuation]
