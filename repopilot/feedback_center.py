"""Independent, single-worker feedback inbox. No dependency on RepoPilot project data."""
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from psycopg.rows import DictRow, dict_row
from starlette.concurrency import run_in_threadpool
from psycopg.types.json import Jsonb

from . import feedback_jobs, telemetry
from .feedback import CATEGORIES, MAX_BYTES, review_authorized, validate_submission

STATIC = Path(__file__).with_name("feedback_ui")
STATES = ("open", "active", "closed")


def connect():
    return psycopg.Connection[DictRow].connect(connect_timeout=5, row_factory=dict_row)


@asynccontextmanager
async def lifespan(_app):
    if not os.environ.get("FEEDBACK_ADMIN_PASSWORD"):
        raise RuntimeError("请先设置 FEEDBACK_ADMIN_PASSWORD。")
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS feedback (
            number BIGSERIAL PRIMARY KEY, request_id UUID UNIQUE NOT NULL, snapshot JSONB NOT NULL,
            category TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', note TEXT NOT NULL DEFAULT '',
            revision INTEGER NOT NULL DEFAULT 1, created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        db.execute("""ALTER TABLE feedback
            ADD COLUMN IF NOT EXISTS issue TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS regression TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS fixed_in TEXT NOT NULL DEFAULT ''""")
        db.execute("CREATE INDEX IF NOT EXISTS feedback_issue ON feedback(issue, number DESC) WHERE issue <> ''")
        db.execute(feedback_jobs.SCHEMA)
        db.execute("CREATE INDEX IF NOT EXISTS feedback_inbox ON feedback(state, number DESC)")
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
basic = HTTPBasic(auto_error=False)
# This Compose service runs one worker. Only the immediate peer is trusted.
buckets: dict[tuple[str, str], int] = {}
minute = -1


def throttle(request, action, limit):
    global minute
    current = int(time.monotonic() // 60)
    if current != minute:
        buckets.clear()
        minute = current
    key = (request.client.host if request.client else "", action)
    if buckets.get(key, 0) >= limit or (key not in buckets and len(buckets) >= 10000):
        raise HTTPException(429, "请求过于频繁，请稍后重试。")
    buckets[key] = buckets.get(key, 0) + 1


async def admin(request: Request, credentials: HTTPBasicCredentials | None = Depends(basic)):
    if credentials:
        user_ok = secrets.compare_digest(credentials.username.encode(), os.getenv("FEEDBACK_ADMIN_USER", "admin").encode())
        pass_ok = secrets.compare_digest(credentials.password.encode(), os.environ["FEEDBACK_ADMIN_PASSWORD"].encode())
        if user_ok and pass_ok:
            return
    throttle(request, "login", 30)
    raise HTTPException(401, "管理员登录", headers={"WWW-Authenticate": 'Basic realm="RepoPilot Feedback"'})


@app.middleware("http")
async def headers(request, call_next):
    response = await call_next(request)
    response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", "Content-Security-Policy":
        "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"})
    return response


async def payload(request):
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise HTTPException(415, "请使用 JSON。")
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > MAX_BYTES:
            raise HTTPException(413, "反馈过大。")
        raw.extend(part)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "JSON 格式无效。") from exc
    if not isinstance(value, dict):
        raise HTTPException(400, "请提交对象。")
    return value


@app.get("/health")
def health():
    with connect() as db:
        db.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/api/feedback")
async def submit(request: Request):
    throttle(request, "submit", 30)
    data = await payload(request)
    try:
        validate_submission(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with telemetry.operation("feedback.persist"):
        return await run_in_threadpool(save_submission, data)


def save_submission(data):
    with connect() as db:
        created = db.execute("""INSERT INTO feedback(request_id,snapshot,category) VALUES (%s,%s,%s)
            ON CONFLICT (request_id) DO NOTHING RETURNING number""",
            (data["requestId"], Jsonb(data), data["category"])).fetchone()
        if created:
            return created
        saved = db.execute("SELECT number,snapshot FROM feedback WHERE request_id=%s", (data["requestId"],)).fetchone()
        if not saved or saved["snapshot"] != data:
            raise HTTPException(409, "提交编号冲突。")
        return {"number": saved["number"]}


@app.get("/admin/feedback", dependencies=[Depends(admin)])
def page():
    return FileResponse(STATIC / "index.html")


@app.get("/admin/assets/{name}", dependencies=[Depends(admin)])
def asset(name: str):
    if name not in {"admin.js", "admin.css"}:
        raise HTTPException(404)
    return FileResponse(STATIC / name)


def normalize_issue(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    repo = r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)"
    issue = (re.fullmatch(r"https://github\.com/" + repo + r"/issues/([1-9][0-9]*)/?", value, re.I)
             or re.fullmatch(repo + r"#([1-9][0-9]*)", value))
    if not issue:
        raise ValueError("请填写 GitHub Issue 地址或 owner/repo#编号。")
    return issue[1].lower() + "#" + issue[2]


@app.get("/admin/api/feedback", dependencies=[Depends(admin)])
def inbox(state: str = "open", category: str = "", project: str = "", before: int = 0, issue: str = ""):
    if state not in (*STATES, "") or category not in (*CATEGORIES, "") or len(project) > 256:
        raise HTTPException(400, "筛选无效。")
    try:
        issue = normalize_issue(issue)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with connect() as db:
        rows = db.execute("""SELECT number,category,state,issue,created_at, left(snapshot->>'description',120) AS description,
            snapshot->'attachments'->>'project' AS project FROM feedback
            WHERE (%s='' OR state=%s) AND (%s='' OR category=%s) AND (%s=0 OR number<%s)
            AND (%s='' OR strpos(lower(snapshot->'attachments'->>'project'),lower(%s))>0)
            AND (%s='' OR issue=%s)
            ORDER BY number DESC LIMIT 51""", (state,state,category,category,before,before,project,project,issue,issue)).fetchall()
        count = db.execute("SELECT count(*) AS count FROM feedback WHERE state='open'").fetchone()
        return {"items": rows[:50], "more": len(rows)>50, "pending": count["count"] if count else 0}


@app.get("/admin/api/feedback/{number}", dependencies=[Depends(admin)])
def detail(number: int):
    with connect() as db:
        row = db.execute("SELECT number,category,state,note,issue,regression,fixed_in,revision,created_at,snapshot FROM feedback WHERE number=%s", (number,)).fetchone()
        if not row:
            raise HTTPException(404, "反馈不存在。")
        row["review"] = feedback_jobs.latest(db, number)
        base = os.getenv("JAEGER_UI_URL", "").rstrip("/")
        tid = row["snapshot"]["attachments"].get("traceId", "")
        if base.startswith(("http://", "https://")) and re.fullmatch(r"[0-9a-f]{32}", tid):
            row["traceUrl"] = f"{base}/trace/{tid}"
        return row


@app.post("/admin/api/feedback/{number}", dependencies=[Depends(admin)])
async def update(number: int, request: Request):
    data = await payload(request)
    if data.get("category") not in CATEGORIES or data.get("state") not in STATES or type(data.get("revision")) is not int:
        raise HTTPException(400, "处理状态、类型或版本无效。")
    note = data.get("note")
    if not isinstance(note,str) or len(note)>4000 or "\x00" in note or (data["state"]=="closed" and not note.strip()):
        raise HTTPException(400, "请填写有效的处理备注，关闭时须记录结论。")
    for field, limit in (("issue", 512), ("regression", 2000), ("fixed_in", 160)):
        if field not in data:
            continue
        value = data[field]
        if not isinstance(value, str) or len(value) > limit or "\x00" in value:
            raise HTTPException(400, "工程跟踪字段无效或过长。")
        data[field] = value.strip()
    if "issue" in data:
        try:
            data["issue"] = normalize_issue(data["issue"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return await run_in_threadpool(save_update, number, data)


def save_update(number, data):
    with connect() as db:
        result = db.execute("""UPDATE feedback SET category=%s,state=%s,note=%s,
            issue=COALESCE(%s,issue),regression=COALESCE(%s,regression),fixed_in=COALESCE(%s,fixed_in),revision=revision+1
            WHERE number=%s AND revision=%s RETURNING revision""",
            (data["category"],data["state"],data["note"],data.get("issue"),data.get("regression"),data.get("fixed_in"),number,data["revision"])).fetchone()
        if not result:
            raise HTTPException(409, "反馈已变更，请重新打开后处理。")
        return result


def run_job(fn, *args):
    with connect() as db:
        return fn(db, *args)


@app.post("/admin/api/feedback/{number}/review", dependencies=[Depends(admin)])
async def review(number: int, request: Request):
    if not os.getenv("FEEDBACK_REVIEW_KEY"):
        raise HTTPException(503, "尚未配置复现执行器。")
    return await run_in_threadpool(run_job, feedback_jobs.enqueue, number, await payload(request))


@app.post("/internal/reviews/{action}")
async def review_worker(action: str, request: Request):
    if not review_authorized(request.headers.get("x-review-key")):
        raise HTTPException(403, "执行器凭据无效。")
    if action == "claim":
        return await run_in_threadpool(run_job, feedback_jobs.claim)
    if action == "finish":
        return await run_in_threadpool(run_job, feedback_jobs.finish, await payload(request))
    raise HTTPException(404)


telemetry.install(app, "repopilot-feedback")
