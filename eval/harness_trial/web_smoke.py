"""Exercise the web chat API, source links, execution inspector and SDK in a disposable store."""

import argparse
import asyncio
import json
import uuid
from pathlib import Path

import httpx
from dotenv import load_dotenv
from repopilot.server import create_app
from repopilot.store import Store
from repopilot.trajectory import part
from eval.harness_trial.run import invoke


async def smoke(root):
    """Submit through the normal HTTP route, then check the saved answer and observable tool details."""
    root.mkdir(parents=True, exist_ok=False)
    store = Store(":memory:")
    fixture = json.loads(Path("tests/demo.json").read_text(encoding="utf-8"))
    store.save_repository(fixture["meta"], fixture["files"])

    async def trial(*, repo, files, question, config, progress, **kwargs):
        texts = {f["path"]: f["content"] for f in files}
        corpus = root / "corpus.json"
        corpus.write_text(json.dumps(texts), encoding="utf-8")
        await asyncio.to_thread(
            invoke, root / "gate", corpus, {"preflight": True}, config
        )
        result = await asyncio.to_thread(
            invoke, root / "run", corpus, {"question": question}, config
        )
        if result["status"] != "ok":
            raise ValueError(result["error"])
        log = next((root / "run" / "home").rglob("session.v4.jsonl"))
        calls = {}
        for line in log.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            data = e.get("data", {})
            if e["type"] == "tool/call":
                calls[data["callId"]] = data
            elif e["type"] == "tool/result":
                msg = data["message"]
                call = calls[msg["toolCallId"]]
                progress.observe(
                    dict(
                        stepId=call["callId"],
                        kind="tool",
                        label=call["name"],
                        round=call["step"],
                        status="failed" if msg["isError"] else "done",
                    ),
                    [
                        part("input", "参数", call["arguments"]),
                        part("output", "结果", msg["content"]),
                    ],
                )
        for s in result["sources"]:
            s["text"] = "\n".join(
                texts[s["path"]].split("\n")[s["start"] - 1 : s["end"]]
            )
        return dict(answer=result["answer"], sources=result["sources"], trace=[])

    app = create_app(store=store, agent=trial, port=3211)
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211"
            ) as client,
        ):
            ident = str(uuid.uuid4())
            body = dict(
                runId=ident,
                repo=fixture["meta"]["id"],
                model="deepseek-flash",
                question="读 README，给出本地启动服务的命令，并引用对应原文。",
            )
            start = await client.post("/api/chat/runs", json=body)
            start.raise_for_status()
            params = dict(
                repo=body["repo"], run=ident, session=start.json()["sessionId"]
            )
            events = await client.get("/api/chat/run/events", params=params)
            last = json.loads(
                [x[6:] for x in events.text.splitlines() if x.startswith("data: ")][-1]
            )
            if last["type"] != "done":
                raise ValueError(str(last.get("error")))
            payload = last["result"]
            steps = (await client.get("/api/chat/run/execution", params=params)).json()[
                "steps"
            ]
            read = next(s for s in steps if s["label"].endswith("read_file"))
            detail = (
                await client.get(
                    "/api/chat/run/execution", params={**params, "step": read["stepId"]}
                )
            ).json()
            assert {"input", "output"} <= {p["tab"] for p in detail["parts"]}
            assert payload["sources"] and "[S1]" in payload["answer"]
            summary = dict(
                accepted=start.status_code,
                terminal=last["type"],
                tools=len(steps),
                readDetails=[p["tab"] for p in detail["parts"]],
                answer=payload["answer"],
                sources=payload["sources"],
            )
            (root / "result.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    load_dotenv()
    asyncio.run(smoke(args.out.resolve()))
