from uuid import uuid4

import httpx
import pytest

from repopilot.feedback import MAX_BYTES, validate_submission
from repopilot.feedback_center import app, normalize_issue


def sample():
    return {"requestId": str(uuid4()), "category": "retrieval", "description": "缺少测试文件", "attachments": {}}


def test_only_explicit_feedback_fields_are_allowed():
    validate_submission(sample())
    with pytest.raises(ValueError):
        validate_submission({**sample(), "history": ["unselected turn"]})
    with pytest.raises(ValueError):
        validate_submission({**sample(), "attachments": {"secrets": "secret"}})


async def test_admin_auth_and_public_input_boundaries(monkeypatch):
    monkeypatch.setenv("FEEDBACK_ADMIN_PASSWORD", "test-password")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/admin/api/feedback")).status_code == 401
        assert (await c.get("/admin/feedback", auth=("admin", "test-password"))).status_code == 200
        assert (await c.post("/api/feedback", json={**sample(), "category": "invalid"})).status_code == 400
        assert (await c.post("/api/feedback", content=b"x" * (MAX_BYTES+1),
                             headers={"Content-Type": "application/json"})).status_code == 413
        assert (await c.post("/admin/api/feedback/1", data={"state": "closed"},
                             auth=("admin", "test-password"))).status_code == 415


def test_issue_links_have_one_key():
    assert normalize_issue("https://github.com/Owner/Repo/issues/12/") == normalize_issue("owner/repo#12")
    with pytest.raises(ValueError):
        normalize_issue("https://github.com/Owner/Repo/pull/12")
    validate_submission({**sample(), "attachments": {"appRelease": "build-a"}})
