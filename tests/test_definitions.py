import json

import httpx
import pytest

from repopilot.agent import ask_agent
from repopilot.definitions import already_visible, called_definition


def excerpt(path, text, start):
    return dict(path=path, start=start, end=start + text.count("\n"), text=text)


@pytest.mark.parametrize(("path", "body", "call", "definition"), [
    ("t.go", "package t\nfunc run() { helper() }\nfunc helper() {}", 2, 3),
    ("t.py", "def run():\n    helper()\ndef helper():\n    pass", 2, 3),
    ("t.ts", "export function run() { helper(); }\nfunction helper() {}", 1, 2),
])
def test_resolves_calls_visible_in_source(path, body, call, definition):
    anchor = excerpt(path, body.splitlines()[call - 1], call)
    result = called_definition(body, anchor, "helper")
    assert result is not None
    assert result["start"] == definition
    assert result["text"] == "\n".join(body.splitlines()[definition - 1:])
    assert not already_visible(result, [anchor])
    assert already_visible(result, [excerpt(path, body, 1)])
    assert not called_definition(body, {**anchor, "text": anchor["text"].split("helper")[0]}, "helper")


@pytest.mark.parametrize("line", ["// helper()", 'var log = "helper()"', "func run(){ other.helper() }",
                                   "func run(helper func()){ helper() }", "func helper() {}"])
def test_go_rejects_non_calls_or_shadowed_names(line):
    body = "package t\n" + line + "\nfunc helper() {}"
    assert called_definition(body, excerpt("a.go", line, 2), "helper") is None


@pytest.mark.parametrize("valid", [True, False])
async def test_anchored_tool_budget_citations_and_fallback(valid):
    call = "func run() { one(); two() }"
    body = "package api\n" + call + "\nfunc one() {}\nfunc two() {}"
    anchor = excerpt("a.go", call, 2)
    helpers = [excerpt("a.go", line, n) for n, line in enumerate(body.splitlines()[2:], 3)]
    chunks = [anchor, *helpers, *(excerpt(f"d{i}.md", "original", 1) for i in range(9)),
              excerpt("fallback.md", "alternate", 1)]
    async def initial(query, limit):
        return {"actual": "bm25", "items": [anchor]}

    def provider(request):
        conversation = json.loads(request.content)["messages"]
        if conversation[-1]["role"] != "tool":
            args = dict(source_id="S1" if valid else "S999", symbol=["one", "two"], query="alternate")
            message = {"tool_calls": [dict(id="t", type="function", function=dict(name="search_code", arguments=json.dumps(args)))]}
        else:
            results = json.loads(conversation[-1]["content"])
            if valid:
                assert len(results) == 8
                assert [s["text"] for s in results[:2]] == [h["text"] for h in helpers]
                assert [s["text"] for s in results[2:]] == ["original"] * 6
            else:
                assert [s["path"] for s in results] == ["fallback.md"]
            message = {"content": "Evidence [S2]"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    result = await ask_agent(repo=dict(id="toy", sha="1", demo=True), files=[dict(path="a.go", content=body)],
                             chunks=chunks, question="original", retriever=initial, transport=httpx.MockTransport(provider),
                             config=dict(key="test", base="https://model.test", model="gpt-4.1-mini"))
    step = next(s for s in result["trace"] if s["label"] == "补充检索")
    assert step["resolved"] is valid
    assert step["definitionIds"] == (["S2", "S3"] if valid else [])
