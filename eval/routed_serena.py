"""Compare production routed hybrid retrieval with grep vs indexed Serena Go declarations."""
import argparse
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

from eval.holdout_soft import aggregate, deltas
from eval.run_loopforge import copy_corpus, read_dataset, score, validate, write_report
from repopilot.completion import load_index
from repopilot.embeddings import make_embedder
from repopilot.hybrid import HybridRetrieval
from repopilot.routing import file_kind
from repopilot.store import Store


def cutoff_metrics(cases, rows, k, indexed):
    summary = aggregate(rows)[str(k)]
    groups = [(rank, single) for case, row in zip(cases, rows, strict=True)
              for group, rank, single in zip(case["evidence_groups"], row["union_ranks_at_50"],
                                             row["ranks_at_50"], strict=True)
              if all(ref["path"] in indexed for ref in group["any_of"])]
    summary["groupsInIndexedSourceFiles"] = dict(total=len(groups),
        union=sum(r is not None and r <= k for r, _ in groups),
        single=sum(r is not None and r <= k for _, r in groups))
    return summary


async def named_probes(engines, repo, chunks):
    # Explicit names are provided for this diagnostic only; never mix these into dev recall.
    probes = [
        ("runCLI() 如何处理 update 动作？", "cmd/agentflow/cli.go", 17, 55),
        ("lockInvocationWorkspace 在哪里定义？", "internal/runner/outputs.go", 49, 58),
        ("函数 readOutputFiles 如何读取输出文件？", "internal/runner/outputs.go", 105, 129),
    ]
    rows = []
    for query, path, start, end in probes:
        arms = {}
        for name, engine in engines.items():
            result = await engine.retrieve(repo, chunks, query, 5)
            if result["actual"] != "hybrid" or result["warning"]:
                raise ValueError("Named probe retrieval degraded")
            items = result["items"]
            rank = next((i for i, item in enumerate(items, 1) if item["path"] == path
                         and item["start"] <= start and item["end"] >= end), None)
            arms[name] = dict(rank=rank, priority=result.get("priority"), channels=result.get("activeChannels"))
        rows.append(dict(query=query, expected=dict(path=path, start=start, end=end), results=arms))
    return rows


def compare_saved_reranking(current, baseline_path):
    """Pair current results with the saved pre-removal report on the same snapshot."""
    if not baseline_path.is_file():
        return None
    baseline = json.loads(baseline_path.read_bytes())
    for key in ("snapshot", "datasetSha256", "embedding", "serenaSha256", "split"):
        if baseline.get(key) != current[key]:
            return None
    if "rankingStrategy" in baseline or baseline.get("candidate") != current["candidate"]:
        return None
    name = current["candidate"]
    comparison = {}
    for metric, limit, k in (("chatTop5", 5, 5), ("top5Of50", 50, 5), ("top50", 50, 50)):
        before = baseline["casesByRequestedLimit"][str(limit)][name]
        after = current["casesByRequestedLimit"][str(limit)][name]
        if [r["id"] for r in before] != [r["id"] for r in after]:
            return None
        comparison[metric] = dict(before=baseline["results"][metric][name],
                                  after=current["results"][metric][name], paired=deltas(before, after, k))
    return dict(baselineFile=baseline_path.name, results=comparison)


async def run(db_path, output, candidate):
    snapshot, dataset, digest = read_dataset()
    cases = [c for c in dataset if c["split"] == "dev" and c["answerable"]]
    data = db_path.resolve().parent
    repo_id = snapshot["repo"]
    symbols = load_index(data, snapshot["index_version"])
    if not symbols:
        raise ValueError("Missing Serena index for the pinned repository")
    backends = ("grep", candidate)
    rows = {limit: {name: [] for name in backends} for limit in (5, 50)}
    with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp) / "eval.db")) as store:
        embedder = make_embedder(data)
        engines = {name: HybridRetrieval(store, embedder, serena_dir=data, source_backend=name) for name in backends}
        with closing(sqlite3.connect((Path(tmp) / "eval.db").as_uri(), uri=True)) as db:
            copy_corpus(db, db_path.resolve(), repo_id, True)
        validate(store.db, snapshot, cases)
        repo = store.get(repo_id)
        chunks = store.chunks(repo_id)
        if repo is None or engines["grep"].routed_read_scope(repo, chunks)[1] != "ready":
            raise ValueError("Repository or frozen vector index unavailable")
        source_paths = {c["path"] for c in chunks if file_kind(c["path"]) == "source"}
        docs, indexed = engines[candidate]._source_symbols(repo, source_paths)
        if not docs:
            raise ValueError("No citable Serena declarations")
        for case in cases:
            for limit, arms in rows.items():
                for name, results in arms.items():
                    found = await engines[name].retrieve(repo, chunks, case["question"], limit)
                    if found["actual"] != "hybrid" or found["warning"]:
                        raise ValueError(f"Hybrid retrieval degraded for {case['id']}")
                    channels = found.get("activeChannels", [])
                    if name != "auto" and ("serena" in channels) != (name == "serena"):
                        raise ValueError("Unexpected source backend")
                    items = found["items"]
                    row = score(case, items)
                    row["channels"] = [item["channels"] for item in items]
                    row["activeChannels"] = channels
                    row["priority"] = found.get("priority")
                    results.append(row)
            print(case["id"], flush=True)
        probes = await named_probes(engines, repo, chunks) if candidate == "auto" else []
    results = {}
    for key, limit, k in (("chatTop5", 5, 5), ("top5Of50", 50, 5), ("top50", 50, 50)):
        arms = rows[limit]
        results[key] = {name: cutoff_metrics(cases, rs, k, indexed) for name, rs in arms.items()}
        results[key]["paired"] = deltas(arms["grep"], arms[candidate], k)
    prior = data / "evaluations" / "loopforge-dev-retrieval-metrics.json"
    same_prior = None
    if prior.exists():
        old = json.loads(prior.read_bytes())
        if old["datasetSha256"] == digest and old["snapshot"] == snapshot:
            previous = {r["id"]: r["results_at_50"] for r in old["results"]["hybrid"]["cases"]}
            same_prior = sum(previous.get(r["id"]) == r["results_at_50"] for r in rows[50]["grep"])
    symbol_file = data / "serena" / (snapshot["index_version"] + ".json")
    report = dict(candidate=candidate, namedProbes=probes, snapshot=snapshot, datasetSha256=digest, split="dev", questions=len(cases),
                  sourceFiles=len(source_paths), indexedSourceFiles=len(indexed), functions=len(docs),
                  serenaSha256=hashlib.sha256(symbol_file.read_bytes()).hexdigest(), embedding=embedder.identity,
                  priorIdenticalGrepRankings=same_prior, modelCalls=0, results=results)
    report["rankingStrategy"] = "rrf"
    report["casesByRequestedLimit"] = {str(limit): arms for limit, arms in rows.items()}
    baseline_path = data / "evaluations" / f"loopforge-dev-routed-{candidate}.json"
    report["rerankingComparison"] = compare_saved_reranking(report, baseline_path)
    write_report(output, report)
    print(json.dumps(results), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/repopilot.db"))
    parser.add_argument("--candidate", choices=("serena", "auto"), default="serena")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(f"data/evaluations/loopforge-dev-routed-{args.candidate}-rrf.json")
    asyncio.run(run(args.db, output, args.candidate))
