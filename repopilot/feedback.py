"""Submission contract shared by the local relay and the independent inbox."""
import hmac
import json
import os
import re
from uuid import UUID

import httpx

from . import telemetry
from opentelemetry.trace import SpanKind

MAX_BYTES = 96000
CATEGORIES = ("checklist", "retrieval", "answer", "interface", "other")
FIELDS = {"operationId", "operationSummary", "reviewRef", "traceId", "appRelease", "project", "version", "task", "question", "answer", "sentence", "retrieved", "citations", "excerpt", "expected"}


def review_authorized(value):
    expected = os.getenv("FEEDBACK_REVIEW_KEY", "")
    return bool(expected and value and hmac.compare_digest(expected.encode(), value.encode()))


def validate_submission(data):
    """Validate attachments and explicit replay consent before freezing or relaying a submission."""
    if not isinstance(data, dict) or set(data) - {"consent"} != {"requestId", "category", "description", "attachments"}:
        raise ValueError("反馈字段不正确。")
    try:
        UUID(str(data["requestId"]))
    except ValueError as exc:
        raise ValueError("提交编号无效。") from exc
    if data["category"] not in CATEGORIES:
        raise ValueError("请选择有效的反馈类型。")
    if "consent" in data:
        consent = data["consent"]
        if (not isinstance(consent, dict) or set(consent) != {"target","model","regression"}
                or consent["target"] not in ("turn","checklist","none")
                or any(type(consent[k]) is not bool for k in ("model","regression"))):
            raise ValueError("调查授权格式无效。")
    description = data["description"]
    if not isinstance(description, str) or not description.strip() or len(description) > 4000:
        raise ValueError("请填写 1–4000 字的问题说明。")
    fields = data["attachments"]
    if not isinstance(fields, dict) or fields.keys() - FIELDS:
        raise ValueError("附件类型无效。")
    if any(not isinstance(v, str) or not v.strip() or len(v) > 20000 for v in fields.values()):
        raise ValueError("每项附件须包含文字且不超过 20000 字。")
    policy = data.get("consent")
    if policy:
        if "reviewRef" in fields and policy["target"] != "turn":
            raise ValueError("回答授权与所选反馈对象不一致。")
        if policy["target"] == "turn" and not fields.get("reviewRef"):
            raise ValueError("请选择带调查授权的回答。")
        if policy["target"] == "checklist" and not (fields.get("project") and fields.get("version")):
            raise ValueError("请提供关联清单的标识。")
        if policy["target"] == "none" and (policy["model"] or policy["regression"] or fields.get("reviewRef")):
            raise ValueError("未绑定对象时不能授权回放。")
    if "reviewRef" in fields and not re.fullmatch(r"[1-9][0-9]{0,17}\.[a-f0-9]{64}", fields["reviewRef"]):
        raise ValueError("复现授权编号无效。")
    if "operationId" in fields:
        try:
            if str(UUID(fields["operationId"])) != fields["operationId"]:
                raise ValueError
        except ValueError:
            raise ValueError("操作编号格式无效。") from None
    if "operationSummary" in fields and "operationId" not in fields:
        raise ValueError("操作摘要缺少关联编号。")
    if "traceId" in fields and not re.fullmatch(r"[0-9a-f]{32}", fields["traceId"]):
        raise ValueError("追踪编号需为 32 位小写十六进制字符。")
    if len(fields.get("appRelease", "")) > 160:
        raise ValueError("RepoPilot 版本最多 160 字。")
    if len(json.dumps(data, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValueError("反馈太大，请精简附件。")
    if any("\x00" in v for v in (description, *fields.values())):
        raise ValueError("反馈内容含无效字符。")


async def forward_feedback(data):
    """Freeze authorized evidence pending delivery and confirm it only on a valid receipt."""
    local_request = data
    if "includeContext" in data:
        data = {k:v for k,v in data.items() if k != "includeContext"}
    validate_submission(data)
    if "includeContext" in local_request and (local_request["includeContext"] is not True
            or data.get("consent", {}).get("target") != "turn" or not data["consent"]["model"]):
        raise ValueError("历史复现需要单独授权模型核对回答。")
    endpoint = os.getenv("FEEDBACK_SERVICE_URL", "").strip().rstrip("/")
    if not endpoint:
        raise ValueError("尚未配置反馈中心，请联系此实例的维护者。")
    url = httpx.URL(endpoint)
    if url.scheme != "https" and not (url.scheme == "http" and url.host in {
        "localhost", "127.0.0.1", "host.docker.internal", "feedback-center"
    }):
        raise ValueError("反馈中心需要 HTTPS 地址。")
    if data.get("consent", {}).get("target") != "none" and "consent" in data:
        from .issue_capture import capture, delivered
        from .store import Store
        from starlette.concurrency import run_in_threadpool
        def update_capture(received=False):
            local = Store(initialize_schema=False, upgrade_existing=False)
            try:
                if received:
                    delivered(local, data["requestId"])
                else:
                    capture(local, local_request)
            finally:
                local.db.close()
        await run_in_threadpool(update_capture)
    with telemetry.operation("feedback.forward", kind=SpanKind.CLIENT):
        try:
            async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
                response = await client.post(endpoint + "/api/feedback", json=data, headers=telemetry.outgoing_headers())
        except httpx.HTTPError as exc:
            raise ConnectionError("暂时无法连接反馈中心，请稍后重试。") from exc
        if response.status_code == 429:
            raise ConnectionError("提交过于频繁，请稍后重试。")
        if response.status_code == 409:
            raise ValueError("提交编号已被不同内容使用，请重新打开反馈表单。")
        if not response.is_success:
            raise ConnectionError("反馈中心暂未接收，请稍后重试。")
        try:
            number = response.json()["number"]
            if type(number) is not int or number < 1:
                raise ValueError
        except (KeyError, ValueError, TypeError) as exc:
            raise ConnectionError("反馈中心回执无效，可以安全重试。") from exc
    if data.get("consent", {}).get("target") in ("turn", "checklist"):
        await run_in_threadpool(update_capture, True)
    return {"number": number}
