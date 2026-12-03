import pytest

from repopilot.feedback_regression import blind_run, freeze
from repopilot.feedback_replay import with_review_ref
from repopilot.store import Store


async def test_blind_run_survives_deletion_and_excludes_gold(monkeypatch):
    monkeypatch.setenv("FEEDBACK_REVIEW_KEY","fixture")
    store = Store(":memory:")
    try:
        repo = store.save_repository({"id":"test/demo","sha":"abc","demo":True}, [
            {"path":"policy.py","content":"limit = 8"}, {"path":"main.py","content":"run()"}])
        question = "默认上限是多少？"
        turn = store.add_chat(repo["id"],{"question":question,"model":"gpt-4.1-mini","appRelease":"before",
            "evidenceSnapshot":{"retrieved":[{"path":"main.py","start":1,"end":1}]}})
        spec = {"ref":with_review_ref(turn)["reviewRef"],"question":question,"path":"policy.py","start":1,"end":1}
        case = freeze(store,spec)
        with pytest.raises(ValueError):
            freeze(store,{**spec,"question":"policy.py"})
        with store.db:
            store.db.execute("DELETE FROM chats")
            store.db.execute("DELETE FROM files")
            store.db.execute("DELETE FROM repositories")
        async def agent(**kwargs):
            assert kwargs["question"] == question and kwargs["investigate"]
            assert set(kwargs) == {"repo","files","chunks","question","config","investigate"}
            assert {f["path"] for f in kwargs["files"]} == {"main.py","policy.py"}
            return {"evidenceSnapshot":{"retrieved":[{"path":"policy.py","start":1,"end":1}]}}
        observed = await blind_run(store,case["input"],agent,None)
        assert observed["hits"][0]["path"] == "policy.py"
        assert case["original"][0]["path"] == "main.py"
        with pytest.raises(ValueError):
            await blind_run(store,{**case["input"],"expected":"policy.py"},agent,None)
    finally:
        store.close()
