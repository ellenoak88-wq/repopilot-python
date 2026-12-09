"""Freeze an authorized corpus locally; blind runs receive no expected evidence."""
import asyncio
import gzip
import json

from .feedback_replay import authorized_turn
from .models import select_model
from .release import app_release
from .store import index_version


def locations(result):
    items = (result.get("evidenceSnapshot") or {}).get("retrieved")
    if not isinstance(items, list):
        raise ValueError("原回答缺少检索证据记录。")
    return [{k: item.get(k) for k in ("path", "start", "end", "tool")} for item in items]


def freeze(store, body):
    item = authorized_turn(store, body.get("ref"))
    if not item:
        raise ValueError("授权回答不可用，请从原回答重新提交反馈。")
    rid, turn = item
    if not body.get("question") or turn.get("question") != body["question"]:
        raise ValueError("请提交未经修改的原问题并勾选复现授权。")
    repo = store.get(rid)
    version = turn.get("indexVersion")
    if not repo or turn.get("versionInferred") or turn.get("repoSha") != repo["sha"] or version != repo["indexVersion"]:
        raise ValueError("原始仓库快照不可用，无法冻结用例。")
    files = store.files(rid)
    if index_version(repo["sha"], files) != version:
        raise ValueError("快照校验失败。")
    content = next((f["content"] for f in files if f["path"] == body.get("path")), None)
    start, end = body.get("start"), body.get("end")
    lines = content.split("\n") if content is not None else []
    if type(start) is not int or type(end) is not int or not 1 <= start <= end <= len(lines) or end-start >= 100:
        raise ValueError("请核对文件路径及起止行号，最多保存 100 行。")
    quote = "\n".join(lines[start-1:end])
    if not quote.strip() or len(quote) > 9000:
        raise ValueError("请选取有内容且不超过 9000 字的目标片段。")
    hits = locations(turn)
    with store.db:
        store.db.execute("""CREATE TABLE IF NOT EXISTS regression_corpora (
            repo TEXT, version TEXT, metadata TEXT NOT NULL, contents BYTEA NOT NULL, PRIMARY KEY(repo,version))""")
        if not store._one("SELECT version FROM regression_corpora WHERE repo=? AND version=?", (rid,version)):
            store.db.execute("""INSERT INTO regression_corpora VALUES (?,?,?,?) ON CONFLICT DO NOTHING""",
                (rid, version, json.dumps({k:repo[k] for k in ("id","sha","url","demo") if k in repo}),
                 gzip.compress(json.dumps(files,ensure_ascii=False).encode(),compresslevel=3)))
    return {"input":{"repo":rid,"version":version,"question":turn["question"],"model":turn.get("model"),
                     "effort":turn.get("effort")},
            "sha":repo["sha"],"originalRelease":turn.get("appRelease"),"original":hits,"quote":quote}


async def blind_run(store, body, agent, documents):
    if set(body) != {"repo","version","question","model","effort"}:
        raise ValueError("盲测输入字段无效。")
    if not store.has_table("regression_corpora"):
        raise ValueError("本机缺少已冻结的仓库快照。")
    record = store._one("SELECT metadata,contents FROM regression_corpora WHERE repo=? AND version=?",
                        (body["repo"],body["version"]))
    if not record:
        raise ValueError("本机缺少已冻结的仓库快照。")
    repo = json.loads(record["metadata"])
    repo["indexVersion"] = body["version"]
    files = await asyncio.to_thread(lambda: json.loads(gzip.decompress(bytes(record["contents"]))))
    config = select_model(body["model"],body["effort"])
    live = store.get(body["repo"])
    kwargs = {}
    if live and live["indexVersion"] == body["version"] and (ready := documents.ready(live)):
        async def doc_search(query, limit=6, path_filter=""):
            current = store.get(body["repo"])
            if not current or current["indexVersion"] != body["version"] or documents.ready(current) != ready:
                raise ValueError("文档索引已变更，请重试。")
            return await documents.search(live, query, limit, path_filter)
        kwargs.update(document_search=doc_search,document_types=ready)
    async with asyncio.timeout(300):
        result = await agent(repo=repo, files=files, question=body["question"],
                             config=config,  **kwargs)
    return {"hits":locations(result),"release":app_release(),"model":config["model"],
            "documentTypes":list(kwargs.get("document_types", []))}
