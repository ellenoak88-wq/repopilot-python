import json

import httpx
import pytest

from repopilot.checklist import ChecklistConflict, ChecklistService, build_tasks
from conftest import DEMO
from repopilot.server import create_app
from repopilot.store import Store


@pytest.fixture
def state(tmp_path):
    store = Store(tmp_path / "checklist.db")
    repo = store.save_repository(DEMO["meta"], DEMO["files"])
    service = ChecklistService(store)
    yield store, repo, service
    store.close()


def test_tasks_have_real_evidence_and_stable_ids():
    tasks, gaps = build_tasks(DEMO["files"])
    assert not gaps
    assert {t["stage"] for t in tasks} == {"understand", "setup", "code", "test", "contribute"}
    assert [t["id"] for t in tasks] == [t["id"] for t in build_tasks(list(reversed(DEMO["files"])))[0]]
    content = {f["path"]: f["content"] for f in DEMO["files"]}
    for task in tasks:
        source = task["source"]
        lines = content[source["path"]].split("\n")
        assert 1 <= source["start"] <= source["end"] <= len(lines)
        assert source["text"] == "\n".join(lines[source["start"] - 1:source["end"]])[:2400]
        assert task["completed"] is False and task["note"] == ""


def test_marketplace_tasks_follow_manifest_and_ci_instead_of_catalog_keywords():
    files = {
        "README.md": "# Plugins\n\n| Plugin | Quick install, test and pull request tools |",
        ".cursor-plugin/marketplace.json": '{"plugins":[{"source":"./sample"}]}',
        "sample/.cursor-plugin/plugin.json": '{"name":"sample"}',
        "sample/README.md": "# Sample\n\n## Installation\n/add-plugin sample",
        ".github/workflows/check.yml": "on:\n  pull_request:\njobs:\n  check:\n    steps:\n      - run: node validate.mjs",
        "unrelated/cli/index.ts": "export const name = 'cli';",
    }
    tasks, gaps = build_tasks([{"path": p, "content": c} for p, c in files.items()])
    assert not gaps
    sources = {t["stage"]: t["source"] for t in tasks}
    assert "/add-plugin sample" in sources["setup"]["text"]
    assert sources["code"]["path"] == "sample/.cursor-plugin/plugin.json"
    assert "run: node validate" in sources["test"]["text"]
    assert sources["contribute"]["start"] == 2
    _, missing = build_tasks([{"path": "README.md", "content": files["README.md"]}])
    assert {"setup", "test", "contribute"} <= {g["stage"] for g in missing}


def test_missing_evidence_is_marked_without_invented_commands():
    tasks, gaps = build_tasks([{"path": "random.py", "content": "print('hello')"}])
    assert len(tasks) == 1 and tasks[0]["stage"] == "code"
    assert {gap["stage"] for gap in gaps} == {"understand", "setup", "test", "contribute"}
    assert not any("pip install" in t["description"] for t in tasks)


@pytest.mark.parametrize("bad_reply", ["missing_task", "invalid_json"])
async def test_model_checklist_repairs_one_invalid_reply(state, bad_reply):
    _, repo, service = state
    calls = []

    def provider(request):
        messages = json.loads(request.content)["messages"]
        tasks = json.loads(messages[1]["content"])["tasks"]
        keys = [task["id"] for task in tasks]
        descriptions = {key: {"summary": "核对项目入口。", "detail": "按引用位置检查实现。"} for key in keys}
        calls.append(keys)
        if len(calls) == 1:
            descriptions.pop(keys[-1])
        reply = json.dumps({"introduction": "先阅读项目说明。", "descriptions": descriptions})
        if bad_reply == "invalid_json" and len(calls) == 1:
            reply = "invalid JSON"
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}, "finish_reason": "stop"}]})

    config = {"model": "deepseek-flash", "base": "https://model.test", "key": "fixture"}
    result = await service.generate_model(repo, None, 0, config, transport=httpx.MockTransport(provider))
    assert calls[:2] == [["T1", "T2", "T3"]] * 2
    assert all(len(group) <= 3 for group in calls)
    assert [key for group in calls[1:] for key in group] == [f"T{i}" for i in range(1, len(result["plan"]["tasks"]) + 1)]
    original, _ = build_tasks(DEMO["files"])
    assert [task["id"] for task in result["plan"]["tasks"]] == [task["id"] for task in original]
    assert all(task["description"] == "按引用位置检查实现。" for task in result["plan"]["tasks"])


@pytest.mark.parametrize(("reason", "message", "calls"), [
    ("length", "T1.*长度上限", 2), ("content_filter", "过滤", 1), ("stop", "自动重试后.*introduction", 2),
])
async def test_model_checklist_failure_preserves_previous_plan(state, reason, message, calls):
    _, repo, service = state
    previous = service.generate(repo, None, 0)["plan"]
    requests = []

    def provider(request):
        requests.append(request)
        event = {"choices": [{"delta": {"content": "{}"}, "finish_reason": reason}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")

    config = {"model": "deepseek-flash", "base": "https://model.test", "key": "fixture"}
    with pytest.raises(ValueError, match=message):
        await service.generate_model(repo, previous["id"], previous["revision"], config,
                                     transport=httpx.MockTransport(provider))
    assert len(requests) == calls
    assert service.view(repo)["plan"] == previous


def test_progress_notes_persist_and_regeneration_preserves_same_evidence(state):
    store, repo, service = state
    assert service.view(repo)["plan"] is None
    plan = service.generate(repo, None, 0)["plan"]
    assert plan["appRelease"]
    body = dict(planId=plan["id"], revision=1, taskId=plan["tasks"][0]["id"], completed=True, note="已阅读，准备运行测试")
    updated = service.update(repo, body)["plan"]
    assert updated["revision"] == 2 and updated["tasks"][0]["completed"]
    # Another SQLite connection observes the committed progress.
    filename = store.db.execute("PRAGMA database_list").fetchone()[2]
    other = Store(filename)
    assert ChecklistService(other).view(repo)["plan"]["tasks"][0]["note"] == body["note"]
    other.close()
    again = service.generate(repo, updated["id"], updated["revision"])["plan"]
    assert again["id"] != updated["id"]
    assert again["tasks"][0]["completed"] and again["tasks"][0]["note"] == body["note"]


def test_conflicts_do_not_overwrite_progress(state):
    _, repo, service = state
    plan = service.generate(repo, None, 0)["plan"]
    body = dict(planId=plan["id"], revision=1, taskId=plan["tasks"][0]["id"], completed=True)
    service.update(repo, body)
    with pytest.raises(ChecklistConflict):
        service.update(repo, {**body, "completed": False})
    with pytest.raises(ChecklistConflict):
        service.generate(repo, None, 0)
    assert service.view(repo)["plan"]["tasks"][0]["completed"]


def test_reindex_marks_plan_stale_until_explicit_regeneration(state):
    store, repo, service = state
    plan = service.generate(repo, None, 0)["plan"]
    changed = store.save_repository({**repo, "sha": "new-commit"}, DEMO["files"])
    assert service.view(changed)["stale"]
    assert service.view(changed)["plan"]["id"] == plan["id"]
    with pytest.raises(ChecklistConflict):
        service.update(changed, dict(planId=plan["id"], revision=1, taskId=plan["tasks"][0]["id"], completed=True))
    refreshed = service.generate(changed, plan["id"], 1)
    assert not refreshed["stale"] and refreshed["plan"]["sha"] == "new-commit"
    assert not any(t["completed"] for t in refreshed["plan"]["tasks"])


def test_changed_coverage_at_same_commit_also_marks_stale(state):
    store, repo, service = state
    service.generate(repo, None, 0)
    repo = store.save_repository(repo, DEMO["files"][:1])
    assert service.view(repo)["stale"]


@pytest.mark.parametrize("change", [{"completed": "yes"}, {"note": "x" * 1001}, {"revision": True}, {"taskId": "missing"}])
def test_bad_updates_leave_plan_unchanged(state, change):
    _, repo, service = state
    plan = service.generate(repo, None, 0)["plan"]
    with pytest.raises(ValueError):
        service.update(repo, {"planId": plan["id"], "revision": 1, "taskId": plan["tasks"][0]["id"], "completed": True, **change})
    assert service.view(repo)["plan"] == plan


async def test_api_repo_isolation_conflict_and_no_model_calls(state):
    store, repo, _ = state
    store.save_repository({**DEMO["meta"], "id": "other/repo"}, DEMO["files"])
    async def agent(**kwargs):
        raise AssertionError("Checklist generation must not call a model")
    app = create_app(store=store, agent=agent, port=3211)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211") as client:
        assert (await client.get("/api/checklist", params={"repo": repo["id"]})).json()["plan"] is None
        plan = (await client.post("/api/checklist/generate", json={"repo": repo["id"], "planId": None, "revision": 0})).json()["plan"]
        body = {"repo": repo["id"], "planId": plan["id"], "revision": 1, "taskId": plan["tasks"][0]["id"], "note": "checked"}
        assert (await client.post("/api/checklist/update", json=body)).status_code == 200
        assert (await client.post("/api/checklist/update", json=body)).status_code == 409
        assert (await client.post("/api/checklist/update", json={**body, "repo": "other/repo"})).status_code == 409
        assert (await client.get("/api/checklist", params={"repo": "other/repo"})).json()["plan"] is None
        assert (await client.get("/api/checklist", params={"repo": "missing"})).status_code == 404
        assert store.history(repo["id"]) == []


def test_setup_evidence_includes_late_verification_within_same_section():
    lines = ["# Demo", "## Installation", *["准备依赖"] * 22, "检查输出 READY", "## Other", "无关内容"]
    tasks, _ = build_tasks([{"path": "README.md", "content": "\n".join(lines)}])
    source = next(t["source"] for t in tasks if t["stage"] == "setup")
    assert source["text"].endswith("检查输出 READY")
    assert source["end"] == lines.index("检查输出 READY") + 1

def test_first_use_and_cli_references_beat_filename_guess():
    files = {"README.md": "# TinyNotes\n## Installation\npython -m pip install -e .\n## First note\ntinynotes add hello\n## Expected output\nSaved\n## Tests\npytest",
             "pyproject.toml": '[project.scripts]\ntinynotes = "tinynotes.cli:run"',
             "src/tinynotes/cli.py": "# implementation\ndef run():\n    pass", "scripts/server.py": "pass"}
    tasks, _ = build_tasks([{"path": p, "content": c} for p, c in files.items()])
    refs = next(t for t in tasks if t["stage"] == "setup")["sources"]
    step = next(t["description"] for t in tasks if t["stage"] == "setup")
    assert "`tinynotes add hello`" in step and "`Saved`" in step
    assert [s["start"] for s in refs] == [2, 4, 6]
    assert [s["text"].splitlines()[-1] for s in refs] == ["python -m pip install -e .", "tinynotes add hello", "Saved"]
    code = [t for t in tasks if t["stage"] == "code"]
    assert len(code) == 1
    assert [(s["path"], s["start"]) for s in code[0]["sources"]] == [("pyproject.toml", 2), ("src/tinynotes/cli.py", 2)]


@pytest.mark.parametrize("manifest", ['{"bin":{"tool":"./bin/launch.js"}}', '{"scripts":{"start":"node bin/launch.js"}}'])
def test_node_entry_beats_server_filename(manifest):
    tasks, _ = build_tasks([{"path":"package.json", "content":manifest},
                            {"path":"bin/launch.js", "content":"start()"}, {"path":"server.js", "content":"other()"}])
    assert [t["source"]["path"] for t in tasks if t["stage"] == "code"] == ["bin/launch.js"]


def test_documented_launch_when_declared_symbol_is_missing():
    files = {"pyproject.toml": '[project.scripts]\ncli = "core:missing"', "core.py":"def unrelated(): pass",
             "README.md": "# Example\n## Getting started\nRun `python serve.py` to start.",
             "serve.py":"print('hello')", "scripts/server.py":"pass"}
    tasks, _ = build_tasks([{"path": p, "content": c} for p, c in files.items()])
    assert [t["source"]["path"] for t in tasks if t["stage"] == "code"] == ["serve.py"]


async def test_later_truncated_batch_splits_without_replaying_first_batch(state, monkeypatch):
    from repopilot.stream import ModelOutputLimit
    _, repo, service = state
    calls = []

    async def model(messages, config, *, max_tokens):
        packet = json.loads(messages[1]["content"])
        ids = [t["id"] for t in packet["tasks"]]
        calls.append((ids, packet["includeIntroduction"]))
        assert max_tokens == 6000
        if ids[0] == "T4" and len(ids) > 1:
            raise ModelOutputLimit("模型输出达到长度上限。")
        result = {"descriptions": {key: {"summary":"阅读源码。", "detail":"按引用定位。"} for key in ids}}
        if packet["includeIntroduction"]:
            result["introduction"] = "从仓库说明开始。"
        return result

    monkeypatch.setattr("repopilot.checklist.request_json", model)
    plan = (await service.generate_model(repo, None, 0, {"model":"fixture"}))["plan"]
    assert calls[0] == (["T1", "T2", "T3"], True)
    assert all(not flag and "T1" not in ids for ids, flag in calls[1:])
    assert calls[1][0][:2] == ["T4", "T5"] and calls[2][0] == ["T4"]
    assert len(plan["tasks"]) == len(build_tasks(DEMO["files"])[0])


@pytest.mark.parametrize("bad", ["输入 `npm run launch`。", "成功时显示 `READY`。", "打开 `private/entry.py`。", "运行 npm start。"])
def test_task_cannot_borrow_another_tasks_facts(bad):
    from repopilot.checklist import ChecklistFormatError, _checklist_copy
    tasks = [{"id": "T1", "sources": [{"id":"T1.S1", "path":"README.md", "text":"tinynotes add hello\n成功时显示 Saved"}]},
             {"id": "T2", "sources": [{"id":"T2.S1", "path":"private/entry.py", "text":"npm run launch\nREADY"}]}]
    result = {"descriptions":{"T1":{"summary":"试用项目。", "detail":bad}, "T2":{"summary":"看源码。", "detail":"定位文件。"}}}
    with pytest.raises(ChecklistFormatError, match="T1"):
        _checklist_copy(result, tasks, False)
    result["descriptions"]["T1"]["detail"] = "输入 `tinynotes add hello`。成功时显示 `Saved`。"
    result["descriptions"]["T1"]["facts"] = [{"kind": k, "value": v, "source":"T1.S1", "quote": v if k == "command" else "成功时显示 Saved"}
                                          for k, v in (("command", "tinynotes add hello"), ("success", "Saved"))]
    assert _checklist_copy(result, tasks, False)[1][0][1] == result["descriptions"]["T1"]["detail"]

def test_source_bound_facts_and_snapshot_paths_leave_an_item_gap():
    from repopilot.checklist import _checklist_copy, ChecklistEvidenceError
    refs = [{"id":"T1.S1", "path":"README.md", "text":"open old.py\npython app.py"},
            {"id":"T1.S2", "path":"app.py", "text":"print('READY')"}]
    task = {"id":"T1", "title":"开始使用", "sources":refs}
    item = {"summary":"了解如何运行。", "detail":"打开 `old.py`。",
            "facts":[{"kind":"path", "value":"old.py", "quote":"open old.py", "source":"T1.S1"}]}
    result = {"descriptions":{"T1":item}}
    with pytest.raises(ChecklistEvidenceError):
        _checklist_copy(result, [task], False, {"app.py", "README.md"})
    assert "待确认" in _checklist_copy(result, [task], False, {"app.py"}, keep_gaps=True)[1][0][1]
    item.update(detail="预期输出为 `READY`。", facts=[{"kind":"success", "value":"READY", "quote":"print('READY')", "source":"T1.S1"}])
    with pytest.raises(ChecklistEvidenceError):
        _checklist_copy(result, [task], False)
    item["facts"][0]["source"] = "T1.S2"
    assert _checklist_copy(result, [task], False)[1][0][1] == item["detail"]
