import json

import httpx

from eval.compare_fusion import candidate_pools
from repopilot.agent import ask_agent
from repopilot.hybrid import chunk_key, fuse


def test_weighted_start_matches_frozen_fusion():
    chunks = [dict(path=f"{i}.go", start=1, end=1) for i in range(200)]
    lexical, dense = chunks[:150], chunks[50:][::-1]
    frozen = candidate_pools(lexical, dense)["weighted"][:50]
    actual = fuse(lexical, dense, 50, priority="vector", priority_weight=2)
    assert list(map(chunk_key, actual)) == list(map(chunk_key, frozen))


async def test_agent_separates_initial_retrieval_and_soft_gap_search():
    calls = []

    def result(path):
        return {
            "items": [dict(path=path, start=1, end=1, text="proof")],
            "actual": "bm25",
            "warning": "",
        }

    async def initial(query, limit):
        calls.append(("initial", query, limit))
        return result("main.go")

    async def gap(query, kind):
        calls.append(("gap", query, kind))
        return result("main_test.go")

    def provider(request):
        if len(calls) == 1:
            message = {
                "tool_calls": [
                    {
                        "id": "s1",
                        "function": {
                            "name": "search_code",
                            "arguments": json.dumps(
                                {"query": "boundary", "kind": "tests"}
                            ),
                        },
                    }
                ]
            }
        else:
            message = {"content": "Evidence [S2]"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    answer = await ask_agent(
        repo={"id": "a/b", "demo": True, "sha": "1"},
        files=[],
        chunks=[],
        question="boundary check",
        retriever=initial,
        gap_retriever=gap,
        config={
            "key": "fixture",
            "base": "https://model.test",
            "model": "gpt-4.1-mini",
        },
        transport=httpx.MockTransport(provider),
    )
    assert calls == [("initial", "boundary check", 5), ("gap", "boundary", "tests")]
    assert answer["sources"][-1]["path"] == "main_test.go"
    assert any("软优先" in event["detail"] for event in answer["trace"])


def test_live_soft_candidates_match_frozen_reference():
    from eval.gap_fixes import soft_search as reference
    from repopilot.gap_retrieval import KINDS, soft_search

    paths = [f"src/entry{i}.go" for i in range(12)] + [
        "cli/main_test.go",
        "local/package.json",
        "docs/README.md",
        "app/entry.py",
    ]
    chunks = [
        dict(path=path, start=1, end=1, text="entry " * (i + 1))
        for i, path in enumerate(paths)
    ]
    for kind in KINDS:
        assert soft_search(chunks, "entry package.json", kind) == reference(
            chunks, "entry package.json", kind
        )
