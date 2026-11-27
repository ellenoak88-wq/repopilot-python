import json
from pathlib import Path

import httpx
import pytest

from repopilot.agent import ask_agent

DEMO = json.loads(Path(__file__).with_name("demo.json").read_text(encoding="utf8"))


@pytest.fixture(autouse=True)
def isolate_model_credentials(monkeypatch):
    # Unit tests supply their own mock provider when exercising authenticated calls.
    for name in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def offline_agent():
    def provider(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "测试回答 [S1]"}}]})

    async def agent(**kwargs):
        kwargs["config"] = {"key": "fixture", "model": "gpt-4.1-mini", "base": "https://model.test"}
        return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))

    return agent

