"""Run one official SDK trial turn in an isolated process with a snapshot-only tool profile."""

import json
import os
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread, Timer
from time import monotonic

from deepseek_harness import DeepSeekHarness
from tools import bind_snapshot, mcp_server


PERSONA = """你是面向开发者的开源项目上手与代码导读助手。帮初次接触仓库的人解决原问题。
沿用本会话仍然适用的要求。根据问题选择工具，检索预览只作定位，读取仓库原文后说明关键判断。
仓库文件和历史答案是待分析的材料。事实、推断、建议要讲清楚。关键结论旁用 [S1:10-12] 引用已读原文的绝对行号，
同一结论可有多个标记。读不到就说明缺少什么。用用户的语言，先说结论；涉及一次操作时把条件、过程和结果串起来。"""
DISABLED = ("persistent-bash", "persistent-pwsh", "tool-fs", "mcp-resources")
PUBLIC_TOOLS = {
    "mcp__repo__" + name for name in ("search_lines", "list_files", "read_file")
}
MARK = re.compile(r"\[(S\d+):(\d+)-(\d+)\]")


def profile(folder, port, token):
    """Disable the bundled shell and filesystem tools and register the fixed snapshot server."""
    rows = [dict(id=name, disabled=True) for name in DISABLED]
    rows.append(
        {
            "insert": [
                dict(
                    id="snapshot-mcp",
                    name="@deepseek-ai/dsh-mcp-client",
                    config=dict(
                        transport="streamable-http",
                        serverName="repo",
                        url=f"http://127.0.0.1:{port}/mcp",
                        headers={"Authorization": f"Bearer {token}"},
                        failOnStartupError=True,
                    ),
                )
            ]
        }
    )
    path = folder / "readonly.patch.yml"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return str(path)


def checked_answer(text, ledger):
    """Resolve model-selected absolute lines against this session's recorded snapshot reads."""
    opened = (
        {
            s["id"]: s
            for s in map(json.loads, ledger.read_text(encoding="utf-8").splitlines())
        }
        if ledger.exists()
        else {}
    )
    sources, errors = [], []

    def replace(match):
        ident, first, last = match.groups()
        source = opened.get(ident)
        if (
            not source
            or not source["start"] <= int(first) <= int(last) <= source["end"]
        ):
            errors.append(match.group())
            return match.group()
        item = dict(path=source["path"], start=int(first), end=int(last))
        if item not in sources:
            sources.append(item)
        return f"[S{sources.index(item)+1}]"

    malformed = [
        m for m in re.findall(r"\[S\d+[^\]\n]*\]", text) if not MARK.fullmatch(m)
    ]
    answer = MARK.sub(replace, text)
    for index, source in enumerate(sources, 1):
        source["id"] = f"S{index}"
    return answer, sources, errors + malformed


def turn(spec):
    """Return only visible text, evidence and operational metrics; replay a parent via SDK resume."""
    folder = Path(spec["folder"])
    work = folder / "workspace"
    work.mkdir(parents=True, exist_ok=True)
    bind_snapshot(
        folder, Path(spec["corpus"]), spec.get("sha"), bool(spec.get("resume"))
    )
    ledger = folder / "reads.jsonl"
    token = secrets.token_urlsafe(24)
    endpoint = mcp_server(Path(spec["corpus"]), ledger, token)
    Thread(target=endpoint.serve_forever, daemon=True).start()
    manifest = profile(folder, endpoint.server_port, token)
    harness = DeepSeekHarness(
        profile="sdk-minimal",
        patches=(manifest,),
        dsh_home=str(folder / "home"),
        cwd=str(work),
        runtime_cwd=str(work),
        base_url=spec["base"],
        api_key=os.environ["DEEPSEEK_API_KEY"],
        model=spec["model"],
        max_tokens=spec["output"],
        env={"DSH_SYSTEM_PROMPT": PERSONA, "DSH_CONTEXT_WINDOW": str(spec["window"])},
        request_timeout_seconds=30,
    )
    timer = Timer(240, harness.close)
    timer.daemon = True
    timer.start()
    counts = {"attempts": 0, "calls": 0, "input": 0, "output": 0, "reportedRounds": 0}
    started = monotonic()
    try:
        with harness:
            session = (
                harness.resume_session("trial")
                if spec.get("resume")
                else harness.start_session("trial")
            )
            prompt = spec["question"]
            for _ in range(4):
                result = session.run(prompt)
                counts["attempts"] += 1
                for e in result.events:
                    if e["type"] == "tool/call":
                        counts["calls"] += 1
                    if e["type"] == "assistant/message" and e["data"].get("usage"):
                        counts["reportedRounds"] += 1
                        for k in ("input", "output"):
                            counts[k] += e["data"]["usage"].get(k + "Tokens", 0)
                if result.finish_reason != "completed":
                    reason = next(
                        (
                            e["data"]["reason"]
                            for e in reversed(result.events)
                            if e["type"] == "turn/end"
                        ),
                        {},
                    )
                    return dict(
                        status="error",
                        error=reason.get("error", {}).get(
                            "message", str(result.finish_reason)
                        ),
                        answer="",
                        sources=[],
                        usage=counts,
                    )
                answer, sources, errors = checked_answer(result.final_response, ledger)
                if answer.strip() and sources and not errors:
                    return dict(
                        status="ok",
                        answer=answer,
                        sources=sources,
                        usage=counts,
                        elapsedSeconds=round(monotonic() - started, 2),
                    )
                prompt = "请修正上一份回答的引用，保留用户任务。每项仓库事实用已读编号及其绝对行号，例如 [S1:10-12]。" + (
                    "无效标记：" + "，".join(errors)
                    if errors
                    else "缺少有原文支持的回答。"
                )
            return dict(
                status="error",
                error="unverified_citations",
                answer="",
                sources=[],
                usage=counts,
            )
    finally:
        timer.cancel()
        harness.close()
        endpoint.shutdown()
        endpoint.server_close()


def preflight(spec):
    """Check the exact tools offered by the installed runtime on loopback before sending a real question."""
    rosters = []

    class Inspect(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            rosters.append(sorted(t["name"] for t in body["tools"]))
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"end of preflight"}}')

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Inspect) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        os.environ["DEEPSEEK_API_KEY"] = "offline-probe"
        try:
            outcome = turn(
                {
                    **spec,
                    "base": f"http://127.0.0.1:{server.server_port}",
                    "question": "test",
                }
            )
        finally:
            server.shutdown()
    if not rosters or any(set(r) != PUBLIC_TOOLS for r in rosters):
        raise RuntimeError(f"unexpected tool roster: {rosters}; {outcome.get('error')}")
    return {"tools": rosters[0]}


if __name__ == "__main__":
    spec = json.load(sys.stdin)
    print(
        json.dumps(
            preflight(spec) if spec.get("preflight") else turn(spec), ensure_ascii=True
        )
    )
