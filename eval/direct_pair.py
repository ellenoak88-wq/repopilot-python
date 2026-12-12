"""Compare production and in-context answering in separate offline CLI processes.

Run each arm with the same Python checkout, model, and frozen public corpora.
Only the direct worker temporarily replaces the investigation class and instructions.
Never import the worker entry point into an application process.
"""
import argparse
import asyncio
from collections.abc import Awaitable
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from time import monotonic
import traceback
from typing import Any
from unittest.mock import patch

from dotenv import load_dotenv

from eval.chat_metrics import covered_groups
from eval.harness_trial.helm import QUESTIONS
from eval.run_loopforge import read_dataset, validate
from repopilot import agent
from repopilot.context_budget import policy
from repopilot.investigation import (
    INSTRUCTIONS, PROOF, CitationRangeError, Investigation, ReviewedFact,
    resolve_line_proof, schema, tool,
)
from repopilot.models import select_model


REVISION = "4520f974ccc1e2c7f2703ebfadd4e7b8ea92c07a"
DIRECT_PROMPT = INSTRUCTIONS.split("用 review_facts 提交每项结论", 1)[0] + """
调查充分后，直接在本轮上下文中用 review_facts 一次提交给用户的完整 Markdown 正文和引文表，无人替你改写。
保留用户指定的格式与范围，直白解释关键机制、条件和例外。不要把调查过程、内部编号或技术报错写入正文。
正文每个关键判断就近标 [E1]、[E2] 等，按 evidence 数组从 1 开始编号，每项至少使用一次。
每项填写已读 S 编号和文件绝对起止行，选择直接支持判断的最小连续范围，分开的依据分别标注。
优先保留决定结果的实现，不能只引多个相似的入口。只引用已读原文，不能把搜索预览或历史当作证据。
问题要求画图，或介绍整体架构且有足够依据时，使用 mermaid 围栏画流程图，在图外正文标注依据。
局部不确定时先回答可核实部分，再说明缺口。完全缺乏依据时仅说明缺口，提交空 evidence 和 insufficient=true。
收到校验错误后，可以继续查证或修正引文，再提交完整答案。"""
SUBMIT = tool("review_facts", "直接提交完整答案，正文 [E1] 指向 evidence 第 1 项，依此类推。",
              schema({"answer": {"type": "string"}, "evidence": {"type": "array", "items": PROOF, "maxItems": 64},
                      "insufficient": {"type": "boolean", "description": "仅在完全无法回答时设为 true"}},
                     ["answer", "evidence", "insufficient"]))
MARKER = re.compile(r"\[E([1-9][0-9]?)\]")


class DirectInvestigation(Investigation):
    """Use the existing tool loop but submit the final Markdown in place of intermediate findings."""

    @property
    def tools(self):
        """Keep normal plan, lookup and read tools and change only the terminal schema."""
        return [SUBMIT if t["function"]["name"] == "review_facts" else t for t in super().tools]

    async def run(self, name, args):
        """Validate every marker and line before allocating IDs, including after a rejected attempt."""
        if name != "review_facts" or not self.facts or self.findings:
            return await super().run(name, args)
        text, refs = args.get("answer"), args.get("evidence")
        if not isinstance(text, str) or not text.strip() or not isinstance(refs, list) or len(refs) > 64:
            raise ValueError("请提交完整正文与最多 64 条引文")
        if not refs and args.get("insufficient") is not True:
            raise ValueError("缺少仓库证据，请读取相关原文后提交")
        if refs and args.get("insufficient") is True:
            raise ValueError("部分有依据时请设置 insufficient=false")
        numbers = {int(n) for n in MARKER.findall(text)}
        if numbers != set(range(1, len(refs) + 1)) or re.search(r"\[[ES]\d", MARKER.sub("", text)):
            raise CitationRangeError("正文请仅使用 [E1] 至 [E%d]，与引文表逐一对应" % len(refs))
        proofs = [resolve_line_proof(ref, self.opened, f"E{i}", visible_lines=self.visible_lines,
                                     checks=self.review_checks) for i, ref in enumerate(refs, 1)]
        for p in proofs:
            p["source"] = self.cite(dict(path=p["path"], start=p["startLine"], end=p["endLine"],
                                         text=p["quote"]))["id"]
        rendered = MARKER.sub(lambda m: "[" + proofs[int(m[1])-1]["source"] + "]", text)
        # The shared loop stops on findings. This row is never exported as a checked per-fact claim.
        self.findings = [ReviewedFact(fact=1, finding=rendered, evidence=proofs)]
        self.record("直接提交" if refs else "声明缺少依据", f"{len(refs)} 条引用")
        return {"accepted": True}

    def answer(self, *, submission_missing=False) -> Any:
        """Return untrusted model text verbatim, or an empty result when corrections ran out."""
        return self.findings[0]["finding"] if self.findings else ""


def load_inputs(db_path, helm_path):
    """Check both frozen snapshots and load public files without opening any application database."""
    snapshot, cases, digest = read_dataset()
    rid = snapshot["repo"]
    db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        validate(db, snapshot, cases)
        repo = json.loads(db.execute("SELECT metadata FROM repositories WHERE id=?", (rid,)).fetchone()[0])
        files = [dict(path=p, content=t) for p,t in db.execute(
            "SELECT path,content FROM files WHERE repo=? ORDER BY path", (rid,))]
    finally:
        db.close()
    sha = json.loads(helm_path.with_name("baseline-1.json").read_bytes())["sha"]
    versions = json.loads(Path("eval/cross_repo/repositories.json").read_bytes())
    if sha != versions["helm/helm"]["sha"]:
        raise ValueError("Wrong Helm snapshot")
    corpus = json.loads(helm_path.read_bytes())
    helm = dict(id="helm/helm", sha=sha, indexVersion=sha, url="https://github.com/helm/helm")
    return repo, files, [c for c in cases if c["split"] == "dev"], digest, helm, [
        dict(path=p, content=t) for p,t in sorted(corpus.items())]


def score(result, groups) -> dict[str, Any]:
    """Join the final printed IDs to exact snapshot ranges after the agent has finished."""
    ids = set(re.findall(r"\[(S\d+)\]", result["answer"]))
    sources = result["sources"]
    cited = [{k: s[k] for k in ("id", "path", "start", "end", "text")} for s in sources if s["id"] in ids]
    trace = result["trace"]
    labels = [e["label"] for e in trace]
    return dict(status="ok" if result["answer"].strip() else "empty", answer=result["answer"],
                usage=result["usage"], sources=cited, unknown=sorted(ids-{s["id"] for s in sources}),
                labels=labels, corrections=labels.count("回答校验未通过"), toolCalls=result["toolCalls"],
                tools=[e["tool"] for e in trace if e["label"] == "工具调用"],
                covered=sorted(covered_groups(groups,cited)), read=sorted(covered_groups(groups,sources)))


async def run_arm(args):
    """Run one arm once, preserving failures and using only its own first turn for the follow-up."""
    config = select_model("deepseek-flash", "default")
    if config["base"] != "https://api.deepseek.com" or not config["key"]:
        raise ValueError("需要配置官方 DeepSeek 模型")
    repo, files, cases, dataset, helm, hfiles = load_inputs(args.database, args.helm)
    if len(cases) != 28 or sum(c["answerable"] for c in cases) != 26:
        raise ValueError("Unexpected development set")
    corpus_hash = {meta["id"]: hashlib.sha256(json.dumps(content, ensure_ascii=False).encode()).hexdigest()
                   for meta,content in [(repo,files),(helm,hfiles)]}
    if args.cases:
        candidates = {c["id"] for c in cases} | {"helm"}
        if not set(args.cases) <= candidates:
            raise ValueError("Use LoopForge dev IDs or helm for both turns")
    dest = args.output / args.arm
    dest.mkdir(parents=True, exist_ok=False)
    gate = asyncio.Semaphore(3)

    async def one(cid, question, meta, inputs, groups, history=None):
        async with gate:
            row: dict[str, Any] = dict(id=cid, arm=args.arm, revision=REVISION, model=config["model"], effort=config["effort"],
                       question=question, sha=meta["sha"], corpus=corpus_hash[meta["id"]],
                       dataset=dataset if cid.startswith("LF-") else None, required=len(groups))
            started = monotonic()
            try:
                result = await asyncio.wait_for(agent.ask_agent(
                    repo=meta, files=inputs, question=question, config=config, context_policy=policy(config),
                    history=history, compose_final=args.arm=="baseline"), timeout=540)
                row.update(score(result, groups))
            except Exception as exc:
                row.update(status="error", error=type(exc).__name__, cause=type(exc.__cause__).__name__,
                           frames=[(Path(s.filename).name, s.name, s.lineno)
                                   for s in traceback.extract_tb(exc.__traceback__)])
            row["seconds"] = round(monotonic()-started, 2)
            (dest/(cid+".json")).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
            print(args.arm, cid, row["status"], row.get("error",""), len(row.get("covered",[])), row["required"],
                  row["seconds"], flush=True)
            return row

    async def follow():
        history = []
        for i, q in enumerate(QUESTIONS, 1):
            row = await one(f"helm-{i}", q, helm, hfiles, [], history)
            if row["status"] != "ok":
                return
            history.append(dict(id=i, repoSha=helm["sha"], indexVersion=helm["sha"], question=q, answer=row["answer"]))

    async def single(c):
        return await one(c["id"], c["question"], repo, files, c.get("evidence_groups", []))

    if args.cases:
        tasks: list[Awaitable[Any]] = [single(c) for c in cases if c["id"] in args.cases]
        if "helm" in args.cases:
            tasks.append(follow())
        await asyncio.gather(*tasks)
        return
    if (await single(cases[0]))["status"] != "ok":
        raise RuntimeError("First question failed")
    await asyncio.gather(follow(), *(single(c) for c in cases[1:]))


def main():
    """Require the pinned production source and isolate candidate-only substitutions in this CLI."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("arm", choices=["baseline","direct"])
    cli.add_argument("output", type=Path)
    cli.add_argument("--cases", nargs="+", help="Run a subset in a separate fresh directory")
    cli.add_argument("--database", type=Path, default=Path("data/dynamic-pair-snapshot.db"))
    cli.add_argument("--helm", type=Path, default=Path("data/benchmarks/dsh-helm-471001c/corpus.json"))
    args = cli.parse_args()
    if subprocess.run(["git","diff","--quiet",REVISION,"--","repopilot"]).returncode:
        raise RuntimeError("Use the 4520f97 application source")
    load_dotenv(".env")
    if args.arm == "baseline":
        asyncio.run(run_arm(args))
    else:
        with patch.object(agent,"Investigation",DirectInvestigation), patch.object(agent,"INSTRUCTIONS",DIRECT_PROMPT):
            asyncio.run(run_arm(args))


if __name__ == "__main__":
    main()
