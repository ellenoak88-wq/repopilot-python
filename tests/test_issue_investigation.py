import json
from uuid import uuid4

import httpx
import pytest

from repopilot import issue_capture, issue_playback
from repopilot.issue_checks import check, score_catalog
from repopilot.store import Store


@pytest.fixture
def fixture(monkeypatch):
    monkeypatch.setenv("FEEDBACK_REVIEW_KEY","local-test")
    db = Store(":memory:")
    files = [{"path":"README.md","content":"# Demo\nStart here."},
             {"path":"src/config.py","content":"LIMIT = 8"}]
    repo = db.save_repository({"id":"sample/demo","sha":"abc","demo":True},files)
    turn = db.add_chat(repo["id"],{"question":"默认上限？","answer":"\x60LIMIT = 9\x60 [S1]",
        "sources":[{"id":"S1","path":"src/config.py","start":1,"end":1,"text":"LIMIT = 8"}],
        "evidenceSnapshot":{"retrieved":[{"path":"README.md"}],"citedIds":["S1"]},"trace":[]})
    data = {"requestId":str(uuid4()),"category":"retrieval","description":"没有找到 config.py",
            "attachments":{"reviewRef":turn["reviewRef"],"expected":"src/config.py"},
            "consent":{"target":"turn","model":False,"regression":False}}
    yield db,data
    db.close()


async def test_capture_is_idempotent_refcounted_and_enforces_permission(fixture):
    db,data=fixture
    other={**data,"requestId":str(uuid4())}
    for row in (data,data,other):
        issue_capture.capture(db,row)
    with pytest.raises(ValueError):
        issue_capture.capture(db,{**data,"description":"不同反馈"})
    assert db.db.execute("SELECT count(*) FROM issue_corpora").fetchone()[0] == 1
    target={"capture":data["requestId"]}
    result=await issue_capture.inspect_issue(db,{**target,"action":"issue-inspect"})
    assert (result["historical"],result["stage"]) == ("confirmed","检索召回")
    with pytest.raises(ValueError,match="未授权"):
        await issue_capture.inspect_issue(db,{**target,"action":"issue-run","run":str(uuid4())})
    await issue_capture.inspect_issue(db,{**target,"action":"issue-forget"})
    assert db.db.execute("SELECT count(*) FROM issue_corpora").fetchone()[0] == 1
    issue_capture.discard(db,other["requestId"])
    assert db.db.execute("SELECT count(*) FROM issue_corpora").fetchone()[0] == 0


async def test_blind_input_and_retry_budget(fixture,monkeypatch):
    db,data=fixture
    data["consent"]["model"]=True
    issue_capture.capture(db,data)
    monkeypatch.setenv("ISSUE_MODEL_KEY","test")
    monkeypatch.setenv("ISSUE_MODEL_BASE","https://test.invalid/v1")
    monkeypatch.setenv("ISSUE_MODEL_NAME","fixture")
    calls=[]
    async def agent(**kwargs):
        calls.append(kwargs)
        assert set(kwargs)=={"repo","files","question","config","transport"}
        assert kwargs["question"]=="默认上限？"
        return {"answer":"8","evidenceSnapshot":{"retrieved":[{"path":"src/config.py"}]}}
    monkeypatch.setattr(issue_playback,"ask_agent",agent)
    body={"capture":data["requestId"],"action":"issue-run","run":str(uuid4())}
    result=await issue_capture.inspect_issue(db,body)
    assert result["verdict"]=="pass"
    assert result["mode"] == "blind"
    assert await issue_capture.inspect_issue(db,body)==result
    assert await issue_capture.inspect_issue(db,{**body, "run":str(uuid4())})==result
    assert len(calls)==1


def test_only_pending_captures_expire_and_retry_preserves_shared_files(fixture):
    db, data = fixture
    other = {**data, "requestId": str(uuid4())}
    for row in (data, data, other):
        issue_capture.capture(db, row)
    issue_capture.delivered(db, other["requestId"])
    assert db.db.execute("SELECT max(attempts) FROM issue_delivery").fetchone()[0] == 2
    issue_capture.expire_pending(db, now=10**11)
    with pytest.raises(ValueError):
        issue_capture.load_capture(db, data["requestId"])
    assert issue_capture.load_capture(db, other["requestId"])[1]
    issue_capture.capture(db, data)
    assert issue_capture.load_capture(db, data["requestId"])[1]


async def test_feedback_relay_preserves_context_boundary_and_lost_receipt(tmp_path, monkeypatch):
    from repopilot import feedback
    from repopilot.chat_answers import ChatAnswers
    from repopilot.chat_runs import ChatRuns
    from repopilot.document_index import DocumentIndexes
    from repopilot.hybrid import HybridRetrieval
    from test_hybrid import FakeEmbedder
    from conftest import DEMO
    from contextlib import closing
    path = tmp_path / "relay.sqlite"
    monkeypatch.setenv("FEEDBACK_REVIEW_KEY", "local-only")
    monkeypatch.setenv("FEEDBACK_SERVICE_URL", "https://fixture.invalid")
    with closing(Store(path)) as db:
        repo = db.save_repository(DEMO["meta"], DEMO["files"])
        rid = repo["id"]
        prior = db.add_chat(rid, {"question":"按三小节写", "answer":"第一轮"})
        sid = prior["sessionId"]
        runs = ChatRuns(db)
        answers = ChatAnswers(db, DocumentIndexes(HybridRetrieval(db, FakeEmbedder())), None)
        req = answers.freeze(repo, sid, "继续", dict(base="https://test.invalid", model="deepseek-flash"))
        run = str(uuid4())
        runs.start(run, rid, sid, req)
        epoch, _ = runs.claim(run)
        saved = runs.complete(run, epoch, answers.payload(req, {"answer":"被评估的内容"}), [])
        db.add_chat(rid, {"question":"未来的问题", "answer":"未来的回答"})
        data = dict(requestId=str(uuid4()), category="answer", description="格式错误",
                    attachments={"reviewRef":saved["reviewRef"]}, includeContext=True,
                    consent=dict(target="turn", model=True, regression=False))
        sent = []
        async def post(self, url, *, json, headers):
            sent.append(json)
            if len(sent)==1:
                raise httpx.ReadTimeout("lost receipt")
            return httpx.Response(200, json={"number":1})
        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        monkeypatch.setattr("repopilot.store.Store", lambda **kw:Store(path, **kw))
        with pytest.raises(ConnectionError):
            await feedback.forward_feedback(data)
        assert db.db.execute("SELECT expires FROM issue_delivery").fetchone()[0]
        assert await feedback.forward_feedback(data) == {"number":1}
        assert tuple(db.db.execute("SELECT expires,attempts FROM issue_delivery").fetchone()) == (None,2)
        assert sent[0]==sent[1] and "includeContext" not in sent[0]
        snapshot, _ = issue_capture.load_capture(db, data["requestId"])
        assert snapshot["object"]["appRelease"] is None
        context = snapshot["object"]["replayContext"]
        assert [turn[0] for turn in context["turns"]] == [prior["id"]]
        assert "第一轮" in json.dumps(context, ensure_ascii=False)
        assert "被评估的内容" not in json.dumps(context, ensure_ascii=False)


async def test_same_checklist_cannot_pass_by_matching_an_unselected_task(fixture):
    from conftest import DEMO
    from repopilot.checklist import ChecklistService
    db, _ = fixture
    repo = db.save_repository(DEMO["meta"], DEMO["files"])
    plan = ChecklistService(db).generate(repo, None, 0)["plan"]
    item = plan["tasks"][0]
    obj = {"kind":"checklist", "taskId":item["id"], "tasks":[item]}
    spec = {"description":"遗漏 src/server.js"}
    assert check(repo, obj, DEMO["files"], spec)["historical"] == "confirmed"
    assert check(repo, {**obj, "tasks":plan["tasks"]}, DEMO["files"], spec)["historical"] == "not_confirmed"
    for key, verdict in ((item["id"], "fail"), ("missing", "unknown")):
        result = await issue_playback.run("issue-run", repo, {**obj, "taskId":key}, DEMO["files"], spec, {}, None)
        assert result["verdict"] == verdict


async def test_stage_rechecks_frozen_reads_without_model_credentials():
    sources=[{"id":f"S{i}","path":f"doc{i}.md","text":v,"start":1,"end":1} for i,v in enumerate(("one","two"),1)]
    trace=[{"label":"拆解问题","facts":["第一项","第二项"]},{"label":"复核调用关系"}]
    rows=[]
    for i,s in enumerate(sources,1):
        row={"fact":i,"finding":s["text"],"evidence":[{"source":s["id"],"quote":s["text"],"path":s["path"]}]}
        rows.append(row)
        trace.extend([{"label":"阅读文件","sourceIds":[s["id"]]},
                      {"label":"核对事实","detail":s["text"],"fact":i,"evidence":row["evidence"]}])
    obj = {"question": "原问题", "trace": trace, "sources": sources}
    result = await issue_playback.playback("issue-stage", {}, obj, [], {})
    assert result["verdict"] == "unknown" and "各项引文均" in result["reason"]
    sources[0]["text"] = "changed"
    result = await issue_playback.playback("issue-stage", {}, obj, [], {})
    assert result["verdict"] == "fail" and "逐字" in result["reason"]


async def test_contextual_replay_restores_only_prior_history_and_rejects_missing_index(monkeypatch):
    async def agent(**kwargs):
        assert kwargs["history_view"].read({"turn_id":1})["text"] == "上轮回答"
        assert kwargs["previous_summary"] == "早期摘要"
        assert kwargs["question"] == "按上轮格式继续"
        assert kwargs["context_policy"]["input"] == 8000
        return {"answer":"ok"}
    monkeypatch.setattr(issue_playback, "ask_agent", agent)
    context = dict(effectiveQuestion="按上轮格式继续",contextPolicy="v2",budget={"input":8000},previousSummary="早期摘要",
                   archive=None,lastInvestigation=None,historyUntil=1,turns=[[1,{"answer":"上轮回答"}]])
    async def answer():
        return await issue_playback.contextual_answer({"id":"a/b"}, [], context, {}, None, None)
    assert (await answer())["answer"] == "ok"
    context["documentTypes"] = ["markdown"]
    assert await answer() is None


def test_catalog_unordered_duplicates_and_extra():
    gold={"技能":{"alpha-one","beta-two"},"命令":{"/first","/second"}}
    result=score_catalog(gold,"**斜杠命令**\n/second、/first、/first、/third\n**技能**\n\x60beta-two\x60、alpha-one、banana")
    assert result["技能"]["found"]==2 and result["技能"]["extra"]==["banana"]
    assert result["命令"]["duplicates"]==["/first"] and result["命令"]["extra"]==["/third"]


def test_checklist_and_quote_measurements():
    files=[{"path":"README.md","content":"hello"}]
    source={"id":"S1","start":1,"end":1,"path":"README.md","text":"hello"}
    obj={"kind":"checklist","tasks":[{"title":"部署","source":{**source,"text":"wrong"}}]}
    assert check({},obj,files,{})["stage"]=="清单来源"
    assert check({},{"sources":[source],"answer":"\x60world\x60 [S1]"},files,{"sentence":"world"})["historical"]=="confirmed"
    assert check({},{"sources":[source],"answer":"\x60hello\x60 [S1]"},files,{"sentence":"hello"})["historical"]=="not_confirmed"
