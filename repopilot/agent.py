"""Evidence-first agent: bounded read-only tools, real streaming and cancellation."""
import asyncio
import json
import re
from time import perf_counter
from typing import Any
from urllib.parse import quote

import httpx

from .execution_view import usage_snapshot, tool_preview, line_ranges
from . import telemetry
from .chat_history import TOOLS as HISTORY_TOOLS
from .context_budget import handoff, packed, page, prepare_round
from .investigation import INSTRUCTIONS, CitationRangeError, Investigation
from .models import DEEPSEEK_FLASH, select_model, uses_responses
from .model_resilience import ChatRetry, ModelCircuits, TransientFailure, check_response, classify_provider_error
from .stream import consume_provider_stream

MAX_REGENERATIONS = 3
INITIAL_TOOL_ROUNDS = 12
REVISION_TOOL_ROUNDS = 6


async def ask_agent(*, repo, files, question, history=None, config=None, on_event=None, transport=None, summary=None, wiki_hints=None, continuation=None, document_search=None, document_types=(), checkpoint=None, progress=None, retry=None,
                    context_policy=None, history_view=None, history_archive=None, previous_summary="",
                    last_investigation=None, compaction_transport=None):
    """Validate cited text in Python and return failures to the same investigation for up to three revisions."""
    config = config or select_model()
    if not config["key"]:
        raise ValueError("请先为所选模型配置 API Key，再发送问题。")
    retry = retry or ChatRetry(config, ModelCircuits())
    sources, trace = [], []
    evidence_log = []

    def remember(tool, items):
        if tool not in {"读取原文", "文件名匹配"}:
            telemetry.record_hits("grep" if tool == "grep" else "semantic" if tool == "文档语义检索" else "ranked", len(items))
        for item in items:
            start = item.get("start", item.get("line"))
            row = {"tool": tool, "path": item["path"], "start": start, "end": item.get("end", start)}
            if tool == "文档语义检索" and isinstance(start, int) and item.get("excerpt"):
                row["end"] = min(row["end"], start + len(item["excerpt"].splitlines()) - 1)
            if item.get("id"):
                row["id"] = item["id"]
            evidence_log.append(row)

    def remember_hits(hits):
        remember("grep", hits.get("lines", []))
        remember("文件名匹配", [{"path": p} for p in hits.get("matchingPaths", [])])
    usage_totals = {"input": 0, "output": 0, "reportedRounds": 0, "requests": 0,
                    "cachedInput": 0, "cacheReportedInput": 0, "cacheReports": 0}
    context_usage = None
    round_no = 0
    tool_calls = 0
    emit = on_event or (lambda _: None)

    def tally_usage(usage):
        for key, amount in usage_snapshot(usage).items():
            usage_totals[key] += amount

    def record(label, detail, **fields):
        entry = {"label": label, "detail": detail, "round": round_no, **fields}
        trace.append(entry)
        emit({"type": "step", **entry})

    def cite(chunk):
        for source in sources:
            if all(source[k] == chunk[k] for k in ("path", "start", "end")):
                return source
        source = {"id": f"S{len(sources) + 1}", **{k: chunk[k] for k in ("path", "start", "end")}, "text": chunk["text"][:9000],
                  "url": None if repo.get("demo") else f"{repo['url']}/blob/{repo['sha']}/{quote(chunk['path'], safe='/')}#L{chunk['start']}-L{chunk['end']}"}
        sources.append(source)
        emit({"type": "source", "source": source})
        return source

    inquiry = Investigation(files, cite, record, document_search, document_types)
    inquiry.visible_lines = {}
    async def step(name, operation, *, capture=False):
        if progress is None:
            return await operation()
        if not capture:
            value, _ = await progress.step(name, operation)
            return value
        a, b, c = len(sources), len(trace), len(evidence_log)

        async def with_state():
            result = await operation()
            investigation = dict(facts=inquiry.facts, opened=list(inquiry.opened),
                                 checked=list(inquiry.checked.values()), findings=inquiry.findings, reasons=inquiry.reasons.copy())
            return dict(result=result, sources=sources[a:], trace=trace[b:], evidence=evidence_log[c:],
                        investigation=investigation, usage=usage_totals.copy())

        value, replayed = await progress.step(name, with_state)
        if replayed:
            sources.extend(value["sources"])
            trace.extend(value["trace"])
            evidence_log.extend(value["evidence"])
            usage_totals.update(value["usage"])
            state = value["investigation"]
            inquiry.facts = state["facts"]
            inquiry.opened = {item["id"]: item for item in sources if item["id"] in state["opened"]}
            inquiry.checked = {item["fact"]: item for item in state["checked"]}
            inquiry.findings = state["findings"]
            inquiry.reasons = {int(k): v for k, v in state.get("reasons", {}).items()}
        return value["result"]

    messages: list[dict[str, Any]] = [{"role": "system", "content":
        f"仓库 {repo['id']}，提交 {repo['sha']}，已索引 {len(files)} 个文件。" + INSTRUCTIONS}]
    if wiki_hints:
        record("参考项目 Wiki", "、".join(item["title"] for item in wiki_hints))
        hints_text = json.dumps(wiki_hints, ensure_ascii=False)
        messages.append({"role": "user", "content": "以下是当前项目 Wiki 提供的未核实导航线索。"
                         "沿这些路径查找原始证据，回答前用当前索引核实。\n"
                         + (page(hints_text, 0, 512)[0] if context_policy else hints_text)})
    if summary:
        record("参考会话摘要", f"从较早的 {summary['olderTurns']} 轮中提取 {len(summary['topics'])} 个话题")
        messages.append({"role": "user", "content": (
            "以下旧对话摘要仅用于衔接话题。"
            "历史回答是待核实线索，请对照当前仓库原文核实。\n"
            + json.dumps(summary["topics"], ensure_ascii=False)
        )})
    if context_policy:
        messages[0]["content"] = messages[0]["content"].replace("首先调用 plan_search", "需要调查源码时首先调用 plan_search")
        messages[0]["content"] += (" 需要回看对话时先 search_history 或 read_history。只问过去说过什么可用 "
                                   "read_history 的 answer_quote 完成。混合问题仍须查当前 commit 的源码并 review_facts。")
        for h in history or []:
            messages.append({"role": "user", "content": "会话轮次 " + packed(h)})
        if last_investigation:
            messages.append({"role": "user", "content": "上轮调查记录，仅作定位线索：" + packed(last_investigation)})
    else:
        for h in (history or [])[-4:]:
            messages.extend([{"role": "user", "content": h["question"][:1500]}, {"role": "assistant", "content": re.sub(r"\[[SM]\d+\]", "", h["answer"])[:2500]}])
    if continuation:
        record("衔接连续追问", continuation["topic"])
        messages.append({"role": "user", "content":
            "以下会话记录仅用于理解追问中的指代。"
            "以当前问题为准，用当前仓库证据核实先前发现和文件线索。\n"
            + json.dumps(continuation, ensure_ascii=False, separators=(",", ":"))})
    messages.append({"role": "user", "content": question})
    archive_result = None
    compact_calls = 0
    context_stats = []
    history_answer = ""
    if context_policy and history_archive:
        async def archive_dialogue():
            usage = {}
            value, method = await handoff(previous_summary + "\n" + history_archive["material"],
                                          {**config, "contextOutput": context_policy["output"]},
                                          compaction_transport or transport, context_policy["input"], usage.update)
            return {"summary": value, "method": method, "start": history_archive["start"],
                    "end": history_archive["end"], "usage": usage}
        archive_result = await step("archive:history", archive_dialogue)
        tally_usage(archive_result["usage"])
        previous_summary = archive_result["summary"]
        compact_calls += 1
        record("压缩会话历史", f"第 {archive_result['start']}–{archive_result['end']} 条 · {archive_result['method']}")
    if previous_summary:
        messages.insert(1, {"role": "user", "content": "较早对话交接，仅作历史线索：" + previous_summary})
    responses_api = uses_responses(config["model"])
    deepseek = config["model"] == DEEPSEEK_FLASH
    effort = config.get("effort", "default")
    if deepseek and httpx.URL(config["base"]).host == "api.openai.com":
        raise ValueError("请配置 DEEPSEEK_API_KEY，或使用支持 deepseek-flash 的模型网关。")
    response_input = messages[:]
    if config["model"] in ("gpt-6.2-sol", "gpt-6.2-astra"):
        response_input[0] = {**response_input[0], "role": "developer"}
    submissions = 0
    deadline = INITIAL_TOOL_ROUNDS
    needs_lookup = False
    exchange_start = len(messages)

    def correction(reason, next_round, require_lookup=True):
        """Count one rejected submission and reserve a bounded tool window for its replacement."""
        nonlocal submissions, deadline, needs_lookup
        submissions += 1
        remaining = MAX_REGENERATIONS + 1 - submissions
        record("回答校验未通过", reason, submission=submissions, remaining=remaining)
        deadline = next_round + (REVISION_TOOL_ROUNDS if remaining else 0)
        needs_lookup = require_lookup
        if remaining:
            action = "先补搜或重新读取原文" if needs_lookup else "可直接在已读范围内重选行号"
            return f"{reason} 还可重新生成 {remaining} 次。{action}，再调用 review_facts 修正提交。"
        return reason

    async with httpx.AsyncClient(timeout=120, follow_redirects=False, transport=transport) as client:
        for round_index in range(INITIAL_TOOL_ROUNDS + MAX_REGENERATIONS * REVISION_TOOL_ROUNDS):
            if checkpoint:
                await checkpoint()
            if round_index >= deadline or inquiry.findings or history_answer:
                break
            round_no = round_index + 1
            available = inquiry.tools
            if history_view and history_view.params[2]:
                available = [*available, *HISTORY_TOOLS]
            if inquiry.facts and round_index == deadline - 1:
                available = [t for t in available if t["function"]["name"] == "review_facts"]
            emit({"type": "answer-reset"})
            record("模型分析", f"第 {round_index + 1} 轮")
            reasoning_enabled = effort not in ("default", "none") or (deepseek and effort == "default")
            budget = context_policy["output"] if context_policy else (16000 if reasoning_enabled else 4000)
            body: dict[str, Any]
            if responses_api:
                body = dict(model=config["model"], input=response_input, store=False, include=["reasoning.encrypted_content"],
                            tools=[{"type": "function", **t["function"], "strict": False} for t in available],
                            tool_choice="auto", max_output_tokens=budget)
                if config.get("effort", "default") != "default":
                    body["reasoning"] = {"effort": config["effort"]}
            else:
                body = dict(model=config["model"], messages=messages, tools=available,
                            tool_choice="auto")
                if deepseek:
                    body["max_tokens"] = budget
                    if effort != "default":
                        body["reasoning_effort"] = effort
                else:
                    body["max_completion_tokens"] = budget
            if on_event:
                body["stream"] = True
                if not responses_api:
                    body["stream_options"] = {"include_usage": True}
            if context_policy:
                key = "input" if responses_api else "messages"
                decision = await step(f"context:{round_index}", lambda: prepare_round(
                    body, key, exchange_start, context_policy, question=question, repo=repo, inquiry=inquiry,
                    trace=trace, previous=previous_summary, history=history, config=config,
                    transport=compaction_transport or transport, allow_model=compact_calls < 2))
                if decision["compacted"]:
                    if decision["attempted"]:
                        tally_usage(decision["usage"])
                    body[key][:] = decision["items"]
                    record("压缩调查上下文", f"估算 {decision['before']} → {decision['after']} token",
                           retained={sid: line_ranges(lines) for sid, lines in decision["shown"].items()})
                    previous_summary = decision["summary"]
                    compact_calls += int(decision["attempted"])
                    inquiry.narrow_reads = decision["narrow"]
                    for sid, lines in decision["shown"].items():
                        inquiry.note_visible(sid, lines)
                context_stats.append({k: v for k, v in decision.items() if k not in ("items", "summary", "shown")})
            key = "input" if responses_api else "messages"
            sent_items = body[key] if context_policy and decision["compacted"] else body[key][exchange_start:]
            for item in sent_items:
                if item.get("role") == "tool" or item.get("type") == "function_call_output":
                    payload = json.loads(item.get("output", item.get("content")))
                    if isinstance(payload, dict) and payload.get("id") in inquiry.opened and "text" in payload:
                        inquiry.note_visible(payload["id"], range(payload["start"], payload["end"] + 1))
            exchange_start = len(body[key])
            endpoint = "responses" if responses_api else "chat/completions"
            async def request_round():
                started = perf_counter()
                with telemetry.operation("llm.round") as span:
                    streaming = False
                    try:
                        async with asyncio.timeout(120):
                            async with client.stream("POST", f"{config['base']}/{endpoint}", json=body, headers={"Authorization": f"Bearer {config['key']}"}) as response:
                                await check_response(response)
                                streaming = on_event and "text/event-stream" in response.headers.get("content-type", "")
                                if streaming:
                                    result = await consume_provider_stream(
                                        response, responses_api, lambda _: None,
                                        capture_reasoning=deepseek,
                                    )
                                else:
                                    await response.aread()
                                    result = response.json()
                    except (httpx.HTTPError, TimeoutError) as e:
                        failure = TransientFailure("模型连接中断或请求超时，请稍后重试。")
                        failure.stream_started = bool(streaming)
                        raise failure from e
                    span.set_attribute("repopilot.round", round_index + 1)
                    usage = result.get("usage") or {}
                    telemetry.record_tokens(usage)
                    if result.get("status") == "incomplete":
                        raise ValueError("模型推理或输出达到预算上限，请降低思考强度或缩小问题范围。")
                    if result.get("error") or result.get("status") == "failed":
                        classify_provider_error(result.get("error"))
                        raise ValueError("模型响应失败，请重试或更换模型。")
                return [result, bool(streaming), round((perf_counter() - started) * 1000)]

            response_step = await step(f"model:{round_index}", lambda: retry.run(request_round, emit, checkpoint))
            result = response_step[0]
            reported = result.get("usage") or {}
            tally_usage(reported)
            if context_policy:
                actual = reported.get("input_tokens", reported.get("prompt_tokens"))
                measured = type(actual) is int and actual >= 0
                context_usage = dict(used=actual if measured else decision["after"], estimated=not measured,
                                     window=context_policy.get("window"), inputLimit=context_policy["input"],
                                     outputReserve=budget, model=config["model"], round=round_no)
            elapsed = f" · {response_step[2]} ms" if len(response_step) > 2 else ""
            counts = usage_snapshot(reported)
            tokens = f"输入 {counts['input']} / 输出 {counts['output']} tok" if counts["reportedRounds"] else "服务商未报告用量"
            record("模型返回", tokens + elapsed)
            emit({"type": "usage", "usage": usage_totals.copy(), "contextUsage": context_usage})
            if responses_api:
                output = result.get("output", [])
                response_input.extend(output)  # Includes reasoning.encrypted_content and call IDs.
                message = {"content": "\n".join(c.get("text") or c.get("refusal") or "" for o in output if o.get("type") == "message" for c in o.get("content", [])),
                           "tool_calls": [{"id": o["call_id"], "type": "function", "function": {"name": o["name"], "arguments": o["arguments"]}} for o in output if o.get("type") == "function_call"]}
            else:
                choice = (result.get("choices") or [{}])[0]
                if choice.get("finish_reason") in ("length", "content_filter"):
                    raise ValueError("模型输出未完成，请缩小问题。")
                message = choice.get("message")
            if not message:
                raise ValueError("模型未返回有效消息，请检查兼容接口。")
            calls = message.get("tool_calls") or []
            if not calls:
                hint = "调查尚未完成。先用 plan_search 拆解问题，再读取原文并调用 review_facts 提交结论与引文。"
                if inquiry.facts:
                    hint = correction("回答未通过工具提交，无法核对引文。", round_index + 1)
                feedback = {"role": "user", "content": hint}
                messages.extend([{**message, "role": "assistant"}, feedback])
                response_input.append(feedback)
                continue
            if len(calls) > 8:
                raise ValueError("模型请求的工具数量过多，请缩小问题范围。")
            tool_message = {"role": "assistant", "content": message.get("content") or None, "tool_calls": calls}
            if deepseek and message.get("reasoning_content") is not None:
                tool_message["reasoning_content"] = message["reasoning_content"]
            messages.append(tool_message)
            submitted = False
            for call in calls:
                if checkpoint:
                    await checkpoint()
                tool_calls += 1
                name = call["function"]["name"]
                async def execute_tool() -> Any:
                    started = perf_counter()
                    try:
                        args = json.loads(call["function"].get("arguments") or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("Invalid arguments")
                        if name == "review_facts":
                            if submitted:
                                raise ValueError("每次生成只接受一次提交")
                            if needs_lookup:
                                raise ValueError("上次校验后还没有补查原文，请先检索或读取相关文件")
                        if name not in {t["function"]["name"] for t in available}:
                            raise ValueError("Tool unavailable at this investigation stage")
                        with telemetry.operation("agent." + name):
                            if name in ("search_history", "read_history") and history_view:
                                output = history_view.read(args) if name == "read_history" else history_view.search(args)
                                if name == "read_history" and "answer_quote" in args:
                                    excerpt = args["answer_quote"]
                                    if (inquiry.facts or output["section"] == "investigation" or
                                            not isinstance(excerpt, str) or not excerpt.strip() or excerpt not in output["text"]):
                                        raise ValueError("仅可用指定对话页的逐字原文回答纯历史问题")
                                    output["quotedHistory"] = excerpt
                            else:
                                output = await inquiry.run(name,args)
                        if name == "plan_search" and isinstance(output, list):
                            for group in output:
                                if isinstance(group, dict) and isinstance(hits := group.get("hits"), dict):
                                    remember_hits(hits)
                        elif name == "search_lines":
                            remember_hits(output)
                        elif name == "search_docs_semantic":
                            remember("文档语义检索", output)
                        elif name == "read_file":
                            remember("读取原文", [output])
                    except (ValueError, KeyError, TypeError) as e:
                        record("工具参数需修正", str(e))
                        output = {"error": str(e), "requireLookup": not isinstance(e, CitationRangeError)}
                    return {"toolResult": output, "durationMs": round((perf_counter() - started) * 1000)}

                wrapped = await step(f"tool:{round_index}:{call['id']}", execute_tool, capture=True)
                timed = isinstance(wrapped, dict) and "toolResult" in wrapped
                output = wrapped["toolResult"] if timed else wrapped

                def report_call(value):
                    preview = tool_preview(call["function"].get("arguments"), value)
                    emit({"type": "tool-detail", "round": round_no, "callId": call["id"], "payload": preview})
                    source = value.get("id") if name == "read_file" and isinstance(value, dict) else None
                    record("工具调用", name, tool=name, callId=call["id"], elapsedMs=wrapped["durationMs"] if timed else None,
                           failed=isinstance(value, dict) and "error" in value, readSource=source)

                if name == "read_history" and isinstance(output, dict) and output.get("quotedHistory"):
                    report_call(output)
                    quote_text = re.sub(r"\[S(\d+)\]", r"〔历史来源 S\1〕", output["quotedHistory"])
                    history_answer = f"对话 · 第 {output['turn']} 条记录\n\n{quote_text}"
                    break
                if name == "review_facts" and not submitted:
                    submitted = True
                    if isinstance(output, dict) and "error" in output:
                        output = {"error": correction(output["error"], round_index + 1, output.get("requireLookup", True))}
                elif not submitted and name in {"read_file", "search_lines", "search_docs_semantic"} and not (
                    isinstance(output, dict) and "error" in output
                ):
                    needs_lookup = False
                if name == "read_file" and isinstance(output, dict) and "text" in output:
                    numbered = "\n".join(f"{n}: {line}" for n, line in
                                         enumerate(output["text"].split("\n"), output["start"]))
                    output = {**output, "text": numbered}
                report_call(output)
                encoded = json.dumps(output, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": encoded})
                if responses_api:
                    response_input.append({"type": "function_call_output", "call_id": call["id"], "output": encoded})
    answer = history_answer or inquiry.answer()
    cited = list(dict.fromkeys(p["source"] for row in inquiry.findings for p in row["evidence"]))
    if cited and not re.search(r"\[S\d+\]", answer):
        answer += "\n\n提示：本次回答缺少可核验的仓库引用。"
    emit({"type": "delta", "delta": answer})
    record("完成回答", f"{len(sources)} 个可追溯来源")
    telemetry.record_citations(len(cited))
    extras = {}
    if context_policy:
        extras.update(contextUsage=context_usage, investigationRecord=inquiry.export_record(repo, trace), contextRounds=context_stats)
    if archive_result:
        extras["historyCompaction"] = archive_result
    return dict(evidenceSnapshot={"retrieved": evidence_log, "citedIds": cited}, answer=answer, sources=sources, toolCalls=tool_calls, usage=usage_totals, trace=trace, mode="agent", model=config["model"], effort=config.get("effort", "default"), **extras)
