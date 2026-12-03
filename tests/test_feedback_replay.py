import pytest

from repopilot import feedback_replay as replay
from repopilot.store import Store


@pytest.fixture
def turn(monkeypatch):
    monkeypatch.setenv("FEEDBACK_REVIEW_KEY","test-key")
    monkeypatch.setattr(replay,"app_release", lambda: "abcdef123456")
    db = Store(":memory:")
    repo = db.save_repository({"id":"fixture/test","sha":"abc","demo":True}, [
        {"path":"config.py","content":"limit = 8"}, {"path":"main.py","content":"def launch(): pass"}])
    saved = db.add_chat(repo["id"], {"question":"limit?", "answer":"`limit = 9` [S1]",
        "appRelease":"abcdef123456","sources":[{"id":"S1","path":"config.py","start":1,"end":1,"text":"limit = 8"}],
        "trace":[{"label":"查找入口","terms":["launch"],"glob":"*"}],
        "evidenceSnapshot":{"citedIds":["S1"],"retrieved":[{"path":"main.py"}]}})
    try:
        yield db, saved["reviewRef"]
    finally:
        db.close()


async def test_review_checks_bound_quote_and_reopens_lines(turn):
    db, ref = turn
    spec = {"ref":ref,"category":"answer","source":"S1","quote":"limit = 9"}
    assert (await replay.measure(db,spec))["replayHit"] is False
    assert (await replay.measure(db,spec))["originalHit"] is False
    assert "originalHit" not in await replay.measure(db,{**spec,"quote":"unrelated"})


async def test_replays_original_terms_not_the_expected_path(turn,monkeypatch):
    db, ref = turn
    spec = {"ref":ref,"category":"retrieval","expected":"config.py"}
    result = await replay.measure(db,spec)
    assert result["originalHit"] is result["replayHit"] is False
    assert result["searches"] == 1
    monkeypatch.setattr(replay,"app_release",lambda:"bbbbbbbb")
    changed = await replay.measure(db,spec)
    assert changed["originalHit"] is False and "replayHit" not in changed
    assert "originalHit" not in await replay.measure(db,{**spec,"ref":ref[:-4]+"xxxx"})
