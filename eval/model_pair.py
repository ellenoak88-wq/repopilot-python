"""Compare two models on the same frozen LoopForge development retrieval trajectories."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from typing import TypedDict, Any

from dotenv import load_dotenv
import httpx

from eval import agentic_search, gap_fixes, gap_search, paired_initial
from eval.holdout_soft import aggregate, deltas
from eval.run_loopforge import read_dataset, score, validate, write_report
from repopilot.chunking import chunk_file
from repopilot.hybrid import chunk_key
from repopilot.models import select_model
from repopilot.retrieval import search


async def verify_model(response):
    if response.is_success:
        await response.aread()
        actual = response.json().get("model", "")
        requested = json.loads(response.request.content)["model"]
        if not re.fullmatch(re.escape(requested) + r"(?:-\d{4}-\d{2}-\d{2})?", actual):
            raise RuntimeError(f"Gateway model mismatch for {requested}: {actual}")


async def run(args):
    load_dotenv(".env")
    snapshot, dataset, digest = read_dataset()
    cases = [c for c in dataset if c["split"] == "dev" and c["answerable"]]
    raw = args.initial.read_bytes()
    source = json.loads(raw)
    if (source["split"], source["snapshot"], source["datasetSha256"]) != ("dev", snapshot, digest):
        raise ValueError("Initial ranking and gold dataset must share the same snapshot")
    originals = source["results"]["hybrid"]["cases"]
    frozen = {row["id"]: row["results_at_50"] for row in originals}
    if len(originals) != len(cases) or set(frozen) != {c["id"] for c in cases}:
        raise ValueError("Incomplete initial rankings")
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        validate(db, snapshot, cases)
        chunks = [c for path, content in db.execute("select path,content from files where repo=? order by path", (snapshot["repo"],))
                  for c in chunk_file(path, content)]
    index = {chunk_key(c): c for c in chunks}
    starts = {cid: paired_initial.validate_ranking(items, index) for cid, items in frozen.items()}
    configs = {side: select_model(model, "low") for side, model in (("baseline", args.baseline), ("candidate", args.candidate))}
    source_hash = hashlib.sha256(raw).hexdigest()
    fingerprint = hashlib.sha256(json.dumps([source_hash, digest, [(c["base"], c["model"]) for c in configs.values()]]).encode())
    for filename in (__file__, paired_initial.__file__, agentic_search.__file__, gap_search.__file__, gap_fixes.__file__,
                     search.__code__.co_filename, chunk_file.__code__.co_filename):
        fingerprint.update(Path(filename).read_bytes())
    cache = args.output.parent / "model-pair-cache" / fingerprint.hexdigest()
    cache.mkdir(exist_ok=True, parents=True)
    limit = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=100, event_hooks={"response": [verify_model]}) as client:
        async def one(case, side):
            path = cache / f"{side}-{case['id']}.json"
            async with limit:
                if path.exists():
                    trace = json.loads(path.read_bytes())
                else:
                    trace = await paired_initial.trajectory(case["question"], starts[case["id"]], chunks, index, client, configs[side])
                    paired_initial.validate_ranking(trace["final"], index)
                    write_report(path, trace)
                paired_initial.validate_ranking(trace["final"], index)
                print(f"{case['id']} {side}", flush=True)
                return trace

        jobs = [(c, side) for i, c in enumerate(cases) for side in (tuple(configs) if i % 2 == 0 else tuple(reversed(configs)))]
        outcomes = await asyncio.gather(*(one(c, side) for c, side in jobs), return_exceptions=True)
    report = summarize_outcomes(jobs, outcomes, configs, cases, frozen, snapshot, digest, source_hash, cache)
    write_report(args.output, report)
    print(json.dumps({side: v["metrics"] for side, v in report["results"].items()}), flush=True)


class ComparisonReport(TypedDict):
    snapshot: dict
    split: str
    datasetSha256: str
    initialSha256: str
    cacheKey: str
    protocol: str
    reasoning: str
    maxOutputTokens: int
    scored: int
    invalidOutputPolicy: str
    matchedQuestions: int
    initial: dict
    results: dict[str, dict[str, Any]]
    paired: dict[str, dict]


def summarize_outcomes(jobs, outcomes, configs, cases, frozen, snapshot, digest, source_hash, cache) -> ComparisonReport:
    rows = {side: [] for side in configs}
    usage = {side: Counter() for side in configs}
    failures = {side: {} for side in configs}
    for (case, side), trace in zip(jobs, outcomes, strict=True):
        cid = case["id"]
        if isinstance(trace, BaseException):
            if not isinstance(trace, ValueError) or not (
                isinstance(trace, json.JSONDecodeError) or str(trace) in {
                    "Invalid rank selection", "Invalid search action", "Invalid gap plan", "Invalid candidate IDs", "Invalid action"
                }
            ):
                raise RuntimeError(f"Unfinished request for {side} {cid}; rerun to resume") from trace
            failures[side][cid] = str(trace)
            ranking = frozen[cid]
        else:
            ranking = trace["final"]
            usage[side].update({k: trace[k] for k in ("calls", "inputTokens", "outputTokens", "firstSearch", "gapSearch")})
        rows[side].append(score(case, ranking))
    missing = set(failures["baseline"]) | set(failures["candidate"])
    results = {}
    for side, cfg in configs.items():
        completed = [r for r in rows[side] if r["id"] not in missing]
        results[side] = dict(model=cfg["model"], metrics=aggregate(rows[side]), invalidSelections=failures[side],
                             validTrajectories=len(cases)-len(failures[side]), matchedOnly=aggregate(completed) if completed else None,
                             usage=dict(usage[side]), cases=rows[side])
    return ComparisonReport(snapshot=snapshot, split="dev", datasetSha256=digest, initialSha256=source_hash, cacheKey=cache.name,
                protocol=paired_initial.PROTOCOL, reasoning="low", maxOutputTokens=400, scored=len(cases),
                invalidOutputPolicy="Use frozen initial ranking for scoring only; exclude invalid pairs from matchedOnly.",
                matchedQuestions=len(cases)-len(missing), initial=aggregate([score(c, frozen[c["id"]]) for c in cases]),
                results=results, paired={str(k): deltas(rows["baseline"], rows["candidate"], k) for k in (5, 50)})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="gpt-5.4-mini")
    parser.add_argument("--candidate", default="gpt-6.2-astra")
    parser.add_argument("--db", type=Path, default=Path("data/repopilot.db"))
    parser.add_argument("--initial", type=Path, default=Path("data/evaluations/loopforge-dev-retrieval-metrics.json"))
    parser.add_argument("--output", type=Path, default=Path("data/evaluations/loopforge-dev-model-pair.json"))
    asyncio.run(run(parser.parse_args()))
