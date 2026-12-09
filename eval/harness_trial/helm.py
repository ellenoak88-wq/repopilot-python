"""Replay the actual three-section Helm introduction and its conditional-failure follow-up."""

import argparse
import asyncio
import json
from pathlib import Path
from time import monotonic

from dotenv import load_dotenv
from eval.cross_repo import bench
from eval.harness_trial.run import invoke
from repopilot.agent import ask_agent
from repopilot.context_budget import policy
from repopilot.models import select_model


QUESTIONS = (
    "给第一次接触 Helm 的开发者介绍这个项目。分为使用场景、解决的问题、整体架构三节。用一次安装串起架构。",
    "保留刚才的三节，把安装例子换成安装失败。解释什么条件下会清理已创建的资源，并给出依据。",
)


async def replay(src, root):
    """Restore each arm's own first turn, preserve cited lines, and time both requests."""
    root.mkdir(parents=True, exist_ok=False)
    version = bench.load("repositories.json")["helm/helm"]
    texts = bench.snapshot(src, "helm/helm", version)
    corpus = root / "corpus.json"
    corpus.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    files = [dict(path=p, content=t) for p, t in sorted(texts.items())]
    repo = dict(
        id="helm/helm",
        sha=version["sha"],
        url="https://github.com/helm/helm",
        indexVersion=version["sha"],
    )
    config = select_model("deepseek-flash", "default")
    if config["base"] != "https://api.deepseek.com" or not config["key"]:
        raise ValueError("需要相同的官方模型路由")
    await asyncio.to_thread(invoke, root / "probe", corpus, {"preflight": True}, config)

    async def arm(name):
        history = []
        for i, question in enumerate(QUESTIONS):
            started = monotonic()
            if name == "sdk":
                result = await asyncio.to_thread(
                    invoke,
                    root / "sdk",
                    corpus,
                    dict(question=question, sha=repo["sha"], resume=bool(i)),
                    config,
                )
            else:
                raw = await ask_agent(
                    repo=repo,
                    files=files,
                    question=question,
                    history=history,
                    config=config,
                    context_policy=policy(config),
                )
                cited = set(raw["evidenceSnapshot"]["citedIds"])
                result = dict(
                    status="ok",
                    answer=raw["answer"],
                    usage=raw.get("usage"),
                    sources=[
                        {k: s[k] for k in ("id", "path", "start", "end")}
                        for s in raw["sources"]
                        if s["id"] in cited
                    ],
                )
            result.update(
                sha=repo["sha"],
                question=question,
                seconds=round(monotonic() - started, 2),
            )
            (root / f"{name}-{i+1}.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            if result["status"] != "ok":
                break
            history.append(
                dict(
                    id=i + 1,
                    repoSha=repo["sha"],
                    indexVersion=repo["indexVersion"],
                    question=question,
                    answer=result["answer"],
                )
            )

    await asyncio.gather(arm("sdk"), arm("baseline"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("src", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    load_dotenv()
    asyncio.run(replay(args.src.resolve(), args.out.resolve()))
