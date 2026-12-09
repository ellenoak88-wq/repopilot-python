"""Regressions for the production conversation loop and the frozen evidence boundary."""

import json

import httpx
import pytest

from repopilot.agent import ask_agent
from repopilot.qa_evidence import Evidence
from repopilot.qa_tools import SnapshotTools


REPO = {"id": "demo/notes", "sha": "abc", "indexVersion": "v1"}
FILES = [{"path": "README.md", "content": "Notes\nCreate a note\nList all notes"}]


async def replay(turns, model="fixture", **kwargs):
    """Drive the real tool loop through either wire protocol and capture every outbound request."""
    packets = []

    def respond(request):
        payload = json.loads(request.content)
        packets.append(payload)
        turn = turns[len(packets) - 1]
        if "input" in payload:
            item = (
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": turn}]}
                if isinstance(turn, str)
                else {
                    "type": "function_call",
                    "name": turn[0],
                    "arguments": json.dumps(turn[1]),
                    "call_id": str(len(packets)),
                }
            )
            return httpx.Response(200, json={"output": [item]})
        message = (
            {"content": turn}
            if isinstance(turn, str)
            else {
                "tool_calls": [
                    {
                        "id": str(len(packets)),
                        "type": "function",
                        "function": {"name": turn[0], "arguments": json.dumps(turn[1])},
                    }
                ]
            }
        )
        return httpx.Response(200, json={"choices": [{"message": message}]})

    result = await ask_agent(
        repo=REPO,
        files=FILES,
        symbol_index={},
        question=kwargs.pop("question", "如何创建笔记？"),
        config={"base": "https://example.invalid", "key": "test", "model": model},
        transport=httpx.MockTransport(respond),
        **kwargs,
    )
    return result, packets


@pytest.mark.parametrize("model", ["fixture", "gpt-6.2-sol"])
async def test_bad_citation_repaired_in_same_context(model):
    result, packets = await replay(
        ["创建笔记 [S7]", ("read_file", {"path": "README.md"}), "创建笔记 [S1:2]"], model
    )
    last = json.dumps(packets[-1], ensure_ascii=False)
    assert "S7 未读" in last and "如何创建笔记" in last and "Create a note" in last
    assert result["answer"] == "创建笔记 [S2]"
    (proof,) = result["investigationRecord"]["facts"][0]["evidence"]
    assert (proof["source"], proof["readSource"], proof["startLine"], proof["quote"]) == (
        "S2",
        "S1",
        2,
        "Create a note",
    )
    assert result["evidenceSnapshot"]["citedIds"] == ["S2"]


async def test_followup_reuses_snapshot_and_original_headings():
    task = "按「业务场景」「使用方法」两个小节介绍项目。"
    prior = {
        "repoSha": "abc",
        "indexVersion": "v1",
        "taskQuestion": task,
        "sources": [{"id": "S8", "path": "README.md", "start": 2, "end": 2, "text": "Create a note"}],
    }
    result, packets = await replay(
        ["创建笔记 [S1]", "## 业务场景\n记笔记 [S1]\n## 使用方法\n创建一条笔记 [S1]"],
        prior_evidence=prior,
        question="看不懂，请重讲",
    )
    assert len(packets) == 2 and result["toolCalls"] == 0
    assert result["taskQuestion"] == task and "## 使用方法" in result["answer"]
    changed, _ = await replay(
        ["创建一条笔记 [S1]"], prior_evidence=prior, question="看不懂，只讲使用方法，不分节"
    )
    assert changed["answer"] == "创建一条笔记 [S1]"


async def test_repeated_invalid_citation_stops_without_publishing_draft():
    result, packets = await replay(["未核实的断言 [S9]"] * 2)
    assert len(packets) == 2 and "未核实的断言" not in result["answer"]
    assert result["investigationRecord"]["openQuestions"]


async def test_distinct_errors_allow_at_most_three_regenerations():
    result, packets = await replay([f"未知引用 [S{n}]" for n in range(90, 94)])
    assert len(packets) == 4 and not result["evidenceSnapshot"]["citedIds"]


async def test_recovery_replays_checkpoints_without_reissuing_model_calls():
    saved = {}

    class Progress:
        async def step(self, name, operation):
            if name in saved:
                return json.loads(saved[name]), True
            value = await operation()
            saved[name] = json.dumps(value)
            return value, False

    original, requests = await replay(
        [("read_file", {"path": "README.md"}), "笔记 [S1:2]"], progress=Progress()
    )
    restored, repeated = await replay([], progress=Progress())
    assert len(requests) == 2 and repeated == []
    assert (
        original["evidenceSnapshot"] == restored["evidenceSnapshot"]
        and restored["answer"] == original["answer"]
    )


async def test_conversational_answer_needs_no_repository_read():
    result, _ = await replay(
        [("finish_answer", {"answer": "不客气。", "kind": "conversation"})], question="谢谢"
    )
    assert result["answer"] == "不客气。" and not result["sources"]


def test_visibility_and_previous_snapshot_guard():
    ledger = Evidence(REPO)
    source = ledger.register({"path": "README.md", "start": 1, "end": 3, "text": FILES[0]["content"]})
    ledger.mark(source["id"], 1, 1)
    with pytest.raises(ValueError, match="未全部展示"):
        ledger.validate("[S1:1-2]")
    files = {"README.md": FILES[0]["content"]}
    for sha, version, text in [
        ("stale", "v1", source["text"]),
        ("abc", "old", source["text"]),
        ("abc", "v1", "changed"),
    ]:
        assert not ledger.reuse(
            {"repoSha": sha, "indexVersion": version, "sources": [{**source, "text": text}]}, files, 2000
        )


async def test_tool_availability_follows_indexes():
    async def docs(query):
        return [{"path": "README.md", "start": 2, "end": 2, "text": query}]

    empty = SnapshotTools(FILES, {}, docs, [], None)
    assert set(empty.registry) == {"list_files", "search_lines", "read_file"}
    with pytest.raises(ValueError, match="不可用"):
        await empty.call("search_docs_semantic", {"query": "notes"})
    ready = SnapshotTools(FILES, {}, docs, ["markdown"], None)
    assert (await ready.call("search_docs_semantic", {"query": "notes"}))["items"][0]["path"] == "README.md"
    symbols = SnapshotTools(
        [{"path": "example.py", "content": "def make_note(): pass"}],
        {"example.py": [(1, 1, "make_note")]},
        None,
        (),
        None,
    )
    (hit,) = (await symbols.call("find_definition", {"name": "make_note"}))["items"]
    assert (hit["path"], hit["start"], hit["end"]) == ("example.py", 1, 1)
