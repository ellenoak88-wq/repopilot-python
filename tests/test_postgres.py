"""Real engine tests. Each case owns a new PostgreSQL schema, never the caller's tables."""
from contextlib import closing
import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from repopilot.store import Store
from repopilot.hybrid import HybridRetrieval
from repopilot.sections import SectionService, SectionConflict
from repopilot.migrate_pg import migrate, install_schema
from repopilot.export_corpus import copy_postgres_corpus
from test_hybrid import FakeEmbedder, FILES, META


@pytest.fixture
def pg(monkeypatch):
    dsn = os.getenv('REPOPILOT_TEST_PG_DSN')
    if not dsn:
        pytest.skip('set REPOPILOT_TEST_PG_DSN to run PostgreSQL integration tests')
    schema = sql.Identifier('rgtest_'+uuid.uuid4().hex)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(schema))
        monkeypatch.setenv('DATABASE_URL', make_conninfo(dsn, options='-csearch_path='+schema.as_string(admin)))
        try:
            yield
        finally:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(schema))


async def test_import_and_use_live_data(pg, tmp_path):
    src = tmp_path/'legacy.db'
    rid = META['id']
    with closing(Store(src)) as old:
        install_schema(old)
        mixed = FILES + [dict(path="assets/config.json", content='{"version":2}'),
                         dict(path="Zulu/setup.py", content="value = 3")]
        repo = old.save_repository(META, mixed)
        sid = old.default_session(rid)['id']
        with old.db:
            old.db.execute("INSERT INTO upstream_checks VALUES (?,?,?,?,?,?)", (rid, repo['indexVersion'], 'head', 'tag', 'today', ''))
            old.db.execute("INSERT INTO update_notes VALUES (?,?,?,?,?,?,?)", (rid, 'base', 'head', 'summary', 5, 'claim', 1))
            old.db.execute("INSERT INTO update_dismissals VALUES (?,?,?)", (sid, 'base', 'head'))
        state = {'topic':'启动'}
        first = old.add_chat(rid, dict(question='怎么启动？', answer='运行 python。', continuationState=state), sid)
        # Retired tables in a legacy backup must not block migration of chats and indexes.
        with old.db:
            old.db.execute("CREATE TABLE wiki_pages (title TEXT)")
            old.db.execute("INSERT INTO wiki_pages VALUES ('旧专题')")
        await HybridRetrieval(old, FakeEmbedder()).build(repo)
    counts = migrate(src)
    assert counts and counts['routed_vector_batches']
    assert migrate(src) is None
    with closing(Store()) as live:
        assert not live.has_table('wiki_pages')
        assert live.get(rid) == repo
        assert live._one("SELECT remote_sha FROM upstream_checks WHERE repo=?", (rid,)) == {'remote_sha': 'head'}
        assert live._one("SELECT ahead FROM update_notes WHERE repo=?", (rid,)) == {'ahead': 5}
        assert live._one("SELECT head FROM update_dismissals WHERE session_id=?", (sid,)) == {'head': 'head'}
        assert [f["path"] for f in live.files(rid)] == sorted(f["path"] for f in mixed)
        assert live.default_session(rid)['id'] == sid
        assert live.sessions(rid)[0]['messageCount'] == 1
        assert live.context_history(rid,sid,repo['indexVersion'],4)[0]['continuationState'] == state
        assert live.history(rid,sid)[0]['id'] == first['id']
        assert live.add_chat(rid,{'question':'next'},sid)['id'] > first['id']
        sections = SectionService(live)
        sections.create('示例')
        with pytest.raises(SectionConflict):
            sections.create('示例')
        assert sections.list()[0]['repoCount'] == 0
        h = HybridRetrieval(live,FakeEmbedder())
        assert h.status(repo)['state'] == 'ready'
        result = await h.retrieve(repo,live.chunks(rid),'怎么启动')
        assert result['actual'] == 'hybrid' and result['items'][0]['path'] == 'README.md'
        with closing(Store(':memory:')) as offline:
            HybridRetrieval(offline,FakeEmbedder())
            copy_postgres_corpus(offline.db,rid)
            assert offline.files(rid) == live.files(rid)
            assert offline._one('SELECT count(*) AS n FROM chats') == {'n': 0}
            assert offline._one('SELECT vectors FROM routed_vector_batches') == live._one('SELECT vectors FROM routed_vector_batches')


def test_refuses_populated_target(pg,tmp_path):
    src = tmp_path/'legacy.db'
    with closing(Store(src)) as old:
        old.save_repository(META,FILES)
    with closing(Store()) as live:
        live.save_repository(dict(META,id='keep'),FILES)
        with pytest.raises(ValueError,match='目标库已有'):
            migrate(src)
        assert [r['id'] for r in live.list()] == ['keep']


def test_import_error_rolls_back(pg,tmp_path):
    src = tmp_path/'legacy.db'
    with closing(Store(src)) as old:
        old.save_repository(META,FILES)
        with old.db:
            old.db.execute('UPDATE files SET content=?',('unsupported\x00text',))
    with pytest.raises((ValueError, psycopg.Error)):
        migrate(src)
    with closing(Store()) as live:
        assert live.list() == []
    with closing(Store(src)) as old, old.db:
        old.db.execute('UPDATE files SET content=?',('fixed',))
    result = migrate(src)
    assert result and result['files'] == 2

async def test_private_workspaces_across_api_worker_and_restart(pg, monkeypatch, tmp_path):
    """Two accounts may import and delete the same source independently, including durable SSE runs."""
    import asyncio
    import httpx
    from conftest import DEMO
    from repopilot import scheduled
    from repopilot.server import create_app
    from repopilot.workspace import schema_name

    import bcrypt
    import jwt
    from repopilot.browser_sessions import COOKIE, AUDIENCE
    from time import time

    redis_url = os.getenv("REPOPILOT_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("set REPOPILOT_TEST_REDIS_URL to test revocable browser sessions")
    passwords = tmp_path / "htpasswd"
    hashed = bcrypt.hashpw(b"test-pass", bcrypt.gensalt(rounds=4))
    passwords.write_bytes(b"alice:" + hashed + b"\nbob:" + hashed + b"\n")
    monkeypatch.setenv("AUTH_REDIS_URL", redis_url)
    monkeypatch.setenv("REPOPILOT_PASSWORD_FILE", str(passwords))
    site = "https://private.test"
    secret = "12" * 32
    monkeypatch.setenv("PUBLIC_ORIGIN", site)
    monkeypatch.setenv("REPOPILOT_JWT_SECRET", secret)
    monkeypatch.setenv("REPOPILOT_PRIVATE_WORKSPACES", "1")
    monkeypatch.setenv("REPOPILOT_WEB_POOL_SIZE", "1")
    monkeypatch.setenv("CHAT_MAX_CONCURRENT", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    for name in ("DISCOVERY_REDIS_URL", "SESSION_REDIS_URL"):
        monkeypatch.setenv(name, "")
    sent = []
    monkeypatch.setattr(scheduled.app, "send_task", lambda name, **kw: sent.append((name, kw)))

    async def importer(value, progress):
        return DEMO

    async def agent(**kwargs):
        return {"answer": "private answer", "sources": [], "trace": []}

    monkeypatch.setattr("repopilot.agent.ask_agent", agent)
    async def login(client, name):
        client.cookies.clear()
        response = await client.post("/login", data={"login":name,"password":"test-pass"}, headers={"origin":site})
        assert response.status_code == 303
        assert all(flag in response.headers["set-cookie"] for flag in ("Secure", "HttpOnly", "SameSite=lax", "Path=/"))
        token = response.cookies[COOKIE]
        client.cookies.clear()
        return {"cookie": COOKIE + "=" + token, "origin": site}

    owners = set()
    rid = DEMO["meta"]["id"]
    try:
        app = create_app(importer=importer, embedder=FakeEmbedder())
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=site) as c:
            assert (await c.get("/")).headers["location"] == "/login"
            assert (await c.get("/login")).status_code == 200
            assert (await c.post("/login", data={"login":"alice","password":"wrong"}, headers={"origin":site})).status_code == 401
            assert (await c.post("/login", data={"login":"alice","password":"test-pass"})).status_code == 403
            alice = await login(c, "alice")
            second = await login(c, "alice")
            bob = await login(c, "bob")
            assert (await c.post("/logout", headers={**second, "origin":"https://another.test"})).status_code == 403
            assert (await c.post("/logout", headers=second)).status_code == 303
            assert (await c.get("/api/repos", headers=second)).status_code == 401
            assert (await c.get("/api/repos", headers=alice)).status_code == 200
            token = alice["cookie"].split("=", 1)[1]
            claims = jwt.decode(token, bytes.fromhex(secret), algorithms=["HS256"], audience=AUDIENCE, issuer=site)
            for changes, key in (({"exp":int(time())-1}, secret), ({"aud":"other"}, secret), ({}, "ab"*32)):
                invalid = jwt.encode({**claims, **changes},bytes.fromhex(key),algorithm="HS256")
                assert (await c.get("/api/repos", headers={"cookie":COOKIE+"="+invalid})).status_code == 401
            assert (await c.get("/api/repos", headers={"x-authenticated-user":"alice"})).status_code == 401
            assert (await c.get("/api/repos", headers={**alice,"host":"localhost:3211"})).status_code == 401
            for identity in (alice, bob):
                res = await c.post("/api/import", headers=identity, json={"url":rid})
                assert res.status_code == 202, res.text
                job = "/api/jobs/" + res.json()["id"]
                for _ in range(100):
                    status = (await c.get(job, headers=identity)).json()
                    if status["state"] != "running":
                        break
                    await asyncio.sleep(.02)
                assert status["state"] == "done", status
                assert (await c.get(job, headers=bob if identity is alice else alice)).status_code == 404
            registry = app.state.registry
            accounts = dict(registry.execute("SELECT login,owner FROM repopilot_accounts"))
            owners.update(accounts.values())
            params = {"repo": rid}
            sid = (await c.post("/api/sessions/create", headers=alice, json={**params,"title":"alice-only"})).json()["id"]
            run = str(uuid.uuid4())
            body = {**params, "sessionId":sid, "runId":run, "question":"secret"}
            query = {**params,"session":sid,"run":run}
            assert (await c.post("/api/chat/runs", headers=alice, json=body)).status_code == 202
            manager = app.state.workspaces
            assert manager.pool.size == 1
            bob_job = {**params, "runId":str(uuid.uuid4()), "question":"second account"}
            assert (await c.post("/api/chat/runs", headers=bob, json=bob_job)).status_code == 429
            for _ in range(100):
                if sent:
                    break
                await asyncio.sleep(.02)
            name, options = sent.pop()
            assert name == "repopilot.run_chat" and options["kwargs"] == {"owner":str(accounts["alice"])}
            for path in ("/api/chat/run", "/api/chat/run/events"):
                assert (await c.get(path, params=query, headers=bob)).status_code == 404
            assert (await c.post("/api/chat/run/action", headers=bob, json={**body,"action":"stop"})).status_code == 404
            await asyncio.to_thread(scheduled.run_chat, run, owner=str(accounts["bob"]))
            assert (await c.get("/api/chat/run", headers=alice, params=query)).json()["run"]["state"] == "queued"
            await asyncio.to_thread(scheduled.run_chat, *options["args"], **options["kwargs"])
            assert (await c.get("/api/chat/run", headers=alice, params=query)).json()["run"]["state"] == "done"
            assert (await c.get("/api/chat/run/events", headers=alice, params=query)).status_code == 200
            assert registry.execute(f"SELECT count(*) FROM {manager.pool.slots}").fetchone()[0] == 0
            response = await c.post("/api/chat/runs", headers=bob, json=bob_job)
            assert response.status_code == 202
            control = {**bob_job, "sessionId":response.json()["sessionId"]}
            for action, slots in (("pause",0), ("resume",1), ("stop",0)):
                assert (await c.post("/api/chat/run/action", headers=bob, json={**control,"action":action})).status_code == 200
                assert registry.execute(f"SELECT count(*) FROM {manager.pool.slots}").fetchone()[0] == slots
            assert (await c.post("/api/sessions/delete", headers=bob, json=body)).status_code == 404
            assert (await c.post("/api/repos/delete", headers=bob,
                                 json={**params,"indexVersion":status["repo"]["indexVersion"]})).status_code == 200
        app = create_app(importer=importer, embedder=FakeEmbedder())
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=site) as c:
            manager = app.state.workspaces
            assert not manager.mounted
            async with manager.use(str(accounts["alice"])):
                await manager.evict(float("inf"))
                assert len(manager.mounted) == 1
            await manager.evict(float("inf"))
            assert not manager.mounted
            for who, code in ((alice,200),(bob,404)):
                assert (await c.get("/api/repo", headers=who, params={"id":rid,"session":sid})).status_code == code
            # Leave one durable run queued without an HTTP client during the next startup.
            from repopilot.chat_runs import ChatRuns
            recovery_id = str(uuid.uuid4())
            async with manager.use(str(accounts["alice"])) as child:
                runs = ChatRuns(child.state.store, initialize=False)
                runs.start(recovery_id, rid, sid, dict(question="recover", model="test", effort="default",
                           repoSha="test", indexVersion="fixture", mode="investigate"))
            passwords.write_bytes(b"bob:" + hashed + b"\n")
            assert (await c.get("/api/repos", headers=alice)).status_code == 401
            assert (await c.get("/api/repos", headers=bob)).status_code == 200
        sent.clear()
        app = create_app(importer=importer, embedder=FakeEmbedder())
        async with app.router.lifespan_context(app):
            app.state.registry.execute(f"UPDATE {schema_name(str(accounts['alice']))}.chat_runs SET dispatch_after=0")
            for _ in range(120):
                if sent:
                    break
                await asyncio.sleep(.02)
            assert sent and sent[0][1]["args"] == [recovery_id]
            assert set(app.state.workspaces.mounted) == {str(accounts["alice"])}
    finally:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
            if conn.execute("SELECT to_regclass('repopilot_accounts')").fetchone()[0]:
                owners.update(row[0] for row in conn.execute("SELECT owner FROM repopilot_accounts"))
            for owner in owners:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema_name(str(owner)))))
