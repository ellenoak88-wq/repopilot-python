"""Compare the isolated SDK against the frozen public cross-repository evaluation suite."""

import argparse
import concurrent.futures
import hashlib
import json
import os
import subprocess
import uuid
from pathlib import Path
from time import monotonic

from eval.cross_repo import bench
from repopilot.context_budget import policy
from repopilot.models import select_model


IMAGE = "repopilot-harness-eval:0.2.3a3"


def invoke(folder, corpus, spec, config):
    """Run one bounded container with a single read-only corpus and a private session directory."""
    folder.mkdir(parents=True, exist_ok=True)
    code = Path(__file__).resolve().parent
    instance = "repopilot-sdk-trial-" + uuid.uuid4().hex
    args = [
        "docker",
        "run",
        "--rm",
        "--name",
        instance,
        "-i",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp:exec,size=256m,mode=1777",
        "-e",
        "HOME=/tmp",
        "-e",
        "DEEPSEEK_API_KEY",
        "-v",
        f"{code}:/app/eval/harness_trial:ro",
        "-v",
        f"{corpus}:/corpus.json:ro",
        "-v",
        f"{folder}:/trial",
        IMAGE,
        "/opt/trial/bin/python",
        "/app/eval/harness_trial/sdk_turn.py",
    ]
    limits = policy(config)
    payload = dict(
        folder="/trial",
        corpus="/corpus.json",
        model=config["model"],
        base=config["base"] + "/anthropic",
        output=limits["output"],
        window=limits["window"],
        **spec,
    )
    env = {
        **os.environ,
        "DEEPSEEK_API_KEY": "offline" if spec.get("preflight") else config["key"],
    }
    try:
        result = subprocess.run(
            args,
            input=json.dumps(payload).encode(),
            capture_output=True,
            env=env,
            timeout=280,
        )
    except subprocess.TimeoutExpired:
        subprocess.run(
            ["docker", "stop", "-t", "2", instance], capture_output=True, timeout=20
        )
        raise
    if result.returncode:
        diagnostic = result.stderr.decode(errors="replace").strip().splitlines()[-4:]
        raise RuntimeError(
            " ".join(diagnostic).replace(env["DEEPSEEK_API_KEY"], "[redacted]")[:900]
        )
    return json.loads(result.stdout)


def run(src, output, root):
    """Reject a mismatched tool set before the live run. Each follow-up restores only its own parent."""
    from dotenv import load_dotenv

    load_dotenv()
    config = select_model("deepseek-flash", "default")
    if config["base"] != "https://api.deepseek.com" or not config["key"]:
        raise ValueError("本试验要求已配置的 DeepSeek 官方路由")
    root.mkdir(parents=True, exist_ok=False)
    probe = root / "probe.json"
    probe.write_text('{"README.md":"probe"}', encoding="utf-8")
    print(
        "preflight",
        invoke(root / "preflight", probe, {"preflight": True}, config),
        flush=True,
    )
    revision = bench.git(bench.HERE, "rev-parse", "HEAD").decode().strip()
    questions = bench.load("questions.json")

    def run_repo(entry):
        repo, version = entry
        texts = bench.snapshot(src, repo, version)
        files = [dict(path=p, content=texts[p]) for p in sorted(texts)]
        digest = hashlib.sha256(
            json.dumps(files, ensure_ascii=False).encode()
        ).hexdigest()
        corpus = root / (repo.split("/")[1] + ".json")
        corpus.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
        prior = {}
        for q in (q for q in questions if q["repo"] == repo):
            parent, ident = q["parent"], q["id"]
            started = monotonic()
            if parent and prior[parent]["status"] != "ok":
                result = dict(status="parent_failed", answer="", sources=[])
            else:
                try:
                    result = invoke(
                        root / (parent or ident),
                        corpus,
                        dict(
                            question=q["question"],
                            sha=version["sha"],
                            resume=bool(parent),
                        ),
                        config,
                    )
                except (ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    result = dict(
                        status="error", answer="", sources=[], error=str(exc)[:900]
                    )
            row = dict(
                id=ident,
                repo=repo,
                sha=version["sha"],
                corpus=digest,
                parent=parent,
                question=q["question"],
                revision=revision,
                model=config["model"],
                effort=config["effort"],
                **result,
            )
            row["elapsedSeconds"] = round(monotonic() - started, 2)
            prior[ident] = row
            (root / (ident + ".result.json")).write_text(
                json.dumps(row, ensure_ascii=False), encoding="utf-8"
            )
            print(ident, row["status"], row.get("error", ""), flush=True)
        return prior

    with (
        output.open("x", encoding="utf-8") as sink,
        concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
    ):
        for group in pool.map(run_repo, bench.load("repositories.json").items()):
            for row in group.values():
                sink.write(json.dumps(row, ensure_ascii=False) + "\n")
            sink.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("sources", "output", "sessions"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    run(args.sources.resolve(), args.output.resolve(), args.sessions.resolve())
