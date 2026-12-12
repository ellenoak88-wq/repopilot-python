"""Read-only measurements for a user-selected turn. No model calls or host file access."""
import asyncio
import hmac
import json
import os
import re

from .investigation import Investigation
from .release import app_release


def with_review_ref(turn):
    key = os.getenv("FEEDBACK_REVIEW_KEY")
    if key:
        identity = f"{turn['id']}:{turn['sessionId']}:{turn.get('repoSha')}"
        signature = hmac.digest(key.encode(), identity.encode(), "sha256").hex()
        return {**turn, "reviewRef": f"{turn['id']}.{signature}"}
    return turn


def authorized_turn(store, ref):
    if not isinstance(ref, str) or not re.fullmatch(r"[1-9][0-9]{0,17}\.[a-f0-9]{64}", ref):
        return None
    cid = int(ref.split(".")[0])
    row = store._one("SELECT repo,session_id,payload FROM chats WHERE id=?", (cid,))
    if not row:
        return None
    turn = json.loads(row["payload"])
    signature = with_review_ref({**turn, "id": cid, "sessionId": row["session_id"]}).get("reviewRef", "")
    if not hmac.compare_digest(signature, ref):
        return None
    return row["repo"], turn


async def measure(store, spec, *, documents=None):
    """Measure a frozen turn, supplying live indexes only for version-checked contextual replay."""
    if str(spec.get("action", "")).startswith("issue-"):
        from .issue_capture import inspect_issue
        return await inspect_issue(store, spec, documents)
    item = authorized_turn(store, spec.get("ref"))
    if not item:
        return {"missing": "缺少已授权的原始回答，或该回答已删除。"}
    rid, turn = item
    if spec.get("action") == "locate-path":
        from .feedback_paths import locate
        from .store import index_version
        repo = store.get(rid)
        if not repo or turn.get("versionInferred") or repo["sha"] != turn.get("repoSha") or repo["indexVersion"] != turn.get("indexVersion"):
            return {"missing":"原回答使用的仓库快照不可用，请核对后手动指定预期文件。"}
        files = store.files(rid)
        if await asyncio.to_thread(index_version, repo["sha"], files) != turn["indexVersion"]:
            return {"missing":"仓库快照发生变化，请重新核对文件。"}
        clue = spec.get("clue")
        if not isinstance(clue,str) or len(clue)>4000:
            raise ValueError("文件线索格式无效。")
        return await asyncio.to_thread(locate, files, clue, turn.get("question",""))
    evidence = turn.get("evidenceSnapshot") or {}
    release = turn.get("appRelease") or ""
    result = {"repo": rid, "sha": turn.get("repoSha"), "release": release, "runnerRelease": app_release()}
    repo = store.get(rid)
    same = (repo and not turn.get("versionInferred") and repo["sha"] == turn.get("repoSha")
            and repo["indexVersion"] == turn.get("indexVersion"))
    reason = ""
    if not repo or not same:
        reason = "本机导入快照已变化或原版本未知。"
    elif release != app_release() or not re.fullmatch(r"[a-fA-F0-9]{7,40}", release):
        reason = "未运行原回答绑定的 RepoPilot 构建。"
    if spec["category"] == "answer":
        sid, quote = spec["source"], spec["quote"]
        source = next((s for s in turn.get("sources", []) if s["id"] == sid), None)
        if not source or sid not in evidence.get("citedIds", []):
            return {**result, "missing": "未找到所指定的最终引用。"}
        ticks = "`" * max(1, 1 + max(map(len, re.findall(r"`+", quote)), default=0))
        fence = "`" * max(3, len(ticks))
        forms = [f"{ticks}{quote}{ticks} [{sid}]", f"{fence}\n{quote}\n{fence}\n[{sid}]"]
        if not any(form in turn["answer"] for form in forms):
            return {**result, "missing": "该文字未作为逐字引文与指定来源同时出现在原回答中。"}
        result.update(path=source["path"], start=source["start"], end=source["end"],
                      originalHit=quote in source["text"])
    else:
        path = spec["expected"]
        records = evidence.get("retrieved")
        if not isinstance(records, list):
            return {**result, "missing": "该回答没有保存检索记录。"}
        result.update(path=path, originalHit=any(r["path"] == path for r in records))
    if reason:
        return {**result, "missing": reason}
    if repo is None:
        return {**result, "missing": "原仓库已删除。"}
    files = store.files(rid)
    from .store import index_version
    if await asyncio.to_thread(index_version, repo["sha"], files) != turn["indexVersion"]:
        return {**result, "missing": "快照校验失败。"}
    path = result["path"]
    inquiry = await asyncio.to_thread(Investigation, files, lambda chunk: {"id": "S1", **chunk}, lambda *a, **kw: None)
    if result["path"] not in inquiry.files:
        return {**result, "missing": "指定路径不在当时的导入文件范围内。"}
    if spec["category"] == "answer":
        inquiry.facts = ["复核引文"]
        opened = await inquiry.run("read_file", {"fact": 1, "path": path,
                                                 "start": result["start"], "end": result["end"]})
        if not isinstance(opened, dict) or "text" not in opened:
            return {**result, "missing": "原引用行无法重新读取。"}
        result["replayHit"] = spec["quote"] in opened["text"]
    else:
        steps = [t for t in turn.get("trace", []) if t["label"] == "查找入口" and t.get("terms")]
        if not steps or len(steps) > 40:
            return {**result, "missing": "缺少可完整重放的字面搜索轨迹。"}
        hits = []
        for step in steps:
            found = await inquiry.search(1, step)
            hits.append(path in found["matchingPaths"] or any(line["path"] == path for line in found["lines"]))
        result.update(replayHit=any(hits), searches=len(steps))
    return result
