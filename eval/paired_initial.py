"""Paired development replay: vary only the initial top fifty, then run identical agents."""

import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

import httpx
from dotenv import load_dotenv

from eval import agentic_search, gap_search
from eval.gap_fixes import soft_search
from eval.holdout_soft import aggregate, deltas
from eval.run_loopforge import read_dataset, score, validate, write_report
from repopilot.chunking import chunk_file
from repopilot.hybrid import chunk_key
from repopilot.models import select_model

ARMS = ("weighted", "routed")
PROTOCOL = "paired-initial-soft-v1"


def validate_ranking(items, index):
    keys = [chunk_key(c) for c in items]
    if len(keys) != 50 or len(set(keys)) != 50 or not all(k in index for k in keys):
        raise ValueError("Invalid frozen ranking")
    return [index[k] for k in keys]


async def trajectory(question, start, chunks, index, client, config):
    first = await agentic_search.trial(question, start, chunks, client, config)
    intermediate = validate_ranking(first["agent"], index)
    last = await gap_search.trial(
        question, intermediate, chunks, client, config, search_candidates=soft_search
    )
    return dict(
        intermediate=first["agent"],
        final=last["ranking"],
        firstSearch=bool(first["query"]),
        gapSearch=bool(last["query"]),
        calls=first["modelCalls"] + last["calls"],
        inputTokens=first["inputTokens"] + last["inputTokens"],
        outputTokens=first["outputTokens"] + last["outputTokens"],
    )


async def run():
    load_dotenv(".env")
    config = select_model("gpt-5.4-mini")
    folder = Path("data/evaluations")
    snapshot, dataset, digest = read_dataset()
    cases = [c for c in dataset if c["answerable"] and c["split"] == "dev"]
    sources = {"weighted": "rerank-window", "routed": "query-routing"}
    frozen, hashes = {}, {}
    for arm, name in sources.items():
        raw = (folder / f"loopforge-dev-{name}.json").read_bytes()
        report = json.loads(raw)
        if (
            report["split"] != "dev"
            or report["snapshot"] != snapshot
            or report["datasetSha256"] != digest
        ):
            raise ValueError("Input snapshot mismatch")
        hashes[arm] = hashlib.sha256(raw).hexdigest()
        rows = (
            report["results"]["unranked"]["cases"]
            if arm == "weighted"
            else report["cases"]
        )
        frozen[arm] = {r["id"]: r for r in rows}
        if len(rows) != len(cases) or set(frozen[arm]) != {c["id"] for c in cases}:
            raise ValueError("Incomplete input")
    with closing(
        sqlite3.connect(
            Path("data/repopilot.db").resolve().as_uri() + "?mode=ro", uri=True
        )
    ) as db:
        db.execute("BEGIN")
        validate(db, snapshot, cases)
        chunks = [
            c
            for path, body in db.execute(
                "SELECT path,content FROM files WHERE repo=? ORDER BY path",
                (snapshot["repo"],),
            )
            for c in chunk_file(path, body)
        ]
    index = {chunk_key(c): c for c in chunks}
    fingerprint = hashlib.sha256()
    fingerprint.update(
        json.dumps(
            [hashes, PROTOCOL, config["model"], config["base"]], sort_keys=True
        ).encode()
    )
    for module in (
        Path(__file__),
        Path(agentic_search.__file__),
        Path(gap_search.__file__),
        Path("eval/gap_fixes.py"),
    ):
        fingerprint.update(module.read_bytes())
    cache = folder / "paired-initial-cache" / fingerprint.hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    limit = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=100) as client:

        async def one(case, arm):
            cid = case["id"]
            original = frozen[arm][cid]
            initial = original["results_at_50"]
            start = validate_ranking(initial, index)
            if score(case, initial) != original:
                raise ValueError("Initial score drift")
            path = cache / f"{arm}-{cid}.json"
            async with limit:
                if path.exists():
                    trace = json.loads(path.read_bytes())
                else:
                    trace = await trajectory(
                        case["question"], start, chunks, index, client, config
                    )
                    write_report(path, trace)
            validate_ranking(trace["final"], index)
            print(f"{cid} {arm}", flush=True)
            return (
                arm,
                score(case, trace["final"]),
                {
                    key: trace[key]
                    for key in (
                        "calls",
                        "inputTokens",
                        "outputTokens",
                        "firstSearch",
                        "gapSearch",
                    )
                },
            )

        # Interleave both arms across the same evaluation window.
        jobs = [
            one(c, arm)
            for i, c in enumerate(cases)
            for arm in (ARMS if i % 2 == 0 else ARMS[::-1])
        ]
        outcomes = await asyncio.gather(*jobs, return_exceptions=True)
    errors = [e for e in outcomes if isinstance(e, BaseException)]
    if errors:
        raise RuntimeError(f"{len(errors)} unfinished trajectories") from errors[0]
    rows = {arm: [] for arm in ARMS}
    counts = {arm: Counter() for arm in ARMS}
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
        arm, row, usage = outcome
        rows[arm].append(row)
        counts[arm].update(usage)
    results = {
        arm: dict(
            metrics=aggregate(rows[arm]), usage=dict(counts[arm]), cases=rows[arm]
        )
        for arm in ARMS
    }
    out = dict(
        protocol=PROTOCOL,
        split="dev",
        scored=len(cases),
        model=config["model"],
        snapshot=snapshot,
        sourceSha256=hashes,
        datasetSha256=digest,
        fingerprint=fingerprint.hexdigest(),
        strictStop=False,
        maxSearchesAfterInitial=2,
        initialRead=10,
        extraRead=8,
        charsPerExcerpt=900,
        results=results,
        paired={str(k): deltas(rows["weighted"], rows["routed"], k) for k in (5, 50)},
    )
    write_report(folder / "loopforge-dev-initial-agentic-soft.json", out)
    print(json.dumps({arm: r["metrics"] for arm, r in results.items()}))


if __name__ == "__main__":
    asyncio.run(run())
