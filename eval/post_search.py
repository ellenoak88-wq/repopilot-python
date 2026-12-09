"""Measure same-turn evidence gains from the production Agent's read-only tools."""
import hashlib
import sqlite3

from eval.chat_metrics import covered_groups, ratio
from repopilot.agent import ask_agent
from repopilot.auto_wiki import AutoWiki
from repopilot.database import read_snapshot
from repopilot.models import select_model


def investigation_metrics(result, groups):
    """Count covered gold groups from actual opened sources and validated final citation IDs."""
    sources = result["sources"]
    cited = set(result["evidenceSnapshot"]["citedIds"])
    stages = {"first5Opened": sources[:5], "allOpened": sources,
              "finalCited": [s for s in sources if s["id"] in cited]}
    scores = {}
    for name, items in stages.items():
        union = covered_groups(groups, items)
        single = set().union(*(covered_groups(groups, [s]) for s in items))
        scores[name] = {"union": len(union), "singleChunk": len(single),
                        "hitQuestions": int(bool(union)), "completeQuestions": int(len(union) == len(groups))}
    return len(groups), scores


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


async def evaluate(store, snapshot, cases, split, src, document_search=None, document_types=()):
    """Run fresh investigations on the frozen split and aggregate verified evidence coverage."""
    config = select_model()
    if not config["key"]:
        raise ValueError("补搜评测需要配置模型 API Key。")
    repo = store.get(snapshot["repo"])
    files = store.files(repo["id"])
    wiki, wiki_hash = navigation_snapshot(store, src, repo)
    selected = [c for c in cases if c["split"] == split and c["answerable"]]
    rows = []
    retries = 0

    for i, case in enumerate(selected, 1):
        question = case["question"]
        hints = wiki.hints(repo, question)
        for attempt in range(2):
            try:
                result = await ask_agent(repo=repo, files=files, question=question,
                                         config=config, document_search=document_search, document_types=document_types,
                                         wiki_hints=hints, on_event=lambda event: None)
                break
            except ValueError:
                if attempt:
                    raise
                retries += 1
        else:
            raise RuntimeError("No completed answer")
        rows.append(investigation_metrics(result, case["evidence_groups"]))
        print(f"post-search · 已评估 {i}/{len(selected)} 题", flush=True)
    group_count = sum(count for count, _ in rows)
    scores = {}
    for stage in ("first5Opened", "allOpened", "finalCited"):
        scores[stage] = {metric: ratio(sum(row[stage][metric] for _, row in rows), denominator)
                         for metric, denominator in (("union", group_count), ("singleChunk", group_count),
                                                     ("hitQuestions", len(rows)), ("completeQuestions", len(rows)))}
    return dict(questions=len(rows), model=config["model"], effort=config["effort"], retries=retries,
                wikiNavigationSha256=wiki_hash, protocol="conversation-v2: opened sources and final citations",
                **scores)
