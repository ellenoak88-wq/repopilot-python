"""Verify durable tool drill-down, scoped usage, and streamed cache counters."""
import json
from contextlib import closing

import httpx

from conftest import DEMO
from repopilot.chat_runs import ChatRuns
from repopilot.execution_view import tool_preview, usage_snapshot
from repopilot.store import Store
from repopilot.stream import consume_provider_stream


async def test_stream_usage_after_final_choice():
    chunks = [{"choices": [{"delta": {}, "finish_reason": "stop"}]},
              {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 8,
                                        "prompt_tokens_details": {"cached_tokens": 60}}}]
    response = httpx.Response(200, text="".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n")
    result = await consume_provider_stream(response, False, lambda _: None)
    usage = usage_snapshot(result["usage"])
    assert (usage["input"], usage["output"], usage["cachedInput"], usage["cacheReportedInput"]) == (100, 8, 60, 100)
    assert usage_snapshot({"input_tokens": 100, "output_tokens": 8})["cacheReports"] == 0
    assert usage_snapshot({"prompt_tokens": 100, "completion_tokens": 1, "prompt_cache_hit_tokens": 0})["cacheReports"] == 1


def test_detail_survives_event_prune_and_totals_count_all_turns_once():
    with closing(Store(":memory:")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])["id"]
        session = store.default_session(repo)["id"]
        runs = ChatRuns(store)
        request = dict(mode="agent", question="q", repoSha="sha", indexVersion="v", model="model", effort="default")
        runs.start("run", repo, session, request)
        claim = runs.claim("run")
        assert claim
        epoch, _ = claim
        usage = usage_snapshot({"prompt_tokens": 5, "completion_tokens": 2})
        event = dict(type="usage", usage=usage, contextUsage={"used": 5})
        preview = tool_preview('{"api_key":"private-value"}', {"text": "a" * 15000})
        assert "private-value" not in preview["arguments"]["text"] and preview["result"]["truncated"]
        runs.checkpoint("run", epoch, 0, "tool", {}, [
            dict(type="tool-detail", round=1, callId="a", payload=preview), event])
        runs.retry_event("run", epoch, event)
        assert all(e["type"] != "tool-detail" for e in runs.events("run", 0))
        runs.fail("run", epoch, "interrupted")
        runs.prune(-1)
        assert runs.tool_detail("run", 1, "a") == preview
        assert runs.session_usage(repo, session)["lastTurn"] == {"usage": usage, "contextUsage": {"used": 5}}
        assert runs.session_usage(repo, session, "run")["lastTurn"] is None
        for _ in range(22):
            store.add_chat(repo, {"question": "q", "answer": "a", "usage": usage}, session)
        assert runs.session_usage(repo, session)["usage"]["input"] == 23 * 5
        assert runs.session_usage(repo, session, "run")["usage"]["input"] == 22 * 5
        assert runs.session_usage(repo, "other")["usage"]["input"] == 0
        later = usage_snapshot({"prompt_tokens": 20, "completion_tokens": 1})
        store.add_chat(repo, {"question": "q", "answer": "a", "usage": later,
                              "createdAt": "2099-01-01T00:00:00+00:00"}, session)
        assert runs.session_usage(repo, session)["lastTurn"] == {"usage": later, "contextUsage": None}
