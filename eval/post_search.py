"""Measure same-turn evidence gains from the production Agent's read-only tools."""
import asyncio
import hashlib
import re
import sqlite3

from eval.chat_metrics import covered_groups, ratio
from repopilot.agent import ask_agent
from repopilot.auto_wiki import AutoWiki
from repopilot.completion import complete, load_index
from repopilot.database import read_snapshot
from repopilot.gap_retrieval import soft_search
from repopilot.models import select_model


def stages(result, groups):
    def ids(label):
        return {sid for step in result["trace"] if step["label"] == label for sid in step["sourceIds"]}

    first = ids("检索仓库")
    searched = first | ids("补充检索")
    read = searched | ids("阅读文件")
    # Exclude citation-like examples in Markdown code from the final answer count.
    prose = re.sub(r"(?ms)^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[ \t]*$|\Z)", "", result["answer"])
    prose = re.sub(r"(`+)(?!`).*?\1(?!`)", "", prose, flags=re.S)
    cited = set(re.findall(r"\[(S\d+)\]", prose))
    source = result["sources"]
    if read != {s["id"] for s in source}:
        raise ValueError("Unattributed source in retrieval trace")
    row = {}
    for name, selected in (("initialTop5", first), ("afterSearch", searched), ("afterAllReads", read), ("finalCited", cited)):
        items = [s for s in source if s["id"] in selected]
        union = covered_groups(groups, items)
        single = set().union(*(covered_groups(groups, [s]) for s in items))
        row[name] = (union, single)
    return row


def aggregate(rows):
    report = {}
    total = sum(required for required, _, _ in rows)
    for name in ("initialTop5", "afterSearch", "afterAllReads", "finalCited"):
        counts = [(required, len(stages[name][0]), len(stages[name][1])) for required, stages, _ in rows]
        report[name] = dict(union=ratio(sum(n for _, n, _ in counts), total),
                            singleChunk=ratio(sum(s for _, _, s in counts), total),
                            hitQuestions=ratio(sum(n > 0 for _, n, _ in counts), len(rows)),
                            completeQuestions=ratio(sum(n == required for required, n, _ in counts), len(rows)))
    gains = [bool(s["afterSearch"][0] - s["initialTop5"][0]) for _, s, _ in rows]
    calls = sum(did_search for _, _, did_search in rows)
    report["searchedQuestions"] = calls
    report["searchesWithNewGold"] = ratio(sum(gains), calls)
    report["newlyHitQuestions"] = sum(not s["initialTop5"][0] and bool(s["afterSearch"][0]) for _, s, _ in rows)
    return report


def navigation_snapshot(store, src, repo):
    wiki = AutoWiki(store)
    with read_snapshot(src) as db:
        if isinstance(db, sqlite3.Connection) and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wiki_editions'").fetchone():
            return wiki, None
        edition = db.execute("SELECT pages,published_version FROM wiki_editions WHERE repo=?", (repo["id"],)).fetchone()
    if not edition or edition[1] != repo["indexVersion"]:
        return wiki, None
    with store.db:
        store.db.execute("INSERT INTO wiki_editions(repo,pages,published_version) VALUES (?,?,?)",
                         (repo["id"], edition[0], edition[1]))
    return wiki, hashlib.sha256(edition[0].encode()).hexdigest()


async def evaluate(store, retriever, snapshot, cases, split, data_dir, src, document_search=None):
    config = select_model()
    if not config["key"]:
        raise ValueError("补搜评测需要配置模型 API Key。")
    repo = store.get(snapshot["repo"])
    files = store.files(repo["id"])
    chunks = store.chunks(repo["id"])
    source = {f["path"]: f["content"] for f in files}
    symbols = load_index(data_dir, repo["indexVersion"])
    wiki, wiki_hash = navigation_snapshot(store, src, repo)
    selected = [c for c in cases if c["split"] == split and c["answerable"]]
    rows = []
    retries = 0

    async def gap(query, kind):
        items = await asyncio.to_thread(soft_search, chunks, query, kind)
        items, added = complete(items, source, symbols)
        return dict(items=items, serenaAddedLines=added)

    for i, case in enumerate(selected, 1):
        question = case["question"]
        options = {"document_search": document_search} if document_search else {}
        initial = await retriever.retrieve(repo, chunks, question, 5, mode="hybrid", **options)
        if initial["actual"] != "hybrid" or initial.get("warning"):
            raise ValueError("补搜评测的首轮混合检索发生降级。")
        items, added = complete(initial["items"], source, symbols)

        async def retrieve(query, limit):
            if query != question or limit != 5:
                raise ValueError("Unexpected initial query")
            return dict(initial, items=items, serenaAddedLines=added)

        hints = wiki.hints(repo, question)
        for attempt in range(2):
            try:
                result = await ask_agent(repo=repo, files=files, chunks=chunks, question=question,
                                         config=config, retriever=retrieve, gap_retriever=gap,
                                         wiki_hints=hints, on_event=lambda event: None)
                break
            except ValueError:
                if attempt:
                    raise
                retries += 1
        else:
            raise RuntimeError("No completed answer")
        groups = case["evidence_groups"]
        did_search = any(step["label"] == "补充检索" for step in result["trace"])
        rows.append((len(groups), stages(result, groups), did_search))
        print(f"post-search · 已评估 {i}/{len(selected)} 题", flush=True)
    return dict(questions=len(rows), model=config["model"], effort=config["effort"], retries=retries,
                wikiNavigationSha256=wiki_hash, protocol="hybrid top 5 with Serena completion, path navigation, fresh sessions",
                **aggregate(rows))
