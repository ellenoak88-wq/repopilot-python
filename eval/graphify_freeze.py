"""Freeze paired Graphify inputs using the production retrieval environment."""
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

from eval.run_loopforge import copy_corpus, read_dataset, validate
from repopilot.embeddings import make_embedder
from repopilot.hybrid import HybridRetrieval
from repopilot.store import Store

WORK = Path("work/graphify-pair")
FROZEN = Path("data/evaluations/loopforge-dev-routed-auto-rrf.json")
PROBES = {
    "D1": "runCLI 处理 status 时从哪个文件读取状态？文件缺失和读到 JSON null 分别怎样处理，最后如何输出？",
    "D2": "writeInputFile 对输入文件目录有什么要求？路径中带有 a/../b 或以 ../ 开头时，具体判定规则是什么？",
    "D3": "collectTaskOutputs 何时采集前端事实？工作区为空字符串和路径不可读时分别得到什么解释？",
    "D4": "prepareInvocationWorkspace 在清理 gate 之前如何恢复归档？恢复函数遇到隐藏路径组件会怎样，错误如何返回给调用方？",
}


async def freeze():
    snapshot, cases, digest = read_dataset()
    dev = [c for c in cases if c["split"] == "dev" and c["answerable"]]
    strict = [c for c in dev if not set.intersection(*[
        {r["path"] for r in group["any_of"]} for group in c["evidence_groups"]])]
    raw = FROZEN.read_bytes()
    saved = json.loads(raw)
    assert saved["snapshot"] == snapshot and saved["datasetSha256"] == digest
    rows = {r["id"]: r["results_at_50"] for r in saved["casesByRequestedLimit"]["5"]["auto"]}
    frozen = {c["id"]: dict(question=c["question"], initial=rows[c["id"]]) for c in strict}
    data = Path("data").resolve()
    with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp)/"eval.db")) as store:
        engine = HybridRetrieval(store, make_embedder(data), serena_dir=data, source_backend="auto")
        with closing(sqlite3.connect((Path(tmp)/"eval.db").as_uri(), uri=True)) as db:
            copy_corpus(db, data/"repopilot.db", snapshot["repo"], True)
        validate(store.db, snapshot, dev)
        repo = store.get(snapshot["repo"])
        if repo is None:
            raise ValueError("Missing fixed repository")
        corpus = Path("work/graphify-corpus").resolve()
        for item in store.files(repo["id"]):
            target = (corpus/item["path"]).resolve()
            if not target.is_relative_to(corpus):
                raise ValueError("Invalid source path")
            data_bytes = item["content"].encode("utf8")
            if target.exists():
                if target.read_bytes() != data_bytes:
                    raise ValueError(f"Export differs from snapshot: {target}")
            else:
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_bytes(data_bytes)
        chunks = store.chunks(repo["id"])

        for cid, question in PROBES.items():
            result = await engine.retrieve(repo, chunks, question, 5)
            assert not result["warning"] and result["actual"] == "hybrid"
            frozen[cid] = dict(question=question, initial=[
                {k: c[k] for k in ("path", "start", "end")} for c in result["items"]])
    WORK.mkdir(exist_ok=True, parents=True)
    (WORK/"freeze.json").write_text(json.dumps(dict(snapshot=snapshot, dataset=digest,
        ranking=hashlib.sha256(raw).hexdigest(), cases=frozen), ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    asyncio.run(freeze())
