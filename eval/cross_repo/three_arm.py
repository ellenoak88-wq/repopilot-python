"""Live three-arm cross-repository study. Run AB and C in separate CLI processes."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from time import monotonic
import traceback
from unittest.mock import patch

from dotenv import load_dotenv

from eval.cross_repo.bench import git, load, snapshot
from eval.direct_pair import DIRECT_PROMPT, REVISION, DirectInvestigation, score
from repopilot import agent
from repopilot.context_budget import policy
from repopilot.models import select_model


def digest(obj):
    """Fingerprint the exact material without credentials."""
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def save(path, row):
    """Refuse to overwrite earlier attempts, including failures."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as out:
        json.dump(row, out, ensure_ascii=False, indent=2)
    print(path.parent.name, row["id"], row["status"], row.get("error", ""), row.get("seconds"), flush=True)


def failure(exc):
    """Retain frame locations without recording model payloads or credentials."""
    return dict(status="error", error=type(exc).__name__, answer="", sources=[],
                frames=[(Path(f.filename).name, f.name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)])


async def live(args, config, run_pair=None):
    """Share the investigation in AB. C uses its own dialogue, tools and terminal schema."""
    versions = load("repositories.json")
    questions = load("questions.json")
    corpora = {}
    for repo, version in versions.items():
        text = snapshot(args.root, repo, version)
        files = [dict(path=p, content=text[p]) for p in sorted(text)]
        meta = dict(id=repo, sha=version["sha"], indexVersion=digest(files), url="https://github.com/"+repo)
        corpora[repo] = meta, files
    arms = ("C",) if args.worker == "C" else ("A", "B")
    gate = asyncio.Semaphore(3)
    tasks = {}

    async def run(q):
        cid, parent, repo = q["id"], q["parent"], q["repo"]
        meta, files = corpora[repo]
        history = []
        previous = None
        parent_failed = False
        if parent:
            prev = await tasks[parent]
            # Preassigned by repository order, never selected on parent answer quality.
            previous = arms[list(versions).index(repo) % len(arms)]
            p = prev[previous]
            parent_failed = p["status"] != "ok"
            history = [dict(id=1, repoSha=meta["sha"], indexVersion=meta["indexVersion"],
                            question=p["question"], answer=p["answer"])]
        base = dict(q, revision=REVISION, sha=meta["sha"], corpus=meta["indexVersion"],
                    history=previous, historyHash=digest(history), model=config["model"], effort=config["effort"])
        async with gate:
            started = monotonic()
            try:
                if parent_failed:
                    rows = {a: dict(status="parent_failed", answer="", sources=[]) for a in arms}
                else:
                    kwargs: dict = dict(repo=meta, files=files, question=q["question"], config=config,
                                  history=history, context_policy=policy(config))
                    if run_pair is None:
                        result = await asyncio.wait_for(agent.ask_agent(**kwargs, compose_final=False), 540)
                        rows = {"C": dict(score(result, []), seconds=round(monotonic()-started, 2))}
                    else:
                        rows = await run_pair(kwargs)
            except Exception as exc:
                rows = {a: dict(failure(exc), seconds=round(monotonic()-started, 2)) for a in arms}
            final = {a: dict(base, arm=a, **rows[a]) for a in arms}
            for a, row in final.items():
                save(args.output / "organizer" / a / (cid+".json"), row)
            return final

    for q in sorted(questions, key=lambda q: (int(q["id"].split("-")[-1]), q["id"])):
        tasks[q["id"]] = asyncio.create_task(run(q))
    await asyncio.gather(*tasks.values())


def main():
    """Pin the production checkout and isolate experimental patches to one worker."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("worker", choices=["AB", "C"])
    cli.add_argument("root", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    if git(Path.cwd(), "diff", "--name-only", REVISION, "--", "repopilot"):
        raise RuntimeError("Production code differs from the baseline")
    for a in args.worker:
        if (args.output / "organizer" / a).exists():
            raise FileExistsError("Choose a fresh output directory")
    load_dotenv(".env")
    config = select_model("deepseek-flash", "default")
    if config["base"] != "https://api.deepseek.com" or not config["key"]:
        raise ValueError("Official DeepSeek configuration required")
    if args.worker == "C":
        with patch.object(agent, "Investigation", DirectInvestigation), patch.object(agent, "INSTRUCTIONS", DIRECT_PROMPT):
            asyncio.run(live(args, config))
    else:
        from eval.cross_repo.frozen_writer import run_pair, capture
        with capture():
            asyncio.run(live(args, config, run_pair))


if __name__ == "__main__":
    main()
