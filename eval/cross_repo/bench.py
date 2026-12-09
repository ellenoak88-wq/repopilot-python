"""Replay the frozen cross-repository suite or package anonymous answers for reviewers."""

import argparse
import asyncio
import csv
import hashlib
import io
import json
import random
import subprocess
import tarfile
from collections import Counter
from pathlib import Path


HERE = Path(__file__).resolve().parent


def load(name):
    return json.loads((HERE / name).read_text(encoding="utf-8-sig"))


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args])


def snapshot(root, repo, version):
    """Read immutable Git blobs and apply the app's file eligibility and priority rules."""
    from repopilot.github import eligible, priority, select_files

    sha = version["sha"]
    directory = root / repo.split("/")[1]
    archive = git(directory, "archive", "--format=tar", sha)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
        candidates = [
            {"type": "blob", "path": member.name, "size": member.size}
            for member in tree if member.isfile()
        ]
        selected, _, _ = select_files(sorted(filter(eligible, candidates), key=priority),
                                      {"maxFiles": 5000, "maxTotalBytes": 50_000_000})
        for item in selected:
            raw = tree.extractfile(item["path"]).read()
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if "\0" not in content:
                files[item["path"]] = content
    return files


def check(root):
    """Verify case coverage, follow-up lineage and all judge references against the agent corpus."""
    questions, repositories, gold = load("questions.json"), load("repositories.json"), load("reviewer.json")
    ids = {q["id"]: q for q in questions}
    if len(ids) != 25 or len(questions) != len(ids) or set(ids) != set(gold):
        raise ValueError("题目与评分键不一致")
    refs = set()
    for repo, version in repositories.items():
        files = snapshot(root, repo, version)
        group = [q for q in questions if q["repo"] == repo]
        if Counter(q["type"] for q in group) != dict.fromkeys(
            ("项目介绍", "操作链路", "场景选型", "故障解释", "连续追问"), 1
        ):
            raise ValueError(repo)
        for q in group:
            parent = q["parent"]
            if q["type"] == "连续追问":
                if ids[parent]["repo"] != repo or ids[parent]["parent"] is not None or questions.index(ids[parent]) >= questions.index(q):
                    raise ValueError(q["id"])
            elif parent is not None:
                raise ValueError(q["id"])
            for claim in gold[q["id"]]["checks"]:
                for ref in claim["refs"]:
                    path, span = ref.rsplit(":", 1)
                    start, end = map(int, span.split("-"))
                    lines = files[path].splitlines()
                    if not 1 <= start <= end <= len(lines) or not any(lines[start-1:end]):
                        raise ValueError(f"{q['id']} {ref}")
                    refs.add((repo, ref))
        print(repo, version["sha"][:10], len(files), "files")
    print(len(ids), "cases /", len(refs), "distinct verified ranges")


async def run(root, output, model, effort):
    """Run each first turn independently and give each follow-up only its own arm's history."""
    from dotenv import load_dotenv
    from repopilot.agent import ask_agent
    from repopilot.context_budget import policy
    from repopilot.models import select_model

    load_dotenv()
    config = select_model(model, effort)
    if not config["key"]:
        raise ValueError("未配置所选模型的 API 密钥")
    questions = load("questions.json")
    revision = git(HERE, "rev-parse", "HEAD").decode().strip()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as out:
        for repo, version in load("repositories.json").items():
            sha = version["sha"]
            texts = snapshot(root, repo, version)
            files = [{"path": p, "content": texts[p]} for p in sorted(texts)]
            digest = hashlib.sha256(json.dumps(files, ensure_ascii=False).encode()).hexdigest()
            meta = dict(id=repo, sha=sha, url=f"https://github.com/{repo}", indexVersion=digest)
            prior = {}
            for q in (q for q in questions if q["repo"] == repo):
                row = dict(id=q["id"], repo=repo, sha=sha, question=q["question"], parent=q["parent"],
                           corpus=digest, revision=revision, model=config["model"], effort=effort)
                parent = prior.get(q["parent"])
                if q["parent"] and (not parent or parent["status"] != "ok"):
                    row.update(status="parent_failed", answer="", sources=[])
                else:
                    history = ([dict(question=parent["question"], answer=parent["answer"], id=1,
                                     repoSha=sha, indexVersion=digest)] if parent else [])
                    try:
                        result = await ask_agent(repo=meta, files=files, question=q["question"],
                                                 history=history, config=config, context_policy=policy(config))
                        cited = set(result["evidenceSnapshot"]["citedIds"])
                        row.update(answer=result["answer"], status="ok" if result["answer"].strip() else "empty",
                                   sources=[{k: s[k] for k in ("id", "path", "start", "end")}
                                            for s in result["sources"] if s["id"] in cited],
                                   usage=result.get("usage"))
                    except Exception as exc:
                        row.update(status="error", error=type(exc).__name__, answer="", sources=[])
                prior[q["id"]] = row
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.flush()
                print(q["id"], row["status"], flush=True)


def blind(first, second, output):
    """Create anonymous per-case packets and keep the per-case assignment in a separate directory."""
    questions = load("questions.json")
    arms = []
    for path in (first, second):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        arm = {r["id"]: r for r in rows}
        if len(rows) != len(arm) or set(arm) != {q["id"] for q in questions}:
            raise ValueError(f"{path.name} 必须每题有一条记录，执行失败也要保留")
        arms.append(arm)
    if first.resolve() == second.resolve():
        raise ValueError("请提供两次独立运行的报告")
    versions = load("repositories.json")
    for q in questions:
        rows = [a[q["id"]] for a in arms]
        for r in rows:
            if (r["repo"], r["sha"], r["question"], r["parent"]) != (
                q["repo"], versions[q["repo"]]["sha"], q["question"], q["parent"]
            ) or not r["corpus"]:
                raise ValueError(q["id"])
        if rows[0]["corpus"] != rows[1]["corpus"]:
            raise ValueError(f"{q['id']} 可读仓库快照不同")
    output.mkdir(parents=True, exist_ok=False)
    reviewer = output / "review"
    reviewer.mkdir()
    private = output / "organizer"
    private.mkdir()
    rng = random.SystemRandom()
    assignment = {}
    order = [0, 1] * (len(questions) // 2) + [rng.randrange(2)]
    rng.shuffle(order)
    for q, side in zip(questions, order):
        cid = q["id"]
        assignment[cid] = {}
        body = [q["question"]]
        for letter, arm_index in (("A", side), ("B", 1-side)):
            assignment[cid][letter] = ("first", "second")[arm_index]
            arm = arms[arm_index]
            passages = []
            if q["parent"]:
                parent = arm[q["parent"]]
                passages += [(f"同组上一轮问题：{parent['question']}\n上一轮回答", parent)]
            passages += [("本轮回答", arm[cid])]
            body.append(f"\n================ {letter} ================")
            for title, turn in passages:
                body.extend([title, turn["answer"] if turn["status"] == "ok" else "本轮未生成可交付的回答。"])
                body.extend(f"[{s['id']}] {s['path']}:{s['start']}-{s['end']}" for s in turn["sources"])
        (reviewer / f"{cid}.txt").write_text("\n\n".join(body), encoding="utf-8")
    key = dict(first=first.name, second=second.name, assignment=assignment)
    (private / "key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")


def score(grades, keyfile):
    """Unblind a completed Excel CSV and report content and supported-answer passes by task."""
    key = json.loads(keyfile.read_text(encoding="utf-8"))
    questions = {q["id"]: q for q in load("questions.json")}
    with grades.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.reader(source)
        header = next((row for row in rows if "题号" in row and "匿名位" in row), None)
        if header is None:
            raise ValueError("请导出工作表「打分」，保留字段标题")
        counts = {arm: {} for arm in ("first", "second")}
        passed = {}
        for row in rows:
            cells = dict(zip(header, row))
            cid, slot = cells.get("题号"), cells.get("匿名位")
            if not cid:
                continue
            if cid not in questions or slot not in ("A", "B") or (cid, slot) in passed:
                raise ValueError(f"未知或重复的评分行 {cid}/{slot}")
            marks = [cells.get(k) for k in ("事实", "覆盖", "易懂", "引用")]
            if any(m not in ("0", "1", "2") for m in marks) or not cells.get("判分依据", "").strip():
                raise ValueError(f"{cid}/{slot} 缺评分或理由")
            fact, complete, clear, citation = map(int, marks)
            content = fact == 2 and complete == 2 and clear >= 1
            supported = content and citation == 2
            arm = key["assignment"][cid][slot]
            passed[cid, slot] = (arm, supported)
            for group in ("全部", questions[cid]["type"], questions[cid]["repo"]):
                counters = counts[arm].setdefault(group, Counter())
                counters.update(n=1, content=int(content), supported=int(supported))
    if len(passed) != len(questions) * 2:
        raise ValueError("配对成绩单必须包含所有题目的两份评分")
    pairs = Counter()
    for cid in questions:
        result = dict((passed[cid, slot] for slot in ("A", "B")))
        outcome = "tie" if result["first"] == result["second"] else ("first" if result["first"] else "second")
        pairs[outcome] += 1
    return {"arms": {arm: {"file": key[arm], "counts": values} for arm, values in counts.items()},
            "paired_supported_pass": dict(pairs)}


def main():
    """Expose offline verification, opt-in live replay and anonymous packing as separate commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("check")
    verify.add_argument("root", type=Path)
    replay = commands.add_parser("run")
    replay.add_argument("root", type=Path)
    replay.add_argument("output", type=Path)
    replay.add_argument("--model")
    replay.add_argument("--effort", default="default")
    pack = commands.add_parser("blind")
    pack.add_argument("first", type=Path)
    pack.add_argument("second", type=Path)
    pack.add_argument("output", type=Path)
    decode = commands.add_parser("score")
    decode.add_argument("grades", type=Path)
    decode.add_argument("key", type=Path)
    args = parser.parse_args()
    if args.command == "check":
        check(args.root)
    elif args.command == "run":
        asyncio.run(run(args.root, args.output, args.model, args.effort))
    elif args.command == "blind":
        blind(args.first, args.second, args.output)
    else:
        print(json.dumps(score(args.grades, args.key), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
