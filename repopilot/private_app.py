"""Authenticate browser sessions and dispatch requests to persistent private workspaces."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs
import os
from uuid import uuid4

from fastapi import FastAPI, Request
from redis.exceptions import RedisError
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import operations
from .browser_sessions import BrowserSessions, COOKIE, LIFETIME
from .database import Postgres
from .site_access import public_site
from .workspace import schema_name, workspace


def private_app(make_app, *, port):
    """Serve one isolated application state per invited account using the same PostgreSQL database."""
    origin = os.environ["PUBLIC_ORIGIN"]
    authority = public_site(origin)
    sessions = BrowserSessions(origin)
    form = (Path(__file__).resolve().parent.parent / "public/login.html").read_text(encoding="utf8")
    children = {}
    lock = asyncio.Lock()
    resources = AsyncExitStack()

    async def open_child(owner):
        """Enter the workspace lifespan before serving or recovering its jobs."""
        if owner in children:
            return children[owner]
        with workspace(owner):
            child = make_app(lambda: sum(app.state.chat_load() for key, app in children.items() if key != owner))
            await resources.enter_async_context(child.router.lifespan_context(child))
        children[owner] = child
        return child

    @asynccontextmanager
    async def lifespan(app):
        async with resources:
            resources.push_async_callback(sessions.redis.aclose)
            db = Postgres()
            resources.callback(db.close)
            app.state.registry = db
            db.execute("CREATE TABLE IF NOT EXISTS repopilot_accounts (login TEXT PRIMARY KEY, owner UUID NOT NULL UNIQUE)")
            # Recover admitted tasks after a restart even when their owners are offline.
            for owner, in db.execute("SELECT owner FROM repopilot_accounts"):
                await open_child(str(owner))
            yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def login_form(invalid=False):
        error = '<p role="alert">用户名或密码错误。</p>' if invalid else ""
        return HTMLResponse(form.replace("<!--login-error-->", error), status_code=401 if invalid else 200,
                            headers={"Cache-Control": "no-store", "Content-Security-Policy":
                                     "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"})

    @app.get("/login")
    async def show_login():
        return login_form()

    @app.post("/login")
    async def sign_in(request: Request):
        """Verify form credentials and replace the current browser's device session."""
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            return JSONResponse({"error": "请使用登录表单。"}, status_code=415)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                return JSONResponse({"error": "表单内容过长。"}, status_code=413)
            body.extend(chunk)
        try:
            fields = parse_qs(body.decode(), strict_parsing=True, max_num_fields=2, errors="strict")
            username, = fields["login"]
            password, = fields["password"]
        except (KeyError, ValueError):
            return login_form(True)
        if len(username.encode()) > 255:
            return login_form(True)
        token = await sessions.login(username, password)
        if not token:
            operations.event("auth.login_failed", outcome="failed", reason_code="invalid_credentials")
            return login_form(True)
        await sessions.revoke(request.cookies.get(COOKIE))
        operations.event("auth.login_succeeded", outcome="success")
        response = RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
        response.set_cookie(COOKIE, token, max_age=LIFETIME, secure=True, httponly=True, samesite="lax", path="/")
        return response

    @app.post("/logout")
    async def sign_out(request: Request):
        """Revoke only the requesting device before clearing its host-only cookie."""
        await sessions.revoke(request.cookies.get(COOKIE))
        response = RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    class Router:
        """Accept session-authenticated user requests and a health probe for the container runtime."""
        def __init__(self, app):
            self.inner = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return await self.inner(scope, receive, send)
            headers = dict(scope["headers"])
            host = headers.get(b"host", b"").decode("latin1").lower()
            db = app.state.registry
            if (scope["method"] == "GET" and scope["path"] == "/api/health" and
                    host in {f"127.0.0.1:{port}", f"localhost:{port}"}):
                db.execute("SELECT 1")
                return await JSONResponse({"status": "ok"})(scope, receive, send)
            if host != authority:
                return await JSONResponse({"error": "无效站点。"}, status_code=401)(scope, receive, send)
            method, path = scope["method"], scope["path"]
            if method not in {"GET", "HEAD"} and headers.get(b"origin") != origin.encode():
                return await JSONResponse({"error": "请求来源无效。"}, status_code=403)(scope, receive, send)
            try:
                if path in {"/login", "/logout"}:
                    return await self.inner(scope, receive, send)
                username = await sessions.identify(Request(scope).cookies.get(COOKIE))
            except (RedisError, OSError):
                return await JSONResponse({"error": "登录服务暂不可用。"}, status_code=503)(scope, receive, send)
            if not username:
                response = (RedirectResponse("/login", status_code=303) if path == "/" and method == "GET"
                            else JSONResponse({"error": "请重新登录。"}, status_code=401))
                response.headers["Cache-Control"] = "no-store"
                return await response(scope, receive, send)
            async with lock:
                row = db.execute("SELECT owner FROM repopilot_accounts WHERE login=?", (username,)).fetchone()
                if row is None:
                    with db:
                        owner = str(uuid4())
                        db.execute("INSERT INTO repopilot_accounts(login,owner) VALUES (?,?)", (username, owner))
                        db.execute("CREATE SCHEMA " + schema_name(owner))
                else:
                    owner = str(row[0])
                child = await open_child(owner)
            with workspace(owner):
                await child(scope, receive, send)

    app.add_middleware(Router)
    app.add_middleware(operations.RequestIds)
    return app
