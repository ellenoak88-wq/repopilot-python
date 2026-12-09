"""Run the two shipping QA engines on identical frozen questions and save each completed arm."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from statistics import median
from time import perf_counter

from dotenv import load_dotenv

from eval.chat_metrics import covered_groups
from eval.run_loopforge import validate
from repopilot.agent import ask_agent
from repopilot.context_budget import policy
from repopilot.legacy_agent import ask_agent as legacy
from repopilot.models import select_model


HERE = Path(__file__).parent
ENGINES = {"investigation": legacy, "conversation": ask_agent}


def score_turn(result, groups, files):
    """Score ranked distinct locations and cited excerpts separately; never feed gold into the agent."""
    sources = {s["id"]: s for s in result["sources"]}
    snap = result["evidenceSnapshot"]
    candidates, opened, seen, read_ids = [], [], set(), set()
    for hit in snap["retrieved"]:
        path, a, b = hit["path"], hit.get("start"), hit.get("end")
        if hit.get("tool") == "读取原文":
            sid = hit.get("id")
            if sid in sources and sid not in read_ids:
                opened.append(sources[sid])
                read_ids.add(sid)
        elif path in files and type(a) is int and type(b) is int and (path, a, b) not in seen:
            seen.add((path, a, b))
            candidates.append(
                dict(path=path, start=a, end=b, text="\n".join(files[path].split("\n")[a - 1 : b]))
            )
    cited = [sources[s] for s in snap["citedIds"]]

    def coverage(items):
        return {
            "union": len(covered_groups(groups, items)),
            "single": len(set().union(*(covered_groups(groups, [s]) for s in items))),
        }

    return {
        "groups": len(groups),
        "candidates": len(candidates),
        "candidate5": coverage(candidates[:5]),
        "candidate50": coverage(candidates[:50]),
        "read5": coverage(opened[:5]),
        "allRead": coverage(opened),
        "finalCited": coverage(cited),
        "cited": [{k: s[k] for k in ("id", "path", "start", "end")} for s in cited],
    }


async def evaluate(args):
    """Checkpoint completed and failed cases; resume only a matching comparison with explicit retry permission."""
    load_dotenv(".env")
    config = select_model(args.model)
    if not config["key"]:
        raise ValueError("评测模型没有配置凭据")
    snapshot = json.loads((HERE / "loopforge.snapshot.json").read_text(encoding="utf8"))
    raw = (HERE / "loopforge.jsonl").read_bytes()
    cases = [json.loads(line) for line in raw.splitlines() if line.strip()]
    with sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True) as db:
        validate(db, snapshot, cases)
        rid = snapshot["repo"]
        repo = json.loads(db.execute("select metadata from repositories where id=?", (rid,)).fetchone()[0])
        files = [
            dict(path=p, content=t)
            for p, t in db.execute("select path,content from files where repo=? order by path", (rid,))
        ]
    by_path = {f["path"]: f["content"] for f in files}
    cases = [c for c in cases if c["split"] == "dev" and c["answerable"]]
    if args.case:
        cases = [c for c in cases if c["id"] in args.case]
        if len(cases) != len(set(args.case)):
            raise ValueError("题目编号不在可回答的开发集中")
    helm = json.loads(args.helm.read_text(encoding="utf-8-sig")) if args.helm else None
    spec = dict(
        model=config["model"],
        effort=config.get("effort"),
        repo=snapshot,
        limits=policy(config),
        caseIds=[c["id"] for c in cases],
        datasetSha256=hashlib.sha256(raw).hexdigest(),
        helmSha=helm["repo"]["sha"] if helm else None,
        helmInputSha256=hashlib.sha256(args.helm.read_bytes()).hexdigest() if args.helm else None,
        engineFilesSha256={
            name: hashlib.sha256((HERE.parent / "repopilot" / name).read_bytes()).hexdigest()
            for name in (
                "agent.py",
                "legacy_agent.py",
                "qa_tools.py",
                "qa_evidence.py",
                "qa_provider.py",
                "investigation.py",
                "answer_writer.py",
                "context_budget.py",
            )
        },
        retrieval="frozen text snapshot; no semantic or symbol indexes in either arm",
    )
    report = {"settings": spec, "rows": []}
    if args.output.exists():
        report = json.loads(args.output.read_text(encoding="utf8"))
        if report["settings"] != spec:
            raise ValueError("报告实验配置不一致，请使用新的输出路径")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    done = {(r["case"], r["engine"]) for r in report["rows"] if r["status"] == "ok" or not args.retry_failed}
    gate = asyncio.Semaphore(args.jobs)

    def save(row):
        report["rows"] = [
            r for r in report["rows"] if (r["case"], r["engine"]) != (row["case"], row["engine"])
        ] + [row]
        report["summary"] = {}
        for engine in ENGINES:
            arm = [r for r in report["rows"] if r["engine"] == engine and r["case"] in spec["caseIds"]]
            ok = [r for r in arm if r["status"] == "ok"]
            report["summary"][engine] = dict(
                total=len(cases),
                completed=len(ok),
                failed=len(arm) - len(ok),
                groups=sum(len(c["evidence_groups"]) for c in cases),
                union={
                    s: sum(r["score"][s]["union"] for r in ok)
                    for s in ("candidate5", "candidate50", "read5", "allRead", "finalCited")
                },
                single5=sum(r["score"]["read5"]["single"] for r in ok),
                hitQuestions={
                    stage: sum(r["score"][stage]["union"] > 0 for r in ok)
                    for stage in ("candidate5", "candidate50", "read5", "allRead", "finalCited")
                },
                completeFinal=sum(r["score"]["finalCited"]["union"] == r["score"]["groups"] for r in ok),
                medianSeconds=median(r["seconds"] for r in ok) if ok else None,
                usage={
                    k: sum(r["usage"].get(k, 0) for r in arm)
                    for k in ("input", "output", "requests", "reportedRounds")
                },
            )
        tmp = args.output.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
        os.replace(tmp, args.output)
        print(row["case"], row["engine"], row["status"], f"{row['seconds']:.1f}s", flush=True)

    async def run(cid, engine, r, fs, q, groups=None, history=None, prior=None):
        if (cid, engine) in done:
            return next(row for row in report["rows"] if (row["case"], row["engine"]) == (cid, engine))
        async with gate:
            start = perf_counter()
            row = {"case": cid, "engine": engine, "question": q, "usage": {}}

            def event(ev):
                if ev.get("type") == "usage":
                    row["usage"] = ev["usage"].copy()

            try:
                extra = {"symbol_index": {}, "prior_evidence": prior} if engine == "conversation" else {}
                result = await ENGINES[engine](
                    repo=r,
                    files=fs,
                    question=q,
                    config=config,
                    history=history or [],
                    context_policy=spec["limits"],
                    on_event=event,
                    **extra,
                )
                row.update(
                    status="ok",
                    answer=result["answer"],
                    usage=result["usage"],
                    toolCalls=result["toolCalls"],
                    validationFeedback=[
                        step["detail"] for step in result["trace"] if step["label"] == "回答校验未通过"
                    ],
                    reads=[s for s in result["evidenceSnapshot"]["retrieved"] if s.get("tool") == "读取原文"],
                    score=score_turn(result, groups or [], by_path if groups else {}),
                )
                if groups is None:
                    row["prior"] = dict(
                        repoSha=r["sha"],
                        indexVersion=r["indexVersion"],
                        taskQuestion=result.get("taskQuestion", q),
                        sources=[
                            s for s in result["sources"] if s["id"] in result["evidenceSnapshot"]["citedIds"]
                        ],
                    )
            except (ValueError, TimeoutError, OSError) as exc:
                row.update(status="failed", error=type(exc).__name__ + " " + str(exc)[:360])
            row["seconds"] = round(perf_counter() - start, 2)
            save(row)
            return row

    async def helm_pair(engine):
        if not helm:
            return
        r, fs = helm["repo"], helm["files"]
        first = await run("Helm-1", engine, r, fs, helm["questions"][0])
        if first["status"] == "ok":
            history = [
                dict(
                    question=first["question"],
                    answer=first["answer"],
                    id=1,
                    repoSha=r["sha"],
                    indexVersion=r["indexVersion"],
                )
            ]
            await run("Helm-2", engine, r, fs, helm["questions"][1], history=history, prior=first["prior"])

    await asyncio.gather(
        *(helm_pair(e) for e in ENGINES),
        *(run(c["id"], e, repo, files, c["question"], c["evidence_groups"]) for c in cases for e in ENGINES),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--helm", type=Path)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=3)
    parser.add_argument("--case", action="append")
    parser.add_argument("--retry-failed", action="store_true")
    asyncio.run(evaluate(parser.parse_args()))
