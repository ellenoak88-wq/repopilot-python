"""Exercise v2 context selection, citation provenance and durable replay with deterministic providers."""
import json
from contextlib import closing
from typing import Any

import httpx
import pytest

from conftest import DEMO, investigation_calls, provider_reply
from test_postgres import pg  # Optional isolated PostgreSQL schema fixture.
from repopilot.legacy_agent import ask_agent
from repopilot.chat_history import ChatHistory
from repopilot.context_budget import compact_request, packed, policy, request_size
from repopilot.investigation import Investigation
from repopilot.store import Store


CFG = {"base": "https://fixture.test/v1", "model": "gpt-4.1-mini", "key": "fixture"}


def test_provider_profile_clamps_input_and_output(monkeypatch):
    assert policy(CFG)["input"] == 98304
    monkeypatch.setenv("REPOPILOT_MODEL_LIMITS", packed({CFG["base"]: {CFG["model"]: {
        "inputCap": 131072, "window": 131072, "maxOutput": 12000}}}))
    assert policy({**CFG, "effort": "high"}) == {
        "window": 131072, "input": 118048, "output": 12000, "trigger": 85, "target": 50, "evidence": 65}


@pytest.mark.parametrize("key", ["messages", "input"])
def test_compaction_preserves_latest_exchange_and_deduplicates_evidence(key):
    source = dict(id="S1", path="a.py", start=1, end=2, text="previous_line\nshared_line")
    recent = dict(id="S2", path="a.py", start=2, end=3, text="shared_line\nlatest_line")
    tail = ([{"role": "assistant", "tool_calls": [{"id": "a"}]}, {"role": "tool", "tool_call_id": "a", "content": packed(recent)}]
            if key == "messages" else [{"type": "reasoning", "encrypted_content": "opaque"},
                  {"type": "function_call", "call_id": "a"}, {"type": "function_call_output", "call_id": "a", "output": packed(recent)}])
    history = [{"role": "user", "content": "会话轮次 " + "old " * 500} for _ in range(10)]
    body = {key: [{"role": "system", "content": "rules"}, *history, {"role": "user", "content": "current"}, *tail]}
    limits = {**policy(CFG), "input": 4096}
    items, shown, _ = compact_request(body, key, "current", len(body[key])-len(tail), {}, [source, recent], "summary", limits)
    assert shown == {"S1": [1]}
    assert items[-len(tail):] == tail
    assert packed(items).count("shared_line") == 1 and "previous_line" in packed(items)
    assert request_size({key: items}, key) <= limits["input"] * .5


def test_active_evidence_can_exceed_default_target_within_exception():
    limits = {**policy(CFG), "input": 4096}
    body = {"messages": [{"role": "system", "content": "rules"}, {"role": "user", "content": "current"}]}
    source = dict(id="S1", path="file", start=1, end=1, text="z" * 6600)
    items, _, _ = compact_request(body, "messages", "current", 2, {}, [source], "", limits)
    size = request_size({"messages": items}, "messages")
    assert 2048 < size <= 4096 * .65
    assert "z" * 6600 in packed(items)


def test_oversized_read_shows_only_complete_lines_and_rejects_hidden_quotes():
    source = {"id": "S1", "path": "handler.py", "start": 1, "end": 100,
              "text": "\n".join(f"line {i} " + "=" * 80 for i in range(1, 101))}
    body = {"messages": [{"role": "system", "content": "rules"}, {"role": "user", "content": "q"},
                         {"role": "assistant", "tool_calls": [{"id": "r"}]},
                         {"role": "tool", "tool_call_id": "r", "content": packed(source)}]}
    items, shown, narrow = compact_request(body, "messages", "q", 2, {}, [source], "", {**policy(CFG), "input": 4096})
    assert narrow and 0 < len(shown["S1"]) < 100 and "nextStart" in packed(items)
    assert request_size({"messages": items}, "messages") <= 4096 * .65
    inquiry = Investigation([], None, None)
    inquiry.opened = {"S1": source}
    inquiry.visible_lines = {}
    inquiry.note_visible("S1", shown["S1"])
    assert inquiry.resolve_proof({"source": "S1", "startLine": 1, "endLine": 1}, 1)["path"] == "handler.py"
    with pytest.raises(ValueError):
        inquiry.resolve_proof({"source": "S1", "startLine": 100, "endLine": 100}, 1)


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_history_paging_scope_and_archive_transaction(backend, request):
    if backend == "postgres":
        request.getfixturevalue("pg")
    with closing(Store(None if backend == "postgres" else ":memory:")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])["id"]
        session = store.default_session(repo)["id"]
        other = store.create_session(repo, "other")["id"]
        secret = store.add_chat(repo, {"question": "secret", "answer": "other session"}, other)["id"]
        hidden = store.add_chat(repo, {"question": "secret", "memoriesUsed": [1]}, session)["id"]
        old = store.add_chat(repo, {"question": "first", "answer": "字" * 3000 + "third option",
                                    "repoSha": "old"}, session)["id"]
        end = store.add_chat(repo, {"question": "correction", "answer": "recent"}, session)["id"]
        view = ChatHistory(store, repo, session, end)
        future = store.add_chat(repo, {"question": "future", "answer": "secret"}, session)["id"]
        assert view.search({"query": "third option"})[0]["id"] == old
        for tid in (secret, hidden, future):
            with pytest.raises(ValueError):
                view.read({"turn_id": tid})
        first = view.read({"turn_id": old})
        assert isinstance(first["text"], str)
        assert first["nextCursor"] == len(first["text"])
        assert view.read({"turn_id": old, "cursor": 3000})["text"] == "third option"
        recent = view.recent(100)
        previous, archive = view.archive(recent, {**policy(CFG), "input": 4096})
        assert archive and archive["end"] == old and not previous["summary"]
        store.add_chat(repo, {"question": "next", "answer": "ok",
                              "historyCompaction": {"start": 0, "end": old, "summary": "decision"}}, session)
        assert view.archive(recent, policy(CFG)) == ({"end": old, "summary": "decision"}, None)
        store.delete_session(repo, session)
        assert not store.db.execute("SELECT 1 FROM session_compactions").fetchone()


class Journal:
    """Simulate a fresh worker replaying only committed results in the original order."""
    def __init__(self, saved):
        self.saved = saved
        self.pos = 0
        self.retry_history = []

    async def step(self, name, operation):
        pos = self.pos
        self.pos += 1
        if pos < len(self.saved):
            expected, value = self.saved[pos]
            assert expected == name
            return json.loads(value), True
        result = await operation()
        self.saved.append((name, packed(result)))
        return result, False


@pytest.mark.parametrize("large", [False, True])
async def test_agent_pressure_and_replay_with_valid_citations(large, monkeypatch):
    # A freshly executed last round may take a different time from the failed owner's round.
    monkeypatch.setattr("repopilot.legacy_agent.perf_counter", lambda: 1.0)
    requests = []
    calls = iter(investigation_calls("a.py", "marker = 1", "found"))
    def provider(req):
        requests.append(json.loads(req.content))
        if "tools" not in requests[-1]:
            return httpx.Response(503)
        return provider_reply(next(calls))
    events = []
    config = {**policy(CFG), "input": 8192}
    kwargs: dict[str, Any] = dict(repo={"id": "demo", "sha": "sha", "demo": True}, files=[{"path": "a.py", "content": "marker = 1"}],
                  question="current", config=CFG, context_policy=config,
                  history=[{"id": 1, "answer": "old " * (5000 if large else 2)}], transport=httpx.MockTransport(provider))
    ledger = []
    worker = Journal(events)
    monkeypatch.setattr(worker, "observe", lambda event, parts: ledger.append(json.loads(packed([event,parts]))), raising=False)
    result = await ask_agent(**kwargs, progress=worker)
    captured = next(parts for event, parts in ledger if event["stepId"]=="model:1" and event["status"]=="running")
    actual = next(packet["messages"] for packet in requests if "tools" in packet)
    assert [p["value"] for p in captured if p["tab"]=="input"] == actual
    assert any(event["stepId"]=="compact:1" for event,_ in ledger) is large
    assert "[S1]" in result["answer"] and result["investigationRecord"]["facts"][0]["evidence"][0]["quoteStart"] == 1
    assert sum("tools" not in body for body in requests) == int(large) + 1
    assert result["contextRounds"][0]["compacted"] is large
    assert all(request_size(r, "messages") <= 8192 for r in requests if "tools" in r)
    sent = len(requests)
    replay = await ask_agent(**kwargs, progress=Journal(events))
    assert replay == result and len(requests) == sent
    if large:
        # The new worker has the final prompt decision but not the final provider response.
        index = next(i for i, (name, _) in enumerate(events) if name == "context:2")
        calls = iter(investigation_calls("a.py", "marker = 1", "found")[-1:])
        recovered = await ask_agent(**kwargs, progress=Journal(events[:index + 1]))
        assert recovered == result and len(requests) == sent + 2


async def test_history_only_answer_attributes_dialogue_and_skips_source_search():
    with closing(Store(":memory:")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        session = store.default_session(repo["id"])["id"]
        tid = store.add_chat(repo["id"], {"question": "options", "answer": "三、暂缓引入队列 [S1]"}, session)["id"]
        def provider(req):
            body = json.loads(req.content)
            assert {"search_history", "read_history", "plan_search"} == {t["function"]["name"] for t in body["tools"]}
            return provider_reply(("read_history", {"turn_id": tid, "answer_quote": "暂缓引入队列 [S1]"}))
        result = await ask_agent(repo=repo, files=[], question="上次第三项是什么？", config=CFG, context_policy=policy(CFG),
                                 history_view=ChatHistory(store, repo["id"], session, tid), transport=httpx.MockTransport(provider))
        assert "对话" in result["answer"] and "暂缓引入队列" in result["answer"]
        assert "[S1]" not in result["answer"] and not result["sources"]


async def test_long_source_investigation_limits_summary_calls_and_reports_real_read_ranges():
    files = [{"path": f"mod{i}.py", "content": "\n".join(
        f"marker_{i}_{j} = " + "+" * 80 for j in range(80))} for i in range(8)]
    calls = iter([("plan_search", {"facts": [{"fact": "实现入口", "terms": ["marker_0_0"]}]})]
                 + [("read_file", {"fact": 1, "path": f["path"], "start": 1, "end": 80}) for f in files]
                 + [("review_facts", {"findings": [{"fact": 1, "finding": "已读到实现。", "evidence": [
                     {"source": "S8","startLine": 1, "endLine": 1}]}]})])
    summaries = []
    def provider(req):
        body = json.loads(req.content)
        if "tools" in body:
            assert request_size(body, "messages") < 8192
            call = next(calls, None)
            assert call, [str(item.get("content"))[:240] for item in body["messages"][-3:]]
            return provider_reply(call)
        if "调查材料" in body["messages"][-1]["content"]:
            return httpx.Response(200, json={"choices": [{"message": {"content": "入口含 marker_7_0 [S9]"}}]})
        summaries.append(body)
        value = {k: "保留调查目标" for k in ("goal", "constraints", "decisions", "facts", "openQuestions", "corrections")}
        return httpx.Response(200, json={"choices": [{"message": {"content": packed(value)}}]})
    result = await ask_agent(repo={"id": "demo", "sha": "v1", "demo": True}, files=files, config=CFG,
                             question="请逐个核对入口", context_policy={**policy(CFG), "input": 8192},
                             transport=httpx.MockTransport(provider))
    assert len(summaries) == 2 and "marker_7_0" in result["answer"]
    assert any(r.get("method") == "local" for r in result["contextRounds"])
    assert any(s["end"] == 20 for s in result["sources"])
    for source in result["sources"]:
        assert len(source["text"].splitlines()) == source["end"] - source["start"] + 1
