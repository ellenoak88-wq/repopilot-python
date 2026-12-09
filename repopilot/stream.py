"""Incremental UTF-8 SSE parsing and OpenAI-compatible stream assembly."""
import codecs
import json
from typing import Any

from .model_resilience import InterruptedStream, classify_provider_error

MAX_EVENT = 2_000_000


class IncompleteModelOutput(ValueError):
    """The provider explicitly stopped generation before delivering a complete result."""


class ModelOutputLimit(IncompleteModelOutput):
    """The provider explicitly exhausted the output budget."""


def check_finish_reason(reason):
    """Reject truncated or filtered completions before consumers parse partial output."""
    if reason in ("length", "max_output_tokens"):
        raise ModelOutputLimit("模型输出达到长度上限。")
    if reason == "content_filter":
        raise IncompleteModelOutput("模型服务过滤了本次输出。")


async def read_sse(chunks):
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    buffer, lines, event_size = "", [], 0
    async for chunk in chunks:
        buffer += decoder.decode(chunk)
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            line = line.removesuffix("\r")
            event_size += len(line)
            if event_size > MAX_EVENT:
                raise ValueError("模型流式事件过大。")
            if not line:
                if lines:
                    yield "\n".join(lines)
                lines, event_size = [], 0
            elif line.startswith("data:"):
                lines.append(line[5:].removeprefix(" "))
        if len(buffer) + event_size > MAX_EVENT:
            raise ValueError("模型流式事件过大。")
    decoder.decode(b"", final=True)
    # A partial event at EOF must not be treated as a completed answer.


async def consume_provider_stream(response, responses_api, on_delta, *, capture_reasoning=False) -> dict[str, Any]:
    """Assemble completed provider messages, omitting tool_calls on a text-only chat response."""
    text, calls, completed, final_response = "", {}, False, None
    usage = {}
    reasoning = []
    async for event in read_sse(response.aiter_bytes()):
        if event == "[DONE]":
            break
        data = json.loads(event)
        if data.get("error") or data.get("type") in ("error", "response.failed"):
            detail = data.get("error") or (data.get("response") or {}).get("error") or data
            classify_provider_error(detail, streamed=True)
            raise ValueError("模型流式响应失败，请重试或更换模型。")
        if responses_api:
            if data.get("type") in ("response.output_text.delta", "response.refusal.delta"):
                on_delta(data.get("delta", ""))
            if data.get("type") == "response.incomplete":
                check_finish_reason(((data.get("response") or {}).get("incomplete_details") or {}).get("reason"))
                raise IncompleteModelOutput("模型输出未完成，请降低思考强度或缩小问题。")
            if data.get("type") == "response.completed":
                final_response, completed = data.get("response"), True
        else:
            if isinstance(data.get("usage"), dict):
                usage = data["usage"]
            choice = (data.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            if delta.get("content"):
                text += delta["content"]
                on_delta(delta["content"])
            if capture_reasoning and isinstance(delta.get("reasoning_content"), str):
                reasoning.append(delta["reasoning_content"])
            for part in delta.get("tool_calls") or []:
                call = calls.setdefault(part["index"], {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if part.get("id"):
                    call["id"] = part["id"]
                for name in ("name", "arguments"):
                    call["function"][name] += part.get("function", {}).get(name, "")
            check_finish_reason(choice.get("finish_reason"))
            if choice.get("finish_reason"):
                completed = True
    if not completed:
        raise InterruptedStream("模型连接提前中断，部分回答未保存，请重试。")
    if responses_api:
        if not isinstance(final_response, dict) or not final_response:
            raise InterruptedStream("模型连接提前中断，部分回答未保存，请重试。")
        return final_response
    message: dict[str, Any] = {"content": text}
    if calls:
        message["tool_calls"] = list(calls.values())
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    return {"choices": [{"message": message}], **({"usage": usage} if usage else {})}
