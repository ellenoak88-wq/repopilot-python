from uuid import uuid4

import pytest

from repopilot.feedback import validate_submission


def sample():
    return {"requestId": str(uuid4()), "category": "retrieval", "description": "缺少测试文件", "attachments": {}}


def test_only_explicit_feedback_fields_are_allowed():
    validate_submission(sample())
    with pytest.raises(ValueError):
        validate_submission({**sample(), "history": ["unselected turn"]})
    with pytest.raises(ValueError):
        validate_submission({**sample(), "attachments": {"secrets": "secret"}})
