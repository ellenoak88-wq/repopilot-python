import json

import httpx
import pytest

from repopilot.checklist import ChecklistConflict, ChecklistService, build_tasks
from conftest import DEMO, checklist_proof, checklist_intro
from repopilot.server import create_app
from repopilot.store import Store


def test_checklist_uses_normalized_line_validation_details():
    from repopilot.checklist import ChecklistEvidenceError, _cited_sources
    ref = dict(id="T1.S1", path="README.md", start=1, end=2, text="hello\n  ")
    for line, reason in [(11,"line_out_of_range"),(2,"blank_lines")]:
        proof = dict(source=" T1.S1 ", startLine=line, endLine=line)
        with pytest.raises(ChecklistEvidenceError) as error:
            _cited_sources([proof], [ref], "T1")
        assert error.value.details == dict(reason_code=reason, source="T1.S1", start_line=line, end_line=line,
                                           allowed_start=1, allowed_end=2)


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
    assert {t["stage"] for t in tasks} == {"understand", "setup"}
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
    assert {g["title"] for g in gaps} == {"首次操作", "预期结果"}
    assert {t["stage"] for t in tasks} == {"understand", "setup"}
    installation = next(t for t in tasks if t["stage"] == "setup")
    assert "/add-plugin sample" in installation["source"]["text"] and "示例插件" in installation["title"]



def test_missing_evidence_is_marked_without_invented_commands():
    tasks, gaps = build_tasks([{"path": "random.py", "content": "print('hello')"}])
    assert not tasks
    assert {gap["stage"] for gap in gaps} == {"understand", "setup"}
    assert not any("pip install" in t["description"] for t in tasks)


@pytest.mark.parametrize("bad_reply", ["missing_task", "invalid_json"])
async def test_model_checklist_repairs_one_invalid_reply(state, bad_reply):
    _, repo, service = state
    calls = []

    def provider(request):
        messages = json.loads(request.content)["messages"]
        packet = json.loads(messages[1]["content"])
        tasks = packet["tasks"]
        keys = [task["id"] for task in tasks]
        descriptions = {t["id"]: {"summary": "核对项目入口。", "detail": "按引用位置检查实现。",
                                  "evidence":[checklist_proof(t["sources"][0])]}
                        for t in tasks}
        calls.append(keys)
        if len(calls) == 1:
            descriptions.pop(keys[-1])
        reply = json.dumps({"introductionEvidence":checklist_intro(packet), "introduction": "先阅读项目说明。", "descriptions": descriptions})
        if bad_reply == "invalid_json" and len(calls) == 1:
            reply = "invalid JSON"
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}, "finish_reason": "stop"}]})

    config = {"model": "deepseek-flash", "base": "https://model.test", "key": "fixture"}
    result = await service.generate_model(repo, None, 0, config, transport=httpx.MockTransport(provider))
    assert calls[0] == ["T1", "T2", "T3"]
    assert calls[1] == (calls[0] if bad_reply == "invalid_json" else ["T3"])
    assert all(len(group) <= 3 for group in calls)
    assert [key for group in (calls[:1] + calls[2:]) for key in group] == [f"T{i}" for i in range(1, len(result["plan"]["tasks"]) + 1)]
    assert result["plan"]["introductionSources"][0]["start"] == 1
    original, _ = build_tasks(DEMO["files"])
    assert [task["id"] for task in result["plan"]["tasks"]] == [task["id"] for task in original]
    assert all(task["description"] == "按引用位置检查实现。" for task in result["plan"]["tasks"])


@pytest.mark.parametrize(("reason", "message", "calls"), [
    ("content_filter", "过滤", 1), ("stop", "自动重试后.*introduction", 2),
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


@pytest.mark.parametrize("recovers", [True, False])
async def test_one_truncated_step_keeps_siblings_and_sources(state, recovers):
    """Exercise provider finish reasons, bounded single-step recovery and the persisted checklist."""
    _, repo, service = state
    calls = []
    def provider(request):
        payload = json.loads(request.content)
        assert payload["max_tokens"] == 10_000
        messages = payload["messages"]
        packet = json.loads(messages[1]["content"])
        tasks = packet["tasks"]
        ids = tuple(t["id"] for t in tasks)
        calls.append(ids)
        if ids == ("T3",) and calls.count(ids) == 2:
            assert "上次输出达到长度上限" in messages[0]["content"]
        if "T3" in ids and not (recovers and ids == ("T3",) and calls.count(ids) == 2):
            choice = {"message":{"content":'{"descriptions":"未写完'}, "finish_reason":"length"}
        else:
            result = {"introductionEvidence":checklist_intro(packet), "introduction":"这是示例项目。", "descriptions": {
                t["id"]: {"summary":"阅读说明。", "detail":"已完成的模型说明。", "evidence":[checklist_proof(t["sources"][0])]} for t in tasks}}
            choice = {"message":{"content":json.dumps(result)}, "finish_reason":"stop"}
        return httpx.Response(200, json={"choices":[choice]})
    config = {"model":"deepseek-flash", "base":"https://model.test", "key":"fixture"}
    plan = (await service.generate_model(repo, None, 0, config, transport=httpx.MockTransport(provider)))["plan"]
    assert calls.count(("T3",)) == 2
    assert plan == service.view(repo)["plan"] and plan["introduction"] == "这是示例项目。"
    assert len(plan["tasks"]) >= 4
    for i, task in enumerate(plan["tasks"], 1):
        if i == 3 and not recovers:
            assert "原文" in task["description"] and task["sources"][0]["text"]
            assert "未写完" not in task["description"]
            assert task["copySource"] == "repository"
        else:
            assert task["description"] == "已完成的模型说明。"


async def test_intro_only_exhausted_stream_uses_repository_description(state):
    store, repo, service = state
    repo = store.save_repository(repo, [{"path":"src/ex.py","content":"pass"}])
    calls = []
    def provider(request):
        calls.append(request)
        event = {"choices":[{"delta":{"content":"未完成"}, "finish_reason":"length"}]}
        return httpx.Response(200, headers={"content-type":"text/event-stream"},
                              text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")
    config = {"model":"deepseek-flash", "base":"https://model.test", "key":"fixture"}
    plan = (await service.generate_model(repo, None, 0, config, transport=httpx.MockTransport(provider)))["plan"]
    assert len(calls) == 2 and plan["tasks"] == []
    assert plan["introduction"] == repo["description"]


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

def test_three_setup_steps_use_distinct_evidence():
    files = {"README.md": "# TinyNotes\n## Installation\npython -m pip install -e .\n## First note\ntinynotes add hello\n## Expected output\nSaved\n## Tests\npytest",
             "pyproject.toml": '[project.scripts]\ntinynotes = "tinynotes.cli:run"',
             "src/tinynotes/cli.py": "# implementation\ndef run():\n    pass", "scripts/server.py": "pass"}
    tasks, _ = build_tasks([{"path": p, "content": c} for p, c in files.items()])
    steps = [t for t in tasks if t["stage"] == "setup"]
    assert [t["role"] for t in steps] == ["安装与准备", "首次操作", "预期结果"]
    assert [t["source"]["start"] for t in steps] == [2, 4, 6]
    assert [t["source"]["text"].splitlines()[-1] for t in steps] == ["python -m pip install -e .", "tinynotes add hello", "Saved"]


async def test_later_truncated_batch_splits_without_replaying_first_batch(state, monkeypatch):
    from repopilot.stream import ModelOutputLimit
    store, repo, service = state
    files = [dict(f) for f in DEMO["files"]]
    files[0]["content"] += "\n## First request\nUse the API.\n## Expected output\nOK"
    repo = store.save_repository(repo, files)
    calls = []

    async def model(messages, config, *, max_tokens):
        packet = json.loads(messages[1]["content"])
        ids = [t["id"] for t in packet["tasks"]]
        calls.append((ids, packet["includeIntroduction"]))
        assert max_tokens == 10_000
        if ids[0] == "T4" and len(ids) > 1:
            raise ModelOutputLimit("模型输出达到长度上限。")
        result = {"descriptions": {t["id"]: {"summary":"阅读源码。", "detail":"按引用定位。",
                   "evidence":[checklist_proof(t["sources"][0])]} for t in packet["tasks"]}}
        if packet["includeIntroduction"]:
            result["introductionEvidence"] = checklist_intro(packet)
            result["introduction"] = "从仓库说明开始。"
        return result

    monkeypatch.setattr("repopilot.checklist.request_json", model)
    plan = (await service.generate_model(repo, None, 0, {"model":"fixture"}))["plan"]
    assert calls[0] == (["T1", "T2", "T3"], True)
    assert all(not flag and "T1" not in ids for ids, flag in calls[1:])
    assert calls[1][0][:2] == ["T4", "T5"] and calls[2][0] == ["T4"]
    assert len(plan["tasks"]) == len(build_tasks(files)[0])


@pytest.mark.parametrize("path", ["~/.demo/.env", "client/server"])
def test_documented_paths_need_only_a_visible_line_citation(path):
    from repopilot.checklist import _task_copy
    task = {"id":"T1", "title":"安装", "sources":[{"id":"T1.S1", "path":"README.md",
            "start":3, "end":5, "text":f"Install\nOpen {path}\nDone"}]}
    item = {"summary":"准备安装。", "detail":f"打开 {path}。",
            "evidence":[checklist_proof(task["sources"][0], 4)]}
    _, detail, refs = _task_copy(item, task)
    assert detail == item["detail"]
    assert [(r["start"], r["end"], r["text"]) for r in refs] == [(4, 4, f"Open {path}")]


@pytest.mark.parametrize(("sid", "line"), [("T2.S1", 3), ("T1.S1", 5), ("T1.S1", 4)])
def test_task_rejects_foreign_out_of_range_or_blank_lines(sid, line):
    from repopilot.checklist import ChecklistEvidenceError, _task_copy
    task = {"id":"T1", "title":"安装", "sources":[{"id":"T1.S1", "path":"README.md",
            "start":3, "end":4, "text":"Open app.py\n"}]}
    with pytest.raises(ChecklistEvidenceError):
        _task_copy({"summary":"准备安装。", "detail":"核对原文。", "evidence":[
            {"source":sid, "startLine":line, "endLine":line}]}, task)


def test_old_plan_only_exposes_retained_progress(state):
    store, repo, service = state
    old = service.generate(repo, None, 0)["plan"]
    old["tasks"][0].update(completed=True, note="已读")
    old["tasks"].append({"id":"retired","stage":"code"})
    old["gaps"].append({"stage":"test","title":"测试"})
    store.db.execute("UPDATE checklists SET payload=? WHERE repo=?", (json.dumps(old), repo["id"]))
    view = service.view(repo)["plan"]
    assert view["tasks"][0]["note"] == "已读" and view["tasks"][0]["completed"]
    assert all(t["stage"] in {"setup","understand"} for t in view["tasks"] + view["gaps"])
    with pytest.raises(ValueError, match="不存在"):
        service.update(repo, {"planId":old["id"], "revision":1, "taskId":"retired", "completed":True})


@pytest.mark.parametrize("repair", ["valid", "unverified", "timeout"])
async def test_only_unverified_first_use_is_repaired_with_project_guide(state, monkeypatch, repair):
    store, repo, service = state
    files = [{"path":"README.md","content":"# Demo\n## Installation\nInstall dependencies.\n## First run\nSee the guide.\n## Expected output\nReady"},
             {"path":"docs/quickstart.md","content":"# Quick start\nLaunch the demo."},
             {"path":"docs/TELEMETRY.md","content":"## Usage\nUnrelated telemetry."}]
    repo = store.save_repository(repo, files)
    calls = []
    async def model(messages, config, **kwargs):
        packet = json.loads(messages[1]["content"])
        tasks = packet["tasks"]
        calls.append([t["title"] for t in tasks])
        items = {}
        for t in tasks:
            ref = t["sources"][0]
            line = ref["end"]
            if t["role"] == "首次操作":
                if "validationErrors" in packet:
                    assert [r["path"] for r in t["sources"]] == ["README.md", "docs/quickstart.md"]
                    assert len(tasks) == 1
                    if repair == "timeout":
                        raise httpx.ReadTimeout("fixture")
                    ref = t["sources"][1]
                    line = ref["end"] if repair == "valid" else ref["end"] + 1
                else:
                    line = ref["end"] + 1
            items[t["id"]] = {"summary":"阅读步骤。", "detail":"按照文档操作。", "evidence":[checklist_proof(ref, line)]}
        return {"introductionEvidence":checklist_intro(packet), "introduction":"这是示例项目。", "descriptions":items}
    monkeypatch.setattr("repopilot.checklist.request_json", model)
    plan = (await service.generate_model(repo,None,0,{"model":"fixture"}))["plan"]
    steps = {t["role"]: t for t in plan["tasks"] if t.get("role")}
    from repopilot.operations import timeline
    rows = timeline(store.db, plan["operationId"])
    failure = next(e for e in rows if e["event"] == "checklist.validation_failed")
    assert failure["reason_code"] == "line_out_of_range" and failure["start_line"] > failure["allowed_end"]
    assert rows[-1]["event"] == "checklist.finished" and rows[-1]["outcome"] == ("success" if repair=="valid" else "partial")
    assert rows[-1]["failed_tasks"] == int(repair != "valid")
    assert service.view(repo)["lastAttempt"]["operationId"] == plan["operationId"]
    assert sum("准备环境与安装" in batch for batch in calls) == 1
    assert steps["安装与准备"]["description"] == steps["预期结果"]["description"] == "按照文档操作。"
    assert ("待确认" in steps["首次操作"]["description"]) == (repair != "valid")
    if repair == "valid":
        assert steps["首次操作"]["source"]["path"] == "docs/quickstart.md"
    assert all("TELEMETRY" not in r["path"] for t in plan["tasks"] for r in t["sources"])
