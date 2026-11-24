"""Replay recorded second searches and measure new evidence before model selection."""

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

from eval.gap_funnel import covered
from eval.run_loopforge import copy_corpus, read_dataset, validate, write_report
from repopilot.embeddings import make_embedder
from repopilot.hybrid import HybridRetrieval
from repopilot.store import Store


async def run():
    folder = Path("data/evaluations")
    snapshot, dataset, digest = read_dataset()
    cases = {c["id"]: c for c in dataset if c["answerable"] and c["split"] == "dev"}
    saved = (folder / "loopforge-dev-agentic-search.json").read_bytes()
    first = json.loads(saved)
    plans = json.loads((folder / "loopforge-dev-gap-search.json").read_bytes())
    if (
        first["split"] != "dev"
        or plans["baselineSha256"] != hashlib.sha256(saved).hexdigest()
        or any(
            r["snapshot"] != snapshot or r["datasetSha256"] != digest
            for r in (first, plans)
        )
    ):
        raise ValueError("Development replay inputs do not match")
    base = {
        c["id"]: c["results_at_50"][:5] for c in first["results"]["agentic"]["cases"]
    }
    observations = plans["observations"]
    if (
        set(base) != set(cases)
        or {o["id"] for o in observations} != set(cases)
        or len(observations) != len(cases)
    ):
        raise ValueError("Unexpected development questions")
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "corpus.db"
        with closing(Store(db_path)) as store:
            engine = HybridRetrieval(store, make_embedder(Path("data").resolve()))
            with closing(sqlite3.connect(db_path.as_uri(), uri=True)) as db:
                copy_corpus(
                    db, Path("data/repopilot.db").resolve(), snapshot["repo"], True
                )
            validate(store.db, snapshot, list(cases.values()))
            repo = store.get(snapshot["repo"])
            if repo is None:
                raise ValueError("Repository missing from evaluation snapshot")
            chunks = store.chunks(repo["id"])
            if engine.routed_read_scope(repo, chunks)[1] != "ready":
                raise ValueError("Vector index is not ready")
            for plan in observations:
                if not plan["query"]:
                    continue
                cid = plan["id"]
                case = cases[cid]
                response = await engine.retrieve(
                    repo, chunks, plan["query"], 8, intent_query=case["question"]
                )
                if response["warning"]:
                    raise ValueError(response["warning"])
                if "priority" not in response:
                    raise ValueError("Routed retrieval did not return a priority")
                groups = case["evidence_groups"]
                before = covered(groups, base[cid])
                gained = covered(groups, base[cid] + response["items"]) - before
                rows.append(
                    dict(
                        id=cid,
                        priority=response["priority"],
                        returned=len(response["items"]),
                        newGroups=sorted(gained),
                    )
                )
    report = dict(
        split="dev",
        snapshot=snapshot,
        datasetSha256=digest,
        searches=len(rows),
        questionsWithNewEvidence=sum(bool(r["newGroups"]) for r in rows),
        newGroups=sum(len(r["newGroups"]) for r in rows),
        cases=rows,
    )
    write_report(folder / "loopforge-dev-routed-gap-candidates.json", report)
    print({k: report[k] for k in ("searches", "questionsWithNewEvidence", "newGroups")})


if __name__ == "__main__":
    asyncio.run(run())
