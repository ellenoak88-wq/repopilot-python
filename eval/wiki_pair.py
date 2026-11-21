"""Paired end-to-end Wiki experiment. Gold is visible only after each answer is final."""

import argparse
import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from statistics import mean
from time import perf_counter

from dotenv import load_dotenv
from eval.chat_metrics import covered_groups
from eval.run_loopforge import read_dataset, validate, write_report, score, evidence_counts
from repopilot.agent import ask_agent
from repopilot.chunking import chunk_file
from repopilot.gap_retrieval import soft_search
from secrets import token_hex
from repopilot.models import select_model
from repopilot.retrieval import search
from repopilot.wiki_evidence import fact_hints, combine


def aggregate(rows):
    out = {}
    for arm in ("paths", "facts"):
        group = [r for r in rows if r["arm"] == arm]
        ok = [r for r in group if r.get("answer")]
        judged = [r for r in ok if r.get("review")]
        out[arm] = dict(
            attempted=len(group),
            answered=len(ok),
            judged=len(judged),
            correct=sum(r["review"]["correct"] for r in judged),
            supported=sum(r["review"]["supported"] for r in judged),
            completeEvidence=sum(r["required"] > 0 and r["covered"] == r["required"] for r in ok),
            answerable=sum(r["required"] > 0 for r in ok),
            meanToolCalls=mean(r["toolCalls"] for r in ok) if ok else None,
            meanSeconds=mean(r["seconds"] for r in ok) if ok else None,
        )
    paired = {r["id"] for r in rows if r.get("review") and r["arm"] == "paths"} & {
        r["id"] for r in rows if r.get("review") and r["arm"] == "facts"
    }
    effects = {}
    for metric in ("correct", "supported"):
        v = Counter()
        for cid in paired:
            pair = {r["arm"]: r["review"][metric] for r in rows if r["id"] == cid and r.get("review")}
            v[
                (
                    "win"
                    if pair["facts"] > pair["paths"]
                    else "loss" if pair["facts"] < pair["paths"] else "tie"
                )
            ] += 1
        effects[metric] = {s: v[s] for s in ("win", "loss", "tie")}
    return dict(arms=out, judgedPairs=len(paired), effects=effects)


def apply_reviews(report, reviews):
    keys = {r["blindId"]: r for r in report["runs"] if r.get("answer")}
    for k, entry in reviews.items():
        if (
            k not in keys
            or any(type(entry.get(f)) is not bool for f in ("correct", "supported"))
            or not str(entry.get("reason", "")).strip()
        ):
            raise ValueError("invalid local review: " + k)
        keys[k]["review"] = {f: entry[f] for f in ("correct", "supported", "reason")}
    report["summary"] = aggregate(report["runs"])
    return report


async def run(args):
    load_dotenv(".env")
    config = select_model(args.model, "low")
    snap, cases, digest = read_dataset()
    cases = [c for c in cases if c["split"] == args.split]
    output = args.output
    if output.exists() and not (args.resume and not args.recall_only):
        raise ValueError("报告已存在；为本次实验指定新的 --output。")
    with closing(sqlite3.connect(Path(args.database).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        validate(db, snap, cases)
        rid = snap["repo"]
        repo = json.loads(db.execute("select metadata from repositories where id=?", (rid,)).fetchone()[0])
        edition = db.execute(
            "select pages,published_version from wiki_editions where repo=?", (rid,)
        ).fetchone()
        if not edition or edition[1] != repo["indexVersion"]:
            raise ValueError("需要当前快照的已发布 Wiki")
        pages = json.loads(edition[0])
        files = [
            dict(path=p, content=t)
            for p, t in db.execute("select path,content from files where repo=? order by path", (rid,))
        ]
    by_path = {f["path"]: f for f in files}
    chunks = [c for f in files for c in chunk_file(f["path"], f["content"])]
    docs = [
        dict(key=k, path=p["title"], text=" ".join(f["text"] for f in p["facts"]))
        for k, p in pages.items()
        if p["engine"]
    ]
    rows = []
    spec = dict(
        snapshot=snap,
        datasetSha256=digest,
        wikiSha256=hashlib.sha256(edition[0].encode()).hexdigest(),
        split=args.split,
        planned=len(cases),
        model=config["model"],
        judge="local blind review",
        baseline="shared frozen BM25 top 5, max 4 read-only rounds; no session history",
        wikiBudget="up to two of five slots; same 9000-character source cap in both arms",
        grading="local blind review, independent of hash-checked cited gold coverage",
        runs=rows,
    )
    if args.recall_only:
        output_rows = {"sharedTop50": [], "pathsTop5": [], "factsTop5": []}
        for case in cases:
            if not case["answerable"]:
                continue
            ranking = search(chunks, case["question"], 50)
            fact = fact_hints(pages, case["question"], by_path.get)
            final = combine(ranking[:5], fact[0], 5) if fact else ranking[:5]
            for k, items in [("sharedTop50", ranking), ("pathsTop5", ranking[:5]), ("factsTop5", final)]:
                output_rows[k].append(score(case, items))
        summary = {}
        for k, items in output_rows.items():
            depth = 50 if k == "sharedTop50" else 5
            summary[k] = dict(
                **evidence_counts(items, depth),
                questions=len(items),
                hit=sum(r[f"hit_rate_at_{depth}"] for r in items),
                complete=sum(r[f"union_complete_at_{depth}"] for r in items),
            )
        write_report(
            output,
            dict(
                snapshot=snap,
                wikiSha256=spec["wikiSha256"],
                datasetSha256=digest,
                split=args.split,
                method="shared BM25 pool before Wiki intervention; arm-specific top five",
                summary=summary,
            ),
        )
        return summary

    prior_errors = []
    if args.resume and output.exists():
        saved = json.loads(output.read_bytes())
        for k in (
            "snapshot",
            "datasetSha256",
            "wikiSha256",
            "split",
            "model",
            "baseline",
            "wikiBudget",
            "planned",
        ):
            if saved[k] != spec[k]:
                raise ValueError("不能恢复不同的实验：" + k)
        rows.extend(r for r in saved["runs"] if r.get("answer"))
        prior_errors = saved.get("priorErrors", []) + [r for r in saved["runs"] if not r.get("answer")]
    spec["priorErrors"] = prior_errors
    done = {(r["id"], r["arm"]) for r in rows}
    failures = 0

    def save():
        write_report(output, dict(**spec, summary=aggregate(rows)))
        sheet = {
            r["blindId"]: dict(
                question=r["question"],
                answer=r["answer"],
                cited=r["cited"],
                rubric=next(c["evidence_groups"] for c in cases if c["id"] == r["id"]),
                missing=next(c.get("missing_evidence") for c in cases if c["id"] == r["id"]),
            )
            for r in rows
            if r.get("answer")
        }
        write_report(output.with_suffix(".blind.json"), dict(sorted(sheet.items())))

    for i, case in enumerate(cases):
        if all((case["id"], a) in done for a in ("paths", "facts")):
            continue
        q = case["question"]
        initial = search(chunks, q, 5)
        nav = [
            dict(title=h["path"], paths=list(dict.fromkeys(s["path"] for s in pages[h["key"]]["sources"])))
            for h in search(docs, q, 2)
        ]
        facts = fact_hints(pages, q, by_path.get)

        async def retrieve(query, limit):
            return dict(actual="bm25", items=initial if query == q else search(chunks, query, limit))

        async def gap(query, kind):
            return dict(items=soft_search(chunks, query, kind))

        for arm in ("paths", "facts") if i % 2 == 0 else ("facts", "paths"):
            if (case["id"], arm) in done:
                continue
            row = dict(
                id=case["id"],
                arm=arm,
                blindId=token_hex(8),
                question=q,
                required=len(case["evidence_groups"]),
                wikiFactUsed=bool(arm == "facts" and facts),
            )
            rows.append(row)
            start = perf_counter()
            try:
                result = await ask_agent(
                    repo=repo,
                    files=files,
                    chunks=chunks,
                    question=q,
                    config=config,
                    retriever=retrieve,
                    gap_retriever=gap,
                    wiki_hints=(facts or nav) if arm == "facts" else nav,
                    on_event=lambda e: None,
                )
                answer = result["answer"]
                ids = set(re.findall(r"\[(S\d+)\]", answer))
                cited = [s for s in result["sources"] if s["id"] in ids]
                row.update(
                    answer=answer,
                    cited=cited,
                    covered=len(covered_groups(case["evidence_groups"], cited)),
                    toolCalls=result["toolCalls"],
                    seconds=round(perf_counter() - start, 3),
                )
            except (RuntimeError, ValueError, TimeoutError) as exc:
                row.update(error=str(exc)[:240], seconds=round(perf_counter() - start, 3))
                failures += 1
                save()
                if failures >= 3:
                    raise
                continue
            failures = 0
            save()
            print(case["id"], arm, flush=True)
    return aggregate(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["dev", "test"], default="test")
    parser.add_argument("--database", default="data/repopilot.db")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default="gpt-5.4-mini")
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--recall-only", action="store_true")
    args = parser.parse_args()
    if args.reviews:
        write_report(
            args.output,
            apply_reviews(json.loads(args.output.read_bytes()), json.loads(args.reviews.read_bytes())),
        )
    else:
        asyncio.run(run(args))
