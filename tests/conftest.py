import json
from contextlib import asynccontextmanager
from uuid import uuid4
from pathlib import Path

import httpx
import pytest


DEMO = json.loads(Path(__file__).with_name("demo.json").read_text(encoding="utf8"))


@pytest.fixture(autouse=True)
def isolate_model_credentials(monkeypatch):
    # Unit tests supply their own mock provider when exercising authenticated calls.
    monkeypatch.setenv("LANGFUSE_BASE_URL", "")
    for name in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def offline_agent():
    async def agent(**kwargs):
        path = kwargs["files"][0]["path"]
        return {"answer": "测试回答 [S1]", "sources": [{"id": "S1", "path": path, "text": "测试"}], "trace": []}

    return agent


@asynccontextmanager
async def running_client(*, transport, base_url):
    """Drive the ASGI lifespan so submitted chat tasks have a running dispatcher."""
    app = transport.app
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        yield client


async def run_chat(client, payload, *, stream=False):
    """Submit through the web API and collect the run's terminal event for assertions."""
    start = await client.post("/api/chat/runs", json={"runId": str(uuid4()), **payload})
    if not start.is_success:
        return start
    run = start.json()
    response = await client.get("/api/chat/run/events", params={
        "repo": run["repo"], "session": run["sessionId"], "run": run["id"]})
    if stream:
        return response
    frames = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    last = json.loads(frames[-1])
    assert last["type"] == "done", last
    return httpx.Response(200, json=last["result"], request=start.request)


def investigation_calls(path, quote, finding):
    """Return three provider tool calls that prove a finding from one real fixture line."""
    return [
        ("plan_search", {"facts": [{"fact": "查阅说明", "terms": [quote[:40]]}]}),
        ("read_file", {"fact": 1, "path": path, "start": 1}),
        ("review_facts", {"findings": [{"fact": 1, "finding": finding,
                                       "evidence": [{"source": "S1", "startLine": 1, "endLine": 1}]}]}),
    ]


def provider_reply(call):
    """Build a non-streamed Chat Completions tool response."""
    name, args = call
    return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{
        "id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}}]})


def investigation_transport(handler):
    """Exercise investigation-only scripts with an unavailable writer and the real checked-answer fallback."""
    from repopilot.answer_writer import INSTRUCTIONS

    def dispatch(request):
        body = json.loads(request.content)
        messages = body.get("messages", body.get("input", []))
        if messages and messages[0].get("content") == INSTRUCTIONS:
            return httpx.Response(422)
        return handler(request)
    return httpx.MockTransport(dispatch)

def checklist_proof(ref, line=None):
    """Select one absolute excerpt line using the model's checklist wire format."""
    line = ref["start"] if line is None else line
    return {"source": ref["id"], "startLine": line, "endLine": line}


def checklist_intro(packet):
    """Build the introduction citations when the modeled request includes its sources."""
    return [checklist_proof(ref) for ref in packet.get("introductionSources", [])[:1]]
