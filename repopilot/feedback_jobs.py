"""Durable, leased jobs for the independent feedback review worker."""
import hashlib
import json
import re
from uuid import UUID, uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

SCHEMA = """CREATE TABLE IF NOT EXISTS feedback_reviews (
    id UUID PRIMARY KEY, number BIGINT NOT NULL REFERENCES feedback(number), spec JSONB NOT NULL, signature TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    created TIMESTAMPTZ NOT NULL DEFAULT now(), token UUID, lease_until TIMESTAMPTZ, report JSONB,
    UNIQUE(number,signature))"""


def latest(db, number):
    return db.execute("""SELECT id,spec->>'expected' AS expected,spec->>'source' AS source,
        spec->>'quote' AS quote,report,CASE WHEN report IS NOT NULL THEN 'done'
        WHEN lease_until>now() THEN 'running' ELSE 'queued' END AS state
        FROM feedback_reviews WHERE number=%s ORDER BY created DESC LIMIT 1""", (number,)).fetchone()


def enqueue(db, number, data):
    item = db.execute("SELECT snapshot FROM feedback WHERE number=%s FOR UPDATE", (number,)).fetchone()
    if not item:
        raise HTTPException(404, "反馈不存在。")
    snapshot = item["snapshot"]
    category = snapshot["category"]
    attachments = snapshot["attachments"]
    spec = {"category": category, "ref": attachments.get("reviewRef", "")}
    if category == "answer":
        source, quote = data.get("source"), data.get("quote")
        if not isinstance(source, str) or not re.fullmatch(r"S[1-9]\d{0,5}", source):
            raise HTTPException(400, "请填写原回答的引用编号，例如 S1。")
        if not isinstance(quote, str) or "\x00" in quote or not quote.strip() or len(quote) > 1000:
            raise HTTPException(400, "请填写与该编号相邻的原文引句，最多 1000 字。")
        spec.update(source=source, quote=quote)
    elif category == "retrieval":
        path = data.get("expected")
        if (not isinstance(path, str) or "\x00" in path or not path.strip() or len(path) > 1000 or "\\" in path
                or any(p in ("", ".", "..") for p in path.split("/"))):
            raise HTTPException(400, "请填写完整的仓库相对路径。")
        spec["expected"] = path
    else:
        raise HTTPException(400, "此类型暂不支持复现。")
    if not spec["ref"]:
        raise HTTPException(422, "这条反馈缺少复现授权。请针对原回答重新提交反馈并勾选授权。")
    previous = latest(db, number)
    if previous and previous["state"] != "done":
        if any(previous[k] != spec.get(k) for k in ("expected","source","quote")):
            raise HTTPException(409, "已有评审进行中，请等待结果。")
        return previous
    signature = hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest()
    db.execute("""INSERT INTO feedback_reviews(id,number,spec,signature) VALUES (%s,%s,%s,%s)
        ON CONFLICT(number,signature) DO UPDATE SET created=now(),
        attempts=CASE WHEN feedback_reviews.report->>'retryable'='true' THEN 0 ELSE feedback_reviews.attempts END,
        report=CASE WHEN feedback_reviews.report->>'retryable'='true' THEN NULL ELSE feedback_reviews.report END,
        lease_until=NULL,token=NULL""", (uuid4(),number,Jsonb(spec),signature))
    return latest(db, number)


def claim(db):
    return db.execute("""UPDATE feedback_reviews SET token=%s,attempts=attempts+1,lease_until=now()+interval '3 minutes'
        WHERE id=(SELECT id FROM feedback_reviews WHERE report IS NULL
        AND (lease_until IS NULL OR lease_until<now()) ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING id,token,spec,attempts""", (uuid4(),)).fetchone()


def finish(db, data):
    try:
        job, token = UUID(data["id"]), UUID(data["token"])
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HTTPException(400, "任务编号无效。") from exc
    report = data.get("report")
    if not isinstance(report, dict) or any(not isinstance(report.get(k),str) or
            len(report[k]) > 4000 for k in ("original","replay","evidence")):
        raise HTTPException(400, "评审报告不完整。")
    row = db.execute("""UPDATE feedback_reviews SET report=%s WHERE id=%s AND token=%s
        AND (report IS NULL OR report=%s) RETURNING id""", (Jsonb(report),job,token,Jsonb(report))).fetchone()
    if not row:
        raise HTTPException(409, "任务已由其他执行器领取。")
    return {"saved": True}
