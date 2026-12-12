"""Capture one explicitly selected object. The shared corpus stays on its origin."""
import asyncio
import gzip
import hashlib
import json
import time
import uuid

from .checklist import ChecklistService, index_signature
from .feedback_replay import authorized_turn
from .issue_checks import check
from .release import app_release
from .store import index_version


def schema(store):
    """Install delivery tracking without expiring legacy snapshots of unknown delivery status."""
    store.db.execute("""CREATE TABLE IF NOT EXISTS issue_corpora(
        digest TEXT PRIMARY KEY, contents BYTEA NOT NULL)""")
    store.db.execute("""CREATE TABLE IF NOT EXISTS issue_captures(
        ref TEXT PRIMARY KEY, signature TEXT NOT NULL, snapshot TEXT NOT NULL,
        digest TEXT REFERENCES issue_corpora(digest))""")
    store.db.execute("""CREATE TABLE IF NOT EXISTS issue_releases(
        ref TEXT PRIMARY KEY, signature TEXT NOT NULL)""")
    store.db.execute("""CREATE TABLE IF NOT EXISTS issue_attempts(
        ref TEXT REFERENCES issue_captures(ref) ON DELETE CASCADE, run TEXT, step TEXT,
        result TEXT, PRIMARY KEY(ref,run,step))""")
    store.db.execute("""CREATE TABLE IF NOT EXISTS issue_delivery(
        ref TEXT PRIMARY KEY REFERENCES issue_captures(ref) ON DELETE CASCADE,
        created DOUBLE PRECISION NOT NULL, expires DOUBLE PRECISION, attempts INTEGER NOT NULL)""")


def delivered(store, ref):
    """A valid receipt or authenticated investigation confirms delivery even after a lost response."""
    with store.db:
        store.db.execute("UPDATE issue_delivery SET expires=NULL WHERE ref=?", (ref,))


def expire_pending(store, now=None):
    """Release unacknowledged snapshots after a day. Keep acknowledged and shared data intact."""
    cutoff = time.time() if now is None else now
    with store.db:
        rows = store.db.execute("SELECT ref FROM issue_delivery WHERE expires<=? LIMIT 100", (cutoff,)).fetchall()
        for ref, in rows:
            if store.db.execute("DELETE FROM issue_delivery WHERE ref=? AND expires<=?", (ref, cutoff)).rowcount:
                _remove(store, ref, released=False)


def get_turn(store, ref):
    item = authorized_turn(store, ref)
    if not item:
        raise ValueError("关联回答已删除或授权已过期。")
    rid, original = item
    obj = {k: original[k] for k in ("question", "answer", "trace", "sources", "evidenceSnapshot",
           "appRelease", "repoSha", "indexVersion", "versionInferred") if k in original}
    repo = store.get(rid) or {"id": rid}
    files = store.files(rid) if repo.get("sha") == obj.get("repoSha") and not obj.get("versionInferred") else []
    if files and index_version(repo["sha"], files) != obj.get("indexVersion"):
        files = []
    obj["kind"] = "turn"
    return {**repo, "sha": obj.get("repoSha")}, obj, files


def freeze_context(store, ref, obj):
    """Copy only pre-turn input and eligible history on explicit opt-in. Never freeze provider credentials."""
    from .chat_history import ChatHistory
    chat = store._one("SELECT repo,session_id,payload FROM chats WHERE id=?", (int(ref.split(".")[0]),))
    if not chat or not store.has_table("chat_runs"):
        return None
    run = store._one("SELECT request FROM chat_runs WHERE id=? AND repo=? AND session_id=?",
                     (json.loads(chat["payload"]).get("runId"), chat["repo"], chat["session_id"]))
    if not run:
        return None
    req = json.loads(run["request"])
    if req.get("indexVersion") != obj.get("indexVersion") or req.get("historyUntil", 0) >= int(ref.split(".")[0]):
        return None
    keys = ("effectiveQuestion", "recent", "summary", "handoff", "contextPolicy", "budget", "previousSummary",
            "lastInvestigation", "archive", "historyUntil", "documentTypes", "documentContract", "composeFinal")
    context = {k:req[k] for k in keys if k in req}
    history = ChatHistory(store, chat["repo"], chat["session_id"], req.get("historyUntil", 0))
    turns = []
    size = len(json.dumps(context, ensure_ascii=False).encode())
    after = 0
    columns = ("question", "answer", "repoSha", "indexVersion", "investigationRecord", "continuationState", "sources")
    projection = ",".join(store.field("payload", key) for key in columns)
    while after < history.params[2]:
        batch = store.db.execute(f"SELECT id,{projection} FROM chats WHERE {history.where} AND id>? ORDER BY id LIMIT 32",
                                 (*history.params, after)).fetchall()
        if not batch:
            break
        for tid, q, a, sha, version, investigation, handoff, sources in batch:
            turn = dict(question=q, answer=a, repoSha=sha, indexVersion=version,
                        investigationRecord=json.loads(investigation) if investigation else None,
                        continuationState=json.loads(handoff) if handoff else None,
                        sources=[{k:s.get(k) for k in ("id","path","start","end")} for s in json.loads(sources or "[]")])
            size += len(json.dumps(turn, ensure_ascii=False).encode())
            turns.append((tid, turn))
            after = tid
        if size > 2_000_000:
            break
    if size > 2_000_000:
        raise ValueError("历史记录超过 2 MB，请取消历史复现后使用单题盲测。")
    return {**context, "turns": turns}


def capture(store, data):
    """Freeze the authorized scope. Identical retries extend only a pending delivery window."""
    policy = data["consent"]
    spec = data["attachments"]
    ref = data["requestId"]
    signature = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    with store.db:
        schema(store)
        now = time.time()
        existing = store._one("""SELECT signature FROM issue_captures WHERE ref=? UNION ALL
                              SELECT signature FROM issue_releases WHERE ref=?""", (ref,ref))
        if existing:
            if existing["signature"] != signature:
                raise ValueError("反馈编号对应的对象或授权已改变。")
            store.db.execute("""UPDATE issue_delivery SET attempts=attempts+1, expires=?
                WHERE ref=? AND expires IS NOT NULL""", (now+86400, ref))
            return
        if spec.get("reviewRef"):
            repo, obj, files = get_turn(store, spec["reviewRef"])
            if data.get("includeContext") and policy["model"]:
                obj["replayContext"] = freeze_context(store, spec["reviewRef"], obj)
        elif policy["target"] == "checklist":
            repo = store.get(spec.get("project"))
            if not repo:
                raise ValueError("关联项目已删除。")
            plan = ChecklistService(store)._read(repo["id"])
            if not plan or spec.get("version", "").split(" · ")[:3] != [
                    plan["sha"], plan["id"], "revision " + str(plan["revision"])]:
                raise ValueError("清单已更新，请重新选择反馈对象。")
            parts = spec["version"].split(" · ")
            tasks = [t for t in plan["tasks"] if len(parts) == 3 or t["id"] == parts[3]]
            if len(parts) > 4 or (len(parts) == 4 and len(tasks) != 1):
                raise ValueError("无法定位所选清单条目。")
            obj = {"kind": "checklist", "tasks": tasks, "method":plan.get("method"), "appRelease": plan.get("appRelease"),
                   "taskId": parts[3] if len(parts) == 4 else None,
                   "introduction": plan.get("introduction", "") if len(parts) == 3 else ""}
            files = store.files(repo["id"])
            if index_signature(repo, files) != plan["indexSignature"]:
                files = []
            repo = {**repo, "sha": plan["sha"]}
        else:
            return
        # The diagnostic report must honor the same version selection as the submitted preview.
        obj["appRelease"] = spec.get("appRelease")
        digest = None
        if files:
            digest = index_version(repo["sha"], files)
            if not store._one("SELECT digest FROM issue_corpora WHERE digest=?", (digest,)):
                blob = gzip.compress(json.dumps(files, ensure_ascii=False).encode(), compresslevel=3)
                store.db.execute("INSERT INTO issue_corpora VALUES (?,?) ON CONFLICT DO NOTHING", (digest, blob))
        snapshot = {"repo": {k: repo[k] for k in ("sha","id","description","url","demo","indexVersion") if k in repo},
                    "object": obj, "consent": policy, "spec": {"category": data["category"],
                    "description": data["description"], "expected": spec.get("expected",""), "sentence": spec.get("sentence","")}}
        store.db.execute("INSERT INTO issue_captures VALUES (?,?,?,?)",
                         (ref, signature, json.dumps(snapshot, ensure_ascii=False), digest))
        store.db.execute("INSERT INTO issue_delivery VALUES (?,?,?,1)", (ref, now, now+86400))


def load_capture(store, ref):
    row = store._one("""SELECT snapshot,contents FROM issue_captures LEFT JOIN issue_corpora USING(digest)
                      WHERE ref=?""", (ref,))
    if not row:
        raise ValueError("本机缺少该反馈的冻结对象。")
    files = json.loads(gzip.decompress(bytes(row["contents"]))) if row["contents"] else []
    return json.loads(row["snapshot"]), files


def discard(store, ref):
    """Retain a tombstone for explicit releases so stale retries cannot re-create a capture."""
    with store.db:
        _remove(store, ref, released=True)


def _remove(store, ref, *, released):
    """Remove an object and unreferenced corpus inside the caller's transaction."""
    row = store._one("SELECT digest,signature FROM issue_captures WHERE ref=?", (ref,))
    if row and released:
        store.db.execute("INSERT INTO issue_releases VALUES (?,?) ON CONFLICT DO NOTHING",(ref,row["signature"]))
    store.db.execute("DELETE FROM issue_delivery WHERE ref=?", (ref,))
    store.db.execute("DELETE FROM issue_attempts WHERE ref=?", (ref,))
    store.db.execute("DELETE FROM issue_captures WHERE ref=?", (ref,))
    if row and row["digest"]:
        store.db.execute("""DELETE FROM issue_corpora WHERE digest=? AND NOT EXISTS
            (SELECT 1 FROM issue_captures WHERE digest=?)""", (row["digest"], row["digest"]))


async def inspect_issue(store, body, documents=None):
    """Return a local diagnosis or spend a single authorized run slot for the selected replay mode."""
    action = body["action"]
    if action == "issue-history":
        repo, obj, files = get_turn(store, body.get("ref"))
        return {**check(repo, obj, files, body), "runnerRelease": app_release()}
    ref = str(uuid.UUID(body["capture"]))
    schema(store)
    if action == "issue-forget":
        discard(store, ref)
        return {"released": True}
    if action in {"issue-inspect", "issue-stage", "issue-run"}:
        delivered(store, ref)
    snapshot, files = load_capture(store, ref)
    repo, obj, spec = snapshot["repo"], snapshot["object"], snapshot["spec"]
    if action == "issue-inspect":
        return {**check(repo, obj, files, spec), "runnerRelease": app_release()}
    if action not in {"issue-stage","issue-run"} or not snapshot["consent"]["model"]:
        raise ValueError("此反馈未授权模型运行。")
    run = str(uuid.UUID(body["run"]))
    if not snapshot["consent"]["regression"]:
        # One slot per authorized action, including retries with a fresh investigation ID.
        previous = store._one("SELECT result FROM issue_attempts WHERE ref=? AND step=? LIMIT 1", (ref, action))
        if previous:
            return json.loads(previous["result"]) if previous["result"] else {"verdict":"unknown","reason":"本次授权已使用。"}
        run = ref
    old = store._one("SELECT result FROM issue_attempts WHERE ref=? AND run=? AND step=?", (ref,run,action))
    if old:
        return json.loads(old["result"]) if old["result"] else {"verdict":"unknown","reason":"上次执行未完成，预算已保留。"}
    with store.db:
        inserted = store.db.execute("INSERT INTO issue_attempts VALUES (?,?,?,NULL) ON CONFLICT DO NOTHING",
                                    (ref,run,action)).rowcount
    if not inserted:
        return {"verdict":"unknown","reason":"同一验证已在执行。"}
    from .issue_playback import playback
    try:
        async with asyncio.timeout(150):
            result = await playback(action, repo, obj, files, spec, documents=documents)
    except (TimeoutError, ValueError, KeyError, TypeError, IndexError, OSError) as exc:
        result = {"verdict":"unknown", "reason": "回放无法完成：" + type(exc).__name__}
    if action == "issue-run" and obj.get("kind") == "turn":
        result["mode"] = "contextual" if "replayContext" in obj else "blind"
    result["release"] = app_release()
    with store.db:
        store.db.execute("UPDATE issue_attempts SET result=? WHERE ref=? AND run=? AND step=?",
                         (json.dumps(result, ensure_ascii=False), ref, run, action))
    return result
