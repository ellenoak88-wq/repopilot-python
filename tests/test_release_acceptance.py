"""Ensure release acceptance exercises the web API while keeping gold out of the model input."""
import hashlib

from fastapi.testclient import TestClient

from eval.release_acceptance import grade, replay
from repopilot.server import create_app
from repopilot.store import Store
from conftest import checklist_proof, checklist_intro
from conftest import DEMO
from test_hybrid import FakeEmbedder


def test_release_replay_and_blind_scoring(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setattr("repopilot.checklist.request_json", checklist_reply)
    store = Store(tmp_path / "test.db")
    try:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        async def agent(**kwargs):
            assert kwargs["question"] == "从哪里开始？"
            return {"answer": "先看说明 [S1]", "trace": [], "sources": [
                {"id": "S1", "path": "README.md", "start": 1, "end": 1, "text": "第一行"}]}
        monkeypatch.setattr("repopilot.chat_answers.compact_turn", compact)
        app = create_app(store=store, embedder=FakeEmbedder(), agent=agent, port=3211)
        cases = [{"id":"A", "question":"从哪里开始？", "answerable":True, "evidence_groups":[
            {"fact":"评分端的秘密", "any_of":[{"path":"README.md", "start":1, "end":1,
            "sha256":hashlib.sha256("第一行".encode()).hexdigest()}]}]}]
        snapshot = dict(repo=repo["id"], repo_sha=repo["sha"], index_version=repo["indexVersion"])
        with TestClient(app, base_url="http://127.0.0.1:3211") as client:
            report = replay(client, snapshot, cases, "gpt-5.4-mini", "default")
        metrics = grade(report, cases, {})
        assert metrics["finalCitedEvidence"]["value"] == metrics["modelChecklistGenerated"]["value"] == 1
        assert metrics["observedBeginnerTaskCompleted"]["value"] is None
        report["turns"][0] = {"id":"A", "question":cases[0]["question"], "error":"失败"}
        assert grade(report, cases, {})["finalCitedEvidence"]["value"] == 0
    finally:
        store.close()


async def compact(*args, **kwargs):
    return {}, "local"


async def checklist_reply(messages, config, **kwargs):
    import json
    packet = json.loads(messages[1]["content"])
    tasks = packet["tasks"]
    return {"introductionEvidence":checklist_intro(packet), "introduction":"先了解项目。", "descriptions":{
        task["id"]: {"summary":"查看入口。","detail":"从文件开始阅读。","evidence":[checklist_proof(task["sources"][0])]} for task in tasks}}
