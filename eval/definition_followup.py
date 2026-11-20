"""Live LF-014 citation audit. Run from the project root: python -m eval.definition_followup."""
from typing import Any

import argparse
import asyncio
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from unittest.mock import patch

from dotenv import load_dotenv
import httpx

from eval.chat_metrics import score_turn, summarize
from eval.run_loopforge import copy_corpus, read_dataset, validate, write_report
from repopilot.agent import ask_agent
from repopilot.auto_wiki import AutoWiki
from repopilot.hybrid import chunk_key
from repopilot.server import create_app
from repopilot.store import Store


async def run(output, extra_dev=False, resume=False):
    load_dotenv(".env")
    folder = Path("data/evaluations")
    folder.mkdir(exist_ok=True, parents=True)
    snapshot, cases, digest = read_dataset()
    case = next(c for c in cases if c["id"] == "LF-014")
    base = json.loads((folder / "loopforge-dev-initial-agentic-soft-v3.json").read_bytes())
    fingerprint = base["rescore"]["sourceFingerprint"]
    frozen = json.loads((folder / "paired-initial-cache" / fingerprint / "routed-LF-014.json").read_bytes())["intermediate"][:5]
    plan = [
        ("frozen-original", case["question"]),
        ("frozen-mechanism", "两个并行分支写同一工作区时，Runner 怎么保证它们拿到同一把锁？"),
        ("frozen-sufficient", "Runner 写入工作区输入前会先加锁吗？函数返回时会释放吗？"),
        ("live-original", case["question"]),
    ]
    cases_by_id = {c["id"]: c for c in cases if c["split"] == "dev" and c["answerable"]}
    plan = [(scenario, question, case) for scenario, question in plan]
    if extra_dev:
        for cid in ("LF-001", "LF-008"):
            extra = cases_by_id[cid]
            plan.append((f"live-{cid}", extra["question"], extra))
    report: dict[str, Any] = dict(model="gpt-5.4-mini", case=case["id"], split=case["split"], datasetSha256=digest,
                  snapshot=snapshot, frozenSource=fingerprint, plannedRuns=len(plan), runs=[])
    if resume and output.is_file():
        previous = json.loads(output.read_bytes())
        for key in ("model", "case", "split", "datasetSha256", "snapshot", "frozenSource", "plannedRuns"):
            if previous.get(key) != report[key]:
                raise ValueError(f"Cannot resume a different evaluation: {key}")
        runs = previous["runs"]
        expected = [(name, q, c["id"]) for name, q, c in plan]
        if [(r["scenario"], r["question"], r["case"]) for r in runs] != expected[:len(runs)]:
            raise ValueError("Saved scenarios differ from the evaluation plan")
        report = previous
    with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp) / "audit.db")) as store:
        async def agent(**kwargs):
            production = kwargs["retriever"]

            async def initial(query, limit):
                if scenario.startswith("frozen"):
                    result = {"actual": "frozen", "items": [indexed[chunk_key(x)] for x in frozen]}
                else:
                    result = await production(query, limit)
                initial_keys.extend(chunk_key(x) for x in result["items"])
                return result

            return await ask_agent(**{**kwargs, "retriever": initial})

        app = create_app(store=store, agent=agent, port=3211)
        with closing(sqlite3.connect((Path(tmp) / "audit.db").as_uri(), uri=True)) as db:
            copy_corpus(db, Path("data/repopilot.db").resolve(), snapshot["repo"], True)
        validate(store.db, snapshot, list({c["id"]: c for _, _, c in plan}.values()))
        indexed = {chunk_key(c): c for c in store.chunks(snapshot["repo"])}
        with patch.object(AutoWiki, "request"):  # No background authoring or extra provider calls in the scratch store.
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:3211") as client:
                for scenario, question, active_case in plan[len(report['runs']):]:
                    initial_keys = []
                    for attempt in range(2):
                        session = store.create_session(snapshot["repo"])
                        initial_keys.clear()
                        response = await client.post("/api/chat", json=dict(repo=snapshot["repo"], sessionId=session["id"],
                                                     question=question, model=report["model"], useLearning=False))
                        if response.is_success:
                            break
                        error = response.text[:250]
                        report.setdefault("failedAttempts", []).append(dict(scenario=scenario, status=response.status_code, error=error))
                        write_report(output, report)
                        if attempt or not any(marker in error for marker in ("无法连接模型服务", "(429)", "(502)", "(503)", "(504)")):
                            raise RuntimeError(f"{scenario}: {response.status_code} {error}")
                        await asyncio.sleep(2)
                    else:
                        raise RuntimeError(f"{scenario}: no successful chat response")
                    turn = response.json()
                    sources = turn["sources"]
                    initial_ids = [s["id"] for s in sources if chunk_key(s) in initial_keys]
                    definition = case["evidence_groups"][1]["any_of"][0]
                    definition_ids = [s["id"] for s in sources if active_case is case and s["path"] == definition["path"]
                                      and s["start"] <= definition["start"] and s["end"] >= definition["end"]
                                      and "LoadOrStore" in s["text"] and "mu.Lock()" in s["text"]]
                    answer = turn["answer"]
                    cited = set(re.findall(r"\[(S\d+)\]", answer))
                    actions = [row for row in turn["trace"] if row["label"] in ("补充检索", "阅读文件", "查看目录")]
                    row = dict(scenario=scenario, case=active_case["id"], question=question, model=turn["model"], initialIds=initial_ids,
                               initialContainsDefinition=bool(set(initial_ids).intersection(definition_ids)),
                               actions=actions, definitionIds=definition_ids, citedDefinitionIds=sorted(cited.intersection(definition_ids)),
                               answer=answer, sources=sources, trace=turn["trace"])
                    groups = active_case["evidence_groups"]
                    if scenario == "frozen-sufficient":
                        groups = groups[:1]  # This control asks only about the call site.
                    row["evidenceMetrics"] = score_turn(row, groups)
                    report["runs"].append(row)
                    report["metrics"] = summarize([r["evidenceMetrics"] for r in report["runs"]])
                    write_report(output, report)
                    print(scenario, [a["label"] for a in actions], "definition", definition_ids,
                          "cited", row["citedDefinitionIds"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/evaluations/loopforge-dev-definition-followup.json"))
    parser.add_argument("--extra-dev", action="store_true", help="Also test the Make target and port-validation questions in normal chat")
    parser.add_argument("--resume", action="store_true", help="Continue an interrupted run from its saved scenario prefix")
    args = parser.parse_args()
    asyncio.run(run(args.output, args.extra_dev, args.resume))
