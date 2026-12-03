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
        assert set(kwargs)=={"repo","files","chunks","question","config","transport","investigate"}
        assert kwargs["question"]=="默认上限？"
        return {"answer":"8","evidenceSnapshot":{"retrieved":[{"path":"src/config.py"}]}}
    monkeypatch.setattr(issue_playback,"ask_agent",agent)
    body={"capture":data["requestId"],"action":"issue-run","run":str(uuid4())}
    result=await issue_capture.inspect_issue(db,body)
    assert result["verdict"]=="pass"
    assert await issue_capture.inspect_issue(db,body)==result
    assert len(calls)==1


async def test_verifier_stage_uses_actual_audit_with_frozen_reads():
    sources=[{"id":f"S{i}","path":f"doc{i}.md","text":v,"start":1,"end":1} for i,v in enumerate(("one","two"),1)]
    trace=[{"label":"拆解问题","facts":["第一项","第二项"]},{"label":"复核调用关系"}]
    rows=[]
    for i,s in enumerate(sources,1):
        row={"fact":i,"finding":s["text"],"evidence":[{"source":s["id"],"quote":s["text"],"path":s["path"]}]}
        rows.append(row)
        trace.extend([{"label":"阅读文件","sourceIds":[s["id"]]},
                      {"label":"核对事实","detail":s["text"],"fact":i,"evidence":row["evidence"]}])
    def response(request):
        transport.calls+=1
        payload=json.loads(json.loads(request.content)["messages"][1]["content"])
        assert payload["read_file"]==sources
        return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps({"findings":rows})}}]})
    transport=httpx.MockTransport(response)
    transport.calls=0
    result=await issue_playback.run("issue-stage",{},{"question":"原问题","trace":trace,"sources":sources},
                                    [],{},{"model":"fixture","base":"https://test.invalid","key":"test"},transport)
    assert transport.calls==1 and result["verdict"]=="unknown"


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

