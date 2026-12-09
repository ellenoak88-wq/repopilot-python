"""Replay both executors on the same 26 frozen LoopForge questions and score their final sources."""

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path
from time import monotonic

from dotenv import load_dotenv
from eval.chat_metrics import covered_groups
from eval.harness_trial.run import invoke
from eval.run_loopforge import read_dataset, validate
from repopilot.agent import ask_agent
from repopilot.context_budget import policy
from repopilot.models import select_model


async def compare(database, root):
    """Send only the case question to each arm; join its cited lines with the gold groups after execution."""
    snapshot, cases, dataset_hash = read_dataset()
    db = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        validate(db, snapshot, cases)
        repo_id = snapshot["repo"]
        texts = dict(
            db.execute(
                "SELECT path,content FROM files WHERE repo=? ORDER BY path", (repo_id,)
            )
        )
        repo = json.loads(
            db.execute(
                "SELECT metadata FROM repositories WHERE id=?", (repo_id,)
            ).fetchone()[0]
        )
    finally:
        db.close()
    files = [dict(path=p, content=t) for p, t in texts.items()]
    root.mkdir(parents=True, exist_ok=False)
    corpus = root / "corpus.json"
    corpus.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    config = select_model("deepseek-flash", "default")
    if config["base"] != "https://api.deepseek.com" or not config["key"]:
        raise ValueError("需要相同的官方模型路由")
    print(
        "preflight",
        await asyncio.to_thread(
            invoke, root / "preflight", corpus, {"preflight": True}, config
        ),
        flush=True,
    )
    semaphore = asyncio.Semaphore(3)

    async def one(case, arm):
        async with semaphore:
            started = monotonic()
            try:
                if arm == "sdk":
                    out = await asyncio.to_thread(
                        invoke,
                        root / case["id"],
                        corpus,
                        {"question": case["question"], "sha": repo["sha"]},
                        config,
                    )
                    sources = out["sources"]
                else:
                    result = await ask_agent(
                        repo=repo,
                        files=files,
                        config=config,
                        question=case["question"],
                        context_policy=policy(config),
                    )
                    cited = set(result["evidenceSnapshot"]["citedIds"])
                    sources = [
                        {k: s[k] for k in ("id", "path", "start", "end")}
                        for s in result["sources"]
                        if s["id"] in cited
                    ]
                    out = dict(
                        status="ok",
                        answer=result["answer"],
                        usage=result.get("usage"),
                        sources=sources,
                    )
                refs = [
                    dict(
                        **s,
                        text="\n".join(
                            texts[s["path"]].split("\n")[s["start"] - 1 : s["end"]]
                        ),
                    )
                    for s in sources
                ]
                matched = covered_groups(case["evidence_groups"], refs)
            except Exception as exc:
                out, matched = dict(status="error", error=type(exc).__name__), set()
            row = dict(
                **out,
                arm=arm,
                id=case["id"],
                covered=sorted(matched),
                required=len(case["evidence_groups"]),
                seconds=round(monotonic() - started, 2),
                dataset=dataset_hash,
                sha=repo["sha"],
            )
            (root / (arm + "-" + case["id"] + ".json")).write_text(
                json.dumps(row, ensure_ascii=False), encoding="utf-8"
            )
            print(
                arm,
                case["id"],
                row["status"],
                len(matched),
                "/",
                row["required"],
                flush=True,
            )

    await asyncio.gather(
        *(
            one(c, arm)
            for c in cases
            if c["split"] == "dev" and c["answerable"]
            for arm in ("baseline", "sdk")
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    load_dotenv()
    asyncio.run(compare(args.database.resolve(), args.output.resolve()))
