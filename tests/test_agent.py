from conftest import investigation_transport, investigation_calls, provider_reply
import json

import httpx
import pytest

from repopilot.agent import ask_agent
from repopilot.answer_writer import writing_packet
from repopilot.models import MODEL_OPTIONS, select_model
from repopilot.stream import consume_provider_stream, read_sse

REPO = {"id": "test/repo", "demo": True, "sha": "test"}
FILES = [{"path": "README.md", "content": "# Install\nRun python -m app"}]


def test_model_validation():
    assert len([m for m in MODEL_OPTIONS if m["id"].endswith("-sol")]) == 4
    assert select_model("gpt-6.1-astra", "ultra")["effort"] == "ultra"
    with pytest.raises(ValueError):
        select_model("gpt-6-luna", "ultra")
    with pytest.raises(ValueError):
        select_model("bad model")


async def test_missing_key_reports_configuration_error():
    def blocked(_):
        raise AssertionError("Network called")
    with pytest.raises(ValueError, match="API Key"):
        await ask_agent(repo=REPO, files=FILES, question="安装",
                        config={"key": ""}, transport=httpx.MockTransport(blocked))


async def test_sse_split_utf8_crlf_and_multiple_data_lines():
    raw = ': ping\r\ndata: {"text":\r\ndata: "中文"}\r\n\r\n'.encode()
    async def chunks():
        for byte in raw:
            yield bytes([byte])
    result = [json.loads(event) async for event in read_sse(chunks())]
    assert result == [{"text": "中文"}]


def sse_response(events):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join("data: " + json.dumps(e) + "\n\n" for e in events).encode())


@pytest.mark.parametrize("text_reply", ["stream", "empty-array", "null"])
@pytest.mark.parametrize("after_read", [False, True])
async def test_text_only_reply_can_continue_search_or_submit(text_reply, after_read):
    """Replay ordinary text before planning or after reading through the actual next provider request."""
    plan, read, review = investigation_calls("README.md", "# Install", "安装说明")
    sequence = iter([plan, read, None, review] if after_read else [None, plan, read, review])
    checked = False

    def handler(request):
        nonlocal checked
        body = json.loads(request.content)
        previous = [m for m in body["messages"] if m.get("role") == "assistant" and m.get("content") == "已阅读"]
        if previous and not checked:
            assert "tool_calls" not in previous[-1]
            assert body["tool_choice"] == ({"type": "function", "function": {"name": "review_facts"}} if after_read else "auto")
            checked = True
        call = next(sequence)
        if call:
            return provider_reply(call)
        if text_reply == "stream":
            return sse_response([{"choices": [{"delta": {"content": "已阅读"}, "finish_reason": "stop"}]}])
        return httpx.Response(200, json={"choices": [{"message": {"content": "已阅读",
                                             "tool_calls": [] if text_reply == "empty-array" else None}}]})

    result = await ask_agent(repo=REPO, files=FILES, question="如何安装", on_event=lambda _: None,
                             config={"key": "test", "model": "deepseek-flash", "base": "https://fixture.invalid"},
                             transport=investigation_transport(handler))
    assert checked and "安装说明" in result["answer"]


@pytest.mark.parametrize("repair", [True, False])
async def test_followup_writer_keeps_format_and_repairs_missing_citations_once(repair):
    from repopilot.context_budget import policy
    config = {"model":"deepseek-flash","base":"https://test.invalid","key":"test"}
    calls = iter(investigation_calls("README.md", "# Install", "安装说明"))
    drafts = []
    def provider(request):
        packet = json.loads(request.content)
        if "tools" in packet:
            return provider_reply(next(calls))
        drafts.append(packet["messages"][-1]["content"])
        content = "修订 [S2]" if repair and len(drafts)>1 else "遗漏引文"
        return httpx.Response(200,json={"choices":[{"message":{"content":content},"finish_reason":"stop"}]})
    result = await ask_agent(repo=REPO, files=FILES, question="沿用刚才的格式，讲讲安装。",
                             history=[{"question":"需要引用，保留兼容性矩阵XYZ","answer":"## 安装步骤\n旧内容 [S99]"}],
                             config=config, context_policy=policy(config), transport=httpx.MockTransport(provider))
    assert len(drafts)==2 and "缺少来源编号" in drafts[1]
    assert all("兼容性矩阵XYZ" in d and "安装步骤" in d and "[S99]" not in d for d in drafts)
    assert result["evidenceSnapshot"]["citedIds"]==["S2"]
    assert ("修订" if repair else "安装说明") in result["answer"]


def test_current_question_overrides_prior_style():
    from repopilot.answer_writer import AnswerRequirements
    history = [{"question":"需要引用", "answer":"## 旧标题"}]
    assert not AnswerRequirements.from_dialogue("继续，省略引用", history).citations
    assert not AnswerRequirements.from_dialogue("另一个问题", history).context


def test_writing_material_keeps_each_operation_with_its_own_proof():
    facts = ["打包结果", "安装参数", "生产规模"]
    rows = [
        {"fact": 1, "finding": "生成归档", "evidence": [
            {"source": "S8", "path": "pkg/cmd/package.go", "startLine": 35, "endLine": 35, "quote": "chart archive"}]},
        {"fact": 2, "finding": "覆盖默认值", "evidence": [
            {"source": "S4", "path": "pkg/cmd/install.go", "startLine": 55, "endLine": 55, "quote": "helm install -f"}]},
        {"fact": 3, "finding": "内部工具错误", "evidence": []},
    ]
    _, packet = writing_packet("介绍项目", facts, rows, {"model": "deepseek-flash", "base": "https://test.invalid"}, 1024)
    material = packet["messages"][-1]["content"]
    assert material.index("生成归档") < material.index("[S8] pkg/cmd/package.go 第 35–35 行\nchart archive") < material.index("安装参数")
    assert material.index("覆盖默认值") < material.index("[S4] pkg/cmd/install.go 第 55–55 行\nhelm install -f") < material.index("未核实：生产规模")
    assert "内部工具错误" not in material


@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6.2-sol"])
@pytest.mark.parametrize("draft", ["### 先做什么\n\n运行程序。[S2]", "只写一段正文。", "编造的来源 [S1]"])
async def test_writer_uses_checked_excerpts_and_only_checks_referenced_ids(model, draft):
    """Both protocols accept free Markdown and reject citations outside the final proof set."""
    sequence = iter(investigation_calls("README.md", "# Install", "安装说明"))
    question = "给第一次接触项目的人解释如何安装"
    calls = []

    def provider(request):
        packet = json.loads(request.content)
        calls.append(packet)
        responses = model == "gpt-6.2-sol"
        if "tools" in packet:
            name, args = next(sequence)
            if responses:
                return httpx.Response(200, json={"output": [{"type": "function_call", "name": name,
                                      "call_id": name, "arguments": json.dumps(args)}]})
            return provider_reply((name, args))
        messages = packet["input" if responses else "messages"]
        assert len(messages) == 2 and question in messages[-1]["content"]
        assert "安装说明" in messages[-1]["content"] and "# Install" in messages[-1]["content"]
        assert "[S2] README.md 第 1–1 行\n# Install" in messages[-1]["content"]
        assert "Run python" not in messages[-1]["content"]
        if responses:
            return sse_response([{"type": "response.completed", "response": {"status": "completed",
                                 "output": [{"type": "message", "content": [{"type": "output_text", "text": draft}]}],
                                 "usage": {"input_tokens": 51, "output_tokens": 9}}}])
        return sse_response([{"choices": [{"delta": {"content": draft}, "finish_reason": "stop"}],
                              "usage": {"prompt_tokens": 51, "completion_tokens": 9}}])

    result = await ask_agent(repo=REPO, files=FILES, question=question,
                             config={"key": "test", "base": "https://fixture.invalid", "model": model},
                             transport=httpx.MockTransport(provider))
    count = 5 if "[S1]" in draft else 4
    assert len(calls) == result["usage"]["requests"] == count
    assert result["usage"]["output"] == 9 * (count - 3)
    if "[S1]" in draft:
        assert "安装说明" in result["answer"] and draft not in result["answer"]
        assert result["evidenceSnapshot"]["citedIds"] == ["S2"]
    else:
        assert result["answer"] == draft
        assert result["evidenceSnapshot"]["citedIds"] == (["S2"] if "[S2]" in draft else [])


@pytest.mark.parametrize("responses_api,events", [(True, [{"type": "response.output_text.delta", "delta": "partial"}]),
    (False, [{"choices": [{"delta": {"content": "partial"}}]}]),
    (True, [{"type": "response.incomplete"}])])
async def test_partial_stream_rejected(responses_api, events):
    with pytest.raises(ValueError):
        await consume_provider_stream(sse_response(events), responses_api, lambda _: None)


@pytest.mark.parametrize("model", ["gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.2-astra"])
async def test_responses_tool_round_preserves_reasoning_and_citations(model):
    requests, events = [], []
    reasoning = {"type": "reasoning", "id": "r1", "encrypted_content": "opaque", "summary": []}
    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert request.url.path == "/v1/responses"
        assert body["reasoning"] == {"effort": "high"}
        assert body["input"][0]["role"] == ("developer" if model.startswith("gpt-6.2") else "system")
        name, args = investigation_calls("README.md", "# Install", "安装说明")[len(requests)-1]
        if len(requests) > 1:
            assert reasoning in body["input"] and body["input"][-1]["type"] == "function_call_output"
        return sse_response([{"type": "response.completed", "response": {"status": "completed", "output": [reasoning,
            {"type": "function_call", "call_id": name, "name": name, "arguments": json.dumps(args)}]}}])
    result = await ask_agent(repo=REPO, files=FILES, question="如何安装", config={"key": "fake", "base": "https://provider.test/v1", "model": model, "effort": "high"}, on_event=events.append, transport=investigation_transport(handler))
    assert len(requests) == 3
    assert "安装说明" in result["answer"] and result["evidenceSnapshot"]["citedIds"] == ["S2"]
    assert any(e["type"] == "delta" for e in events)


async def test_chat_completions_tool_argument_fragments():
    result = await consume_provider_stream(sse_response([
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call", "function": {"name": "search_code", "arguments": '{"query":'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"start"}'}}]}, "finish_reason": "tool_calls"}]},
    ]), False, lambda _: None)
    call = result["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call" and json.loads(call["function"]["arguments"]) == {"query": "start"}


async def test_chat_completions_json_fallback():
    calls = iter(investigation_calls("README.md", "# Install", "启动说明"))
    def handler(request):
        assert request.url.path == "/v1/chat/completions"
        return provider_reply(next(calls))
    result = await ask_agent(repo=REPO, files=FILES, question="安装", config={"key": "fake", "base": "https://provider.test/v1", "model": "gpt-4.1-mini"}, transport=investigation_transport(handler))
    assert "启动说明" in result["answer"]



@pytest.mark.parametrize("dedicated", [False, True])
async def test_deepseek_flash_stream_replays_reasoning_for_tool_round(dedicated):
    events, requests = [], []
    base = {"key": "gateway-test-key", "base": "https://gateway.test/v1", "model": "gpt-5.4-mini"}
    if dedicated:
        base["deepseek_key"] = "deepseek-test-key"
    config = select_model("deepseek-flash", "high", base=base)

    def handler(request):
        assert request.url.host == ("api.deepseek.com" if dedicated else "gateway.test")
        assert request.headers["Authorization"] == ("Bearer deepseek-test-key" if dedicated else "Bearer gateway-test-key")
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        assert body["model"] == "deepseek-flash"
        assert body["reasoning_effort"] == "high"
        assert body["max_tokens"] == 16000
        assert "max_completion_tokens" not in body
        requests.append(body)
        name, args = investigation_calls("README.md", "# Install", "安装说明")[len(requests)-1]
        if len(requests) > 1:
            assert body["messages"][-2]["reasoning_content"] == "internal reasoning"
        return sse_response([{"choices": [{"delta": {"reasoning_content": "internal reasoning", "tool_calls": [
            {"index": 0, "id": name, "function": {"name": name, "arguments": json.dumps(args)}}]},
            "finish_reason": "tool_calls"}]}])

    result = await ask_agent(repo=REPO, files=FILES, question="安装",
                             config=config, on_event=events.append, transport=investigation_transport(handler))
    assert len(requests) == 3
    assert "安装说明" in result["answer"]
    assert result["evidenceSnapshot"]["citedIds"] == ["S2"]
    assert any(row["path"] == "README.md" for row in result["evidenceSnapshot"]["retrieved"])
    assert "internal reasoning" not in json.dumps([result, events])
