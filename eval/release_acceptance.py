"""Replay held-out questions through the web chat API and grade frozen answers offline."""
import argparse
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

import httpx

from .chat_metrics import covered_groups, ratio

HERE = Path(__file__).parent


def ask(client, repo, session, question, model, effort):
    """Submit the same detached run as the web composer and collect its terminal event."""
    run_id = str(uuid.uuid4())
    body = dict(repo=repo, sessionId=session, question=question, runId=run_id, model=model, effort=effort)
    client.post("/api/chat/runs", json=body).raise_for_status()
    params = dict(repo=repo, session=session, run=run_id)
    deadline = time.monotonic() + 600
    with client.stream("GET", "/api/chat/run/events", params=params) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if time.monotonic() >= deadline:
                raise TimeoutError("十分钟内未收到完成事件")
            if line.startswith("data: "):
                event = json.loads(line[6:])
                if event["type"] == "done":
                    return event["result"]
                if event["type"] == "error" or event.get("state") in ("paused", "cancelled"):
                    raise RuntimeError(event.get("error") or event["state"])
    raise RuntimeError("问答流未返回最终回答")


def replay(client, snapshot, cases, model, effort):
    """Collect web responses in a dedicated test workspace; gold stays outside every request."""
    repo = snapshot["repo"]
    meta = client.get("/api/repo", params={"id": repo}).raise_for_status().json()["repo"]
    if (meta["sha"], meta["indexVersion"]) != (snapshot["repo_sha"], snapshot["index_version"]):
        raise ValueError("仓库快照与黄金集不一致")
    status = client.get("/api/status").raise_for_status().json()
    model = model or status["model"]
    report = dict(repo=repo, repoSha=meta["sha"], indexVersion=meta["indexVersion"], model=model,
                  effort=effort, release=status["appRelease"], protocol="web-release-v1", turns=[])
    sessions = {}
    for case in cases:
        row = {"id": case["id"], "question": case["question"]}
        report["turns"].append(row)
        try:
            group = case.get("sessionGroup") or case["id"]
            if group not in sessions:
                sessions[group] = client.post("/api/sessions/create", json={"repo": repo, "title": "发布验收"}).raise_for_status().json()
            saved = ask(client, repo, sessions[group]["id"], case["question"], model, effort)
            if (saved["repoSha"], saved["indexVersion"], saved["appRelease"]) != (
                    report["repoSha"], report["indexVersion"], report["release"]):
                raise ValueError("运行期间仓库或发布版本改变")
            row.update(runId=saved["runId"], answer=saved["answer"], sources=saved["sources"])
        except (httpx.HTTPError, RuntimeError, TimeoutError, ValueError) as exc:
            row["error"] = str(exc)
    # This endpoint replaces the checklist, so use a disposable evaluation workspace.
    try:
        previous = client.get("/api/checklist", params={"repo": repo}).raise_for_status().json()
        if previous.get("generating"):
            raise RuntimeError("自动清单仍在生成，请在后台任务结束后验收")
        plan = previous["plan"] or {}
        body = dict(repo=repo, generation="model", model=model, planId=plan.get("id"), revision=plan.get("revision", 0))
        result = client.post("/api/checklist/generate", json=body).raise_for_status().json()
        report["checklist"] = {"ok": result["plan"]["method"] == "model", "planId": result["plan"]["id"]}
    except (httpx.HTTPError, RuntimeError) as exc:
        report["checklist"] = {"ok": False, "error": str(exc)}
    return report


def grade(report, cases, reviews):
    """Score final citations after replay. Only independently observed task attempts count as usability trials."""
    total = hit = complete = answerable = 0
    observed = completed = 0
    known_runs = {r["runId"] for r in report["turns"] if r.get("runId")}
    if set(reviews) - known_runs or any(type(v) is not bool for v in reviews.values()):
        raise ValueError("人工验收记录必须以本报告的 runId 为键，值为 true 或 false")
    if [r["id"] for r in report["turns"]] != [c["id"] for c in cases]:
        raise ValueError("报告题号与保留集不一致")
    for row, case in zip(report["turns"], cases, strict=True):
        if row["question"] != case["question"]:
            raise ValueError("冻结的问题文本已变化")
        if row.get("runId") in reviews:
            observed += 1
            completed += reviews[row["runId"]]
        if case["answerable"]:
            groups = case["evidence_groups"]
            ids = set(re.findall(r"\[(S\d+)\]", row.get("answer", "")))
            covered = covered_groups(groups, [s for s in row.get("sources", []) if s["id"] in ids])
            total += len(groups)
            hit += len(covered)
            answerable += 1
            complete += len(covered) == len(groups)
    return dict(finalCitedEvidence=ratio(hit, total), fullyCitedAnswers=ratio(complete, answerable),
                chatCompleted=ratio(sum("answer" in r for r in report["turns"]), len(cases)),
                modelChecklistGenerated=ratio(int(report["checklist"]["ok"]), 1),
                observedBeginnerTaskCompleted=ratio(completed, observed))


def main():
    """Write an acceptance report or rescore it offline with optional human observations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:3211")
    parser.add_argument("--model")
    parser.add_argument("--effort", default="default")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rescore", action="store_true")
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--cases", type=Path, default=HERE / "loopforge.jsonl")
    parser.add_argument("--snapshot", type=Path, default=HERE / "loopforge.snapshot.json")
    args = parser.parse_args()
    data = args.cases.read_bytes()
    cases = [c for line in data.splitlines() if (c := json.loads(line))["split"] == "test"]
    snapshot = json.loads(args.snapshot.read_bytes())
    if not cases or len({c["id"] for c in cases}) != len(cases):
        parser.error("需要非空且题号唯一的 test 集合")
    digest = hashlib.sha256(data).hexdigest()
    if args.rescore:
        report = json.loads(args.output.read_bytes())
        if report["datasetSha256"] != digest:
            parser.error("题集指纹已变化")
    else:
        if args.output.exists():
            parser.error("请使用新的报告文件名；复评请加 --rescore")
        headers = {"Origin": args.url.rstrip("/")}
        if cookie := os.getenv("REPOPILOT_EVAL_COOKIE"):
            headers["Cookie"] = cookie
        with httpx.Client(base_url=args.url, headers=headers, timeout=300) as client:
            report = replay(client, snapshot, cases, args.model, args.effort)
        report["datasetSha256"] = digest
    reviews = json.loads(args.reviews.read_bytes()) if args.reviews else report.get("reviews", {})
    report["metrics"] = grade(report, cases, reviews)
    report["reviews"] = reviews
    args.output.parent.mkdir(parents=True, exist_ok=True)
    pending = args.output.with_suffix(args.output.suffix + ".tmp")
    pending.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    pending.replace(args.output)


if __name__ == "__main__":
    main()
