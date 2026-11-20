"""Paired RepoQA Go evaluation of literal chunk search and Serena function lookup."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
from statistics import mean

from eval.compare_fusion import compare_groups
from eval.compare_serena import line_budget, symbol_index
from eval.run_loopforge import score, write_report
from eval.run_repoqa import RELEASE, SHA256, reference
from eval.serena_completion import ranking_summary
from repopilot.chunking import chunk_file
from repopilot.completion import complete, group_symbols
from repopilot.query_rewrite import rewrite_query
from repopilot.retrieval import search
from repopilot.routing import literal_search, plan_route


def grep(chunks, query):
    rewrite = rewrite_query(query)
    route = plan_route(rewrite.semantic, rewrite.terms)
    return literal_search(chunks, route.grep_terms, 50)


def measure(rows, case, arms):
    def lines(items):
        return sum(c["end"] - c["start"] + 1 for c in items[:5])

    budget = lines(arms["grep"])
    for arm, items in arms.items():
        row = score(case, items)
        ref = case["evidence_groups"][0]["any_of"][0]
        row["startLineHit5"] = any(c["path"] == ref["path"] and c["start"] <= ref["start"] <= c["end"]
                                   for c in items[:5])
        row["lines5"] = lines(items)
        row["equalBudgetHit5"] = score(case, line_budget(items[:5], budget))["hit_rate_at_5"]
        rows.setdefault(arm, []).append(row)


def aggregate(arms):
    results = {}
    for arm, rows in arms.items():
        if len({r["id"] for r in rows}) != 100 or len(rows) != 100:
            raise ValueError("Incomplete RepoQA Go experiment")
        results[arm] = dict(metrics=ranking_summary(rows), changesVsGrep=compare_groups(rows, arms["grep"]),
                            startLineHits5=sum(r["startLineHit5"] for r in rows),
                            equalGrepLineBudgetHits5=sum(r["equalBudgetHit5"] for r in rows),
                            meanLines5=mean(r["lines5"] for r in rows), cases=rows)
    return results


def run(args):
    raw = args.dataset.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError("RepoQA release digest mismatch")
    natural, named, manifests = {}, {}, []
    for repo in json.loads(gzip.decompress(raw))["go"]:
        files = repo["content"]
        chunks = [c for path in sorted(files) for c in chunk_file(path, files[path])]
        docs, meta = symbol_index(repo, args.python)
        if meta["serena"] != "2.1.0" or meta["processedFiles"] != len(files):
            raise ValueError("Unexpected Serena version or incomplete Go corpus")
        spans = group_symbols([{**{k: d[k] for k in ("path", "start", "end")}, "name": d["scope"]} for d in docs])
        by_name = {}
        for doc in sorted(docs, key=lambda d: (d["path"], d["start"], d["end"])):
            by_name.setdefault(doc["scope"].rsplit(".", 1)[-1], []).append(doc)

        for i, needle in enumerate(repo["needles"], 1):
            query = needle["description"]
            hits = grep(chunks, query)
            arms = dict(grep=hits, grep_completed=complete(hits, files, spans)[0],
                        chunk_bm25=search(chunks, query, 50), symbol_bm25=search(docs, query, 50))
            case = dict(id=f"{repo['repo']}#{i}", evidence_groups=[dict(any_of=[reference(needle, files[needle["path"]])])])
            measure(natural, case, arms)

            # A different task: the caller supplies the exact identifier, but no path, receiver or location.
            name = needle["name"]
            hits = grep(chunks, name)
            measure(named, case, dict(grep=hits, grep_completed=complete(hits, files, spans)[0],
                                      exact_symbol=by_name.get(name, [])[:50]))
        manifests.append(dict(repo=repo["repo"], sha=repo["commit_sha"], functions=len(docs), chunks=len(chunks), **meta))
        print(repo["repo"], len(natural["grep"]), flush=True)
    results = dict(description=aggregate(natural), knownName=aggregate(named))
    write_report(args.output, dict(dataset="RepoQA Go", release=RELEASE, sha256=SHA256, scored=100,
                                   protocols=dict(description="Original English descriptions only; same repository and top 50.",
                                                  knownName="Separate diagnostic: use target identifier as query for every arm.",
                                                  budget="Cap each top 5 at the corresponding grep top 5 total line count, in rank order."),
                                   repositories=manifests, results=results))
    for task, arms in results.items():
        print(task, {name: (r["metrics"]["5"]["completeQuestions"], r["metrics"]["50"]["completeQuestions"])
                     for name, r in arms.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True, help="Python with serena-agent 2.1.0")
    parser.add_argument("--dataset", type=Path, default=Path(f"data/benchmarks/repoqa/repoqa-{RELEASE}.json.gz"))
    parser.add_argument("--output", type=Path, default=Path("data/evaluations/repoqa-go-serena-vs-grep.json"))
    run(parser.parse_args())
