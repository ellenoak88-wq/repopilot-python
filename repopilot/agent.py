"""Evidence-first agent: bounded read-only tools, real streaming and cancellation."""
import asyncio
import json
import re
from time import perf_counter
from typing import Any
from urllib.parse import quote

import httpx

from .execution_view import usage_snapshot, tool_preview, line_ranges
from . import operations, telemetry
from .answer_writer import AnswerRequirements, compose_answer, writing_packet
from .chat_history import TOOLS as HISTORY_TOOLS
from .context_budget import RECOVERY_EXCERPT, handoff, packed, policy, prepare_round, request_size
from .investigation import INSTRUCTIONS, CitationRangeError, Investigation, LineProof
from .models import DEEPSEEK_FLASH, select_model, uses_responses
from .model_resilience import ChatRetry, ModelCircuits, ProviderRequestError, TransientFailure, check_response, classify_provider_error
from .trajectory import message_parts, part, structured_observer
from .stream import consume_provider_stream
from .writing_evidence import MAX_EXTRA_TOKENS, related_proofs

MAX_REGENERATIONS = 3
INITIAL_TOOL_ROUNDS = 12
REVISION_TOOL_ROUNDS = 6


async def ask_agent(*, repo, files, question, history=None, config=None, on_event=None, transport=None, summary=None, continuation=None, document_search=None, document_types=(), checkpoint=None, progress=None, retry=None,
                    context_policy=None, history_view=None, history_archive=None, previous_summary="",
                    last_investigation=None, compaction_transport=None, compose_final=True):
    """Investigate, validate up to three revisions, then compose Markdown from checked findings."""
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

    observer = getattr(progress, "observe", None)
    call_steps = {}
    candidate_steps = {}
    read_steps = {}
    final_parent = "question"

    def observe(step_id, kind, label, status, parts=(), **fields):
        """Publish only display projections; none of these records enter the provider request."""
        if observer:
            observer(dict(stepId=step_id, round=round_no, kind=kind, label=label, status=status, **fields), parts)

    observe("question", "question", "用户问题", "done", [
        part("input", "用户原文", getattr(progress, "original_question", question)),
        part("output", "实际执行的问题", question)])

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
                                 checked=list(inquiry.checked.values()), findings=inquiry.findings, reasons=inquiry.reasons.copy(),
                                 readIds={k: sorted(v) for k, v in inquiry.read_ids.items()},
                                 gapSizes=inquiry.gap_sizes.copy(), closedGaps=sorted(inquiry.closed_gaps))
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
            inquiry.read_ids = {int(k): set(v) for k, v in state.get("readIds", {}).items()}
            inquiry.gap_sizes = {int(k): v for k, v in state.get("gapSizes", {}).items()}
            inquiry.closed_gaps = set(state.get("closedGaps", []))
        return value["result"]

    messages: list[dict[str, Any]] = [{"role": "system", "content":
        f"仓库 {repo['id']}，提交 {repo['sha']}，已索引 {len(files)} 个文件。" + INSTRUCTIONS}]
    requirements = AnswerRequirements.from_dialogue(question, history)
    if requirements.context:
        messages.append({"role": "user", "content": "追问格式参考，以本轮要求为准，不作为证据。\n" + requirements.context})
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
                                          compaction_transport or transport, context_policy["input"], usage.update,
                                          structured_observer(observer, "archive", 0))
            return {"summary": value, "method": method, "start": history_archive["start"],
                    "end": history_archive["end"], "usage": usage}
        observe("archive", "compact", "压缩会话历史", "running",
                [part("input", "待归档对话", history_archive["material"]), part("input", "已有摘要", previous_summary)])
        archive_result = await step("archive:history", archive_dialogue)
        tally_usage(archive_result["usage"])
        observe("archive", "compact", "压缩会话历史", "done", [part("output", "实际使用的交接摘要", archive_result)])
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
    if observer:
        observe("context", "context", "上下文准备", "done",
                [part("input", "仓库版本", {"repo": repo["id"], "sha": repo["sha"]}),
                 *message_parts(response_input if responses_api else messages, tab="output")], parent="question")
    submissions = 0
    deadline = INITIAL_TOOL_ROUNDS
    submit_attempts = 0
    force_supported = True
    exchange_start = len(messages)
    next_reads: dict[int, dict] = {}
    recovery_pending = False
    recovery_attempted = False
    recovery_message = None
    recovery_source = None

    def remember_candidate(fact, hits):
        """Keep one snapshot location per planned fact as a starting point if the model stalls."""
        lines = hits.get("lines") or []
        paths = hits.get("matchingPaths") or []
        if lines or paths:
            line = lines[0]["line"] if lines else 1
            next_reads[fact] = dict(fact=fact, path=lines[0]["path"] if lines else paths[0],
                                    start=max(1, line - 3), end=line + 8)

    def correction(reason, next_round, require_lookup=True):
        """Count one rejected submission and reserve a bounded tool window for its replacement."""
        nonlocal submissions, deadline, submit_attempts
        submissions += 1
        remaining = MAX_REGENERATIONS + 1 - submissions
        record("回答校验未通过", reason, submission=submissions, remaining=remaining)
        deadline = next_round + (REVISION_TOOL_ROUNDS if remaining else 0)
        submit_attempts = 0
        if remaining:
            action = "先针对未确认的事项补搜或重新读取原文" if require_lookup else "可直接在已读范围内修正编号或行号"
            return f"{reason} 还可重新生成 {remaining} 次。{action}，再调用 review_facts 修正提交。"
        return reason

    async with httpx.AsyncClient(timeout=120, follow_redirects=False, transport=transport) as client:
        while submissions <= MAX_REGENERATIONS and not inquiry.findings and not history_answer:
            round_index = round_no
            submit_only = round_index >= deadline
            if submit_only and (not inquiry.facts or submit_attempts >= 2):
                break
            if checkpoint:
                await checkpoint()
            round_no = round_index + 1
            model_id = f"model:{round_no}"
            compact_id = f"compact:{round_no}"
            final_parent = model_id
            available = inquiry.tools
            if history_view and history_view.params[2]:
                available = [*available, *HISTORY_TOOLS]
            model_label = "模型请求"
            if recovery_pending and not recovery_attempted and not inquiry.opened and next_reads:
                recovery_attempted = True
                args = next(iter(next_reads.values()))
                recovery_id = f"recovery-read:{round_no}"
                observe(recovery_id, "tool", "自动读取检索命中", "running", [part("input", "调用参数", args)],
                        parent=f"model:{round_no-1}", related=candidate_steps.get(args["path"]))

                async def recover_source():
                    try:
                        with telemetry.observation("agent.read_file", "tool", args):
                            value = await inquiry.run("read_file", args)
                            telemetry.capture("output", value)
                    except ValueError as exc:
                        return {"error": str(exc)}
                    remember("读取原文", [value])
                    return value

                source = await step(recovery_id, recover_source, capture=True)
                tool_calls += 1
                observe(recovery_id, "tool", "自动读取检索命中", "failed" if "error" in source else "done",
                        [part("output", "工具返回", source)], preview=source.get("error", args["path"]), readSource=source.get("id"))
                record("自动读取检索命中", args["path"], tool="read_file", failed="error" in source, readSource=source.get("id"))
                if "id" in source:
                    recovery_source = source
                    read_steps[source["id"]] = recovery_id
                    numbered = "\n".join(f"{n}: {line}" for n, line in enumerate(source["text"].split("\n"), source["start"]))
                    recovery_message = {"role": "user", "content": RECOVERY_EXCERPT
                                        + packed({"id": source["id"], "fact": args["fact"], "path": source["path"], "text": numbered})}
                    (response_input if responses_api else messages).append(recovery_message)
                    call_steps[(id(recovery_message), None)] = recovery_id
            recovery_pending = False
            if submit_only:
                available = [t for t in available if t["function"]["name"] == "review_facts"]
                model_label = "提交结论" if not submit_attempts else "重试提交结论"
                instruction = ("资料收集已结束。请现在调用 review_facts，逐项提交结论。能确认的引用已读来源，"
                               "材料不足的说明具体缺口并提交空 evidence。允许部分回答。")
                if submit_attempts:
                    instruction = "上次未收到有效提交。" + instruction
                (response_input if responses_api else messages).append({"role": "user", "content": instruction})
                submit_attempts += 1
            emit({"type": "answer-reset"})
            record(model_label if submit_only else "模型分析", f"第 {round_index + 1} 轮")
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
            if submit_only and force_supported:
                target = {"name": "review_facts"}
                body["tool_choice"] = {"type": "function", **(target if responses_api else {"function": target})}
            if on_event:
                body["stream"] = True
                if not responses_api:
                    body["stream_options"] = {"include_usage": True}
            decision: dict[str, Any] = {}
            if context_policy:
                key = "input" if responses_api else "messages"
                decision = await step(f"context:{round_index}", lambda: prepare_round(
                    body, key, exchange_start, context_policy, question=question, repo=repo, inquiry=inquiry,
                    trace=trace, previous=previous_summary, history=history, config=config,
                    transport=compaction_transport or transport, allow_model=compact_calls < 2,
                    on_compact=(lambda before: observe(compact_id, "compact", "压缩调查上下文", "running",
                                 [part("input", "压缩前估算", before)])) if observer else None,
                    on_exchange=structured_observer(observer, compact_id, round_no)))
                if decision["compacted"]:
                    if decision["attempted"]:
                        tally_usage(decision["usage"])
                    if observer:
                        observe(compact_id, "compact", "压缩调查上下文", "done",
                                [part("input", "触发与预算", {"before": decision["before"], **context_policy}),
                                 *message_parts(body[key], calls=call_steps),
                                 part("output", "压缩结果", {"after": decision["after"], "method": decision["method"],
                                      "retainedLines": decision["shown"], "summary": decision["summary"]}),
                                 *message_parts(decision["items"], calls=call_steps, tab="output")])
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
            if recovery_source and recovery_message in sent_items:
                inquiry.note_visible(recovery_source["id"], range(recovery_source["start"], recovery_source["end"] + 1))
            for item in sent_items:
                if item.get("role") == "tool" or item.get("type") == "function_call_output":
                    payload = json.loads(item.get("output", item.get("content")))
                    if isinstance(payload, dict) and payload.get("id") in inquiry.opened and "text" in payload:
                        inquiry.note_visible(payload["id"], range(payload["start"], payload["end"] + 1))
            if observer:
                replaced = bool(context_policy and decision["compacted"])
                inputs = message_parts(body[key], 0 if replaced or round_no == 1 else exchange_start, call_steps)
                options = {k: v for k, v in body.items() if k not in (key, "tools", "include")}
                observe(model_id, "model", model_label, "running",
                        [*inputs, *[part("schema", t.get("function", t)["name"], t) for t in body["tools"]],
                         part("settings", "请求参数", options)], model=config["model"],
                        consumed=list(dict.fromkeys(p["link"] for p in inputs if p["new"] and p["link"])),
                        parent=compact_id if replaced else ("context" if round_no == 1 else f"model:{round_no-1}"))
            exchange_start = len(body[key])
            endpoint = "responses" if responses_api else "chat/completions"
            partial_text = []
            partial_chars = 0
            def capture_delta(text):
                nonlocal partial_chars
                if observer and partial_chars < 131072:
                    value = text[:131072-partial_chars]
                    partial_chars += len(value)
                    partial_text.append(value)

            async def request_round():
                started = perf_counter()
                with telemetry.observation("llm.round", "generation", body, config["model"], provider=operations.provider_label(config["base"])) as span:
                    streaming = False
                    try:
                        async with asyncio.timeout(120):
                            async with client.stream("POST", f"{config['base']}/{endpoint}", json=body, headers={"Authorization": f"Bearer {config['key']}"}) as response:
                                try:
                                    await check_response(response)
                                except ProviderRequestError as exc:
                                    if submit_only and force_supported and exc.tool_choice_error:
                                        return [{"unsupportedToolChoice": True, "diagnostic": str(exc)}, False,
                                                round((perf_counter() - started) * 1000)]
                                    raise
                                streaming = on_event and "text/event-stream" in response.headers.get("content-type", "")
                                if streaming:
                                    result = await consume_provider_stream(
                                        response, responses_api, capture_delta,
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
                    telemetry.capture("output", result.get("output", result.get("choices")))
                    if result.get("status") == "incomplete":
                        raise ValueError("模型推理或输出达到预算上限，请降低思考强度或缩小问题范围。")
                    if result.get("error") or result.get("status") == "failed":
                        classify_provider_error(result.get("error"))
                        raise ValueError("模型响应失败，请重试或更换模型。")
                return [result, bool(streaming), round((perf_counter() - started) * 1000)]

            pending_retry = None
            def report_retry(event):
                nonlocal pending_retry
                emit(event)
                kind = event["type"]
                attempt = event.get("attempt", retry.count)
                if kind == "retry-wait" and pending_retry is not None:
                    observe(f"{model_id}:retry:{pending_retry}", "retry", f"网络重试 {pending_retry}", "failed",
                            [part("output", "本次尝试失败", event["reason"])], parent=model_id)
                pending_retry = attempt
                observe(f"{model_id}:retry:{attempt}", "retry", f"网络重试 {attempt}",
                        "done" if kind == "retry-end" else "running",
                        [part("output" if kind == "retry-end" else kind, "重试事件", event)], parent=model_id)
                if kind == "retry-end":
                    pending_retry = None

            try:
                response_step = await step(f"model:{round_index}", lambda: retry.run(request_round, report_retry, checkpoint))
            except (ValueError, TimeoutError, httpx.HTTPError) as exc:
                if pending_retry is not None:
                    observe(f"{model_id}:retry:{pending_retry}", "retry", f"网络重试 {pending_retry}", "failed",
                            [part("output", "本次尝试失败", str(exc))], parent=model_id)
                parts = [part("output", "调用失败", str(exc))]
                if partial_text:
                    parts.append(part("output", "中断前收到的公开文本（最多 131072 字符）", "".join(partial_text)))
                observe(model_id, "model", model_label, "failed", parts, reason=str(exc)[:200])
                raise
            result = response_step[0]
            if result.get("unsupportedToolChoice"):
                force_supported = False
                reason = "服务商拒绝指定工具。仅提供 review_facts 并重试提交。"
                if result.get("diagnostic"):
                    reason += " " + result["diagnostic"]
                observe(model_id, "model", model_label, "failed", [part("output", "提交反馈", reason)], reason=reason)
                record("提交反馈", reason)
                continue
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
                    observe(model_id, "model", model_label, "failed",
                            [part("output", "中断前返回的消息", choice.get("message")),
                             part("metrics", "服务商用量", reported)], reason=choice["finish_reason"])
                    raise ValueError("模型输出未完成，请缩小问题。")
                message = choice.get("message")
            if not message:
                raise ValueError("模型未返回有效消息，请检查兼容接口。")
            calls = message.get("tool_calls") or []
            if observer:
                finish = result.get("status") if responses_api else (result.get("choices") or [{}])[0].get("finish_reason")
                observe(model_id, "model", model_label, "done",
                        [*([part("output", "助手文本", message["content"])] if message.get("content") else []),
                         *[part("output", c["function"]["name"], c["function"], link=f"tool:{round_no}:{c['id']}") for c in calls],
                         part("metrics", "服务商用量与结束原因", {"usage": reported, "finish": finish})],
                        elapsedMs=response_step[2] if len(response_step) > 2 else None,
                        preview=f"{len(calls)} 个工具调用" if calls else "返回文本")
            if not calls:
                hint = "调查尚未完成。先用 plan_search 拆解问题，再读取原文并调用 review_facts 提交结论与引文。"
                if inquiry.facts:
                    unread = [i for i in range(1, len(inquiry.facts) + 1)
                              if i not in inquiry.read_ids and i not in inquiry.checked and i not in inquiry.closed_gaps]
                    if not submit_only and (unread or submissions):
                        hint = ("调查尚可继续。请用 read_file 读取未确认事项的原文，"
                                "或用 search_lines 查找新位置。建议读取参数：" + packed([next_reads[i] for i in unread if i in next_reads]))
                        recovery_pending = True
                    else:
                        hint = "尚未收到 review_facts 提交，请用该工具提交已确认的结论和缺口。"
                        deadline = min(deadline, round_no)
                observe(f"feedback:{round_no}", "review", "提交反馈", "done", [part("output", "反馈给模型", hint)], parent=model_id)
                feedback = {"role": "user", "content": hint}
                call_steps[(id(feedback), None)] = f"feedback:{round_no}"
                # Non-streaming gateways and older checkpoints may still supply null or [].
                text_message = {**message, "role": "assistant"}
                text_message.pop("tool_calls", None)
                messages.extend([text_message, feedback])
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
                tool_id = f"tool:{round_no}:{call['id']}"
                call_steps[call["id"]] = tool_id
                wire_args = call["function"].get("arguments") or "{}"
                try:
                    visible_args = json.loads(wire_args)
                except (ValueError, TypeError):
                    visible_args = wire_args
                args_view = visible_args if isinstance(visible_args, dict) else {}
                tool_kind = "review" if name == "review_facts" else "tool"
                schema = next((t for t in body["tools"] if t.get("function", t).get("name") == name), None)
                path = args_view.get("path")
                path = path if isinstance(path, str) else ""
                observe(tool_id, tool_kind, name, "running",
                        [part("input", "调用参数", visible_args), part("schema", "本轮工具定义", schema)],
                        parent=model_id, related=candidate_steps.get(path), preview=path)
                async def execute_tool() -> Any:
                    if name == "review_facts":
                        inquiry.review_checks.clear()
                    started = perf_counter()
                    invoked = False
                    try:
                        args = json.loads(call["function"].get("arguments") or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("Invalid arguments")
                        if name == "review_facts":
                            if submitted:
                                raise ValueError("每次生成只接受一次提交")
                        if name == "plan_search" and inquiry.facts and not submit_only:
                            return {"toolResult": {"message": "已有调查计划，请沿命中位置用 read_file 读取原文。",
                                    "facts": [{"fact": i, "question": q, "suggestedRead": next_reads.get(i)}
                                              for i, q in enumerate(inquiry.facts, 1)]},
                                    "durationMs": round((perf_counter() - started) * 1000)}
                        if name not in {t["function"]["name"] for t in available}:
                            if submit_only:
                                raise ValueError("当前是结论提交步骤，请调用 review_facts 提交已确认事项和缺口")
                            raise ValueError("Tool unavailable at this investigation stage")
                        if submissions and name in {"search_lines", "search_docs_semantic", "read_file", "list_files"}:
                            fact = args.get("fact")
                            if type(fact) is int and (fact in inquiry.checked or fact in inquiry.closed_gaps):
                                raise ValueError(f"第 {fact} 项已处理，请仅补查仍需修正的事实编号")
                        invoked = True
                        with telemetry.observation("agent." + name, "tool", args):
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
                            telemetry.capture("output", output)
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
                        if not invoked:
                            known = {t["function"]["name"] for t in available}
                            operations.event("tool.rejected", tool=name if name in known else "unavailable",
                                             outcome="failed", reason_code=type(e).__name__)
                        record("工具参数需修正", str(e))
                        output = {"error": str(e), "requireLookup": not isinstance(e, CitationRangeError)}
                    return {"toolResult": output, "durationMs": round((perf_counter() - started) * 1000),
                            **({"checks": list(inquiry.review_checks)} if name == "review_facts" else {})}

                hit_start = len(evidence_log)
                wrapped = await step(f"tool:{round_index}:{call['id']}", execute_tool, capture=True)
                timed = isinstance(wrapped, dict) and "toolResult" in wrapped
                output = wrapped["toolResult"] if timed else wrapped
                if name == "plan_search" and isinstance(output, list):
                    for group in output:
                        remember_candidate(group["fact"], group["hits"])
                elif name == "search_lines" and isinstance(output, dict) and "lines" in output:
                    remember_candidate(args_view["fact"], output)
                elif name in {"plan_search", "review_facts"} and inquiry.facts and not inquiry.opened:
                    recovery_pending = True

                def report_call(value):
                    if observer:
                        original = wrapped["toolResult"] if timed else wrapped
                        parts = [part("output", "工具返回", original)]
                        if value != original:
                            parts.append(part("sent", "回填给模型", value))
                        if name == "review_facts":
                            parts.append(part("checks", "逐项校验记录", {"本次已通过的检查": wrapped.get("checks", []) if timed else [],
                                                                       "截至本次已通过的事实与引文": list(inquiry.checked.values()),
                                                                       "停止补搜的事实编号": sorted(inquiry.closed_gaps),
                                                                       "未通过原因": inquiry.reasons}))
                        if name == "read_file" and isinstance(value, dict) and value.get("id"):
                            read_steps[value["id"]] = tool_id
                        if name in {"search_lines", "search_docs_semantic", "plan_search"}:
                            for hit in evidence_log[hit_start:]:
                                candidate_steps[hit["path"]] = tool_id
                        is_error = isinstance(value, dict) and "error" in value
                        observe(tool_id, tool_kind, name, "failed" if is_error else "done", parts,
                                elapsedMs=wrapped["durationMs"] if timed else None,
                                readSource=value.get("id") if name == "read_file" and isinstance(value, dict) else None,
                                preview=str(value["error"])[:120] if is_error else path)
                    preview = tool_preview(call["function"].get("arguments"), value)
                    emit({"type": "tool-detail", "round": round_no, "callId": call["id"], "payload": preview})
                    source = value.get("id") if name == "read_file" and isinstance(value, dict) else None
                    record("工具调用", name, tool=name, callId=call["id"], elapsedMs=wrapped["durationMs"] if timed else None,
                           failed=isinstance(value, dict) and "error" in value, readSource=source)

                if name == "read_history" and isinstance(output, dict) and output.get("quotedHistory"):
                    report_call(output)
                    quote_text = re.sub(r"\[S(\d+)\]", r"〔历史来源 S\1〕", output["quotedHistory"])
                    final_parent = tool_id
                    history_answer = f"对话 · 第 {output['turn']} 条记录\n\n{quote_text}"
                    break
                if name == "review_facts" and inquiry.facts and not submitted:
                    submitted = True
                    if isinstance(output, dict) and "error" in output:
                        output = {"error": correction(output["error"], round_index + 1, output.get("requireLookup", True))}
                if name == "read_file" and isinstance(output, dict) and "text" in output:
                    numbered = "\n".join(f"{n}: {line}" for n, line in
                                         enumerate(output["text"].split("\n"), int(output["start"])))
                    output = {**output, "text": numbered}
                report_call(output)
                if name == "review_facts" and inquiry.findings:
                    final_parent = tool_id
                encoded = json.dumps(output, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": encoded})
                call_steps[(id(messages[-1]), call["id"])] = tool_id
                if responses_api:
                    response_input.append({"type": "function_call_output", "call_id": call["id"], "output": encoded})
                    call_steps[(id(response_input[-1]), call["id"])] = tool_id
    submission_missing = not history_answer and not inquiry.findings and submissions <= MAX_REGENERATIONS
    if submission_missing:
        record("未完成提交", "未收到本轮结论提交，调查已结束。")
        observe("submission-missing", "review", "未完成提交", "failed",
                [part("output", "结束原因", trace[-1]["detail"])], parent=final_parent)
        final_parent = "submission-missing"
    answer = history_answer or inquiry.answer(submission_missing=submission_missing)
    cited = list(dict.fromkeys(p["source"] for row in inquiry.findings for p in row["evidence"]))
    related: list[LineProof] = []
    if compose_final and cited and not history_answer:
        writing_feedback = ""
        for attempt in range(2):
            written = {}
            step_id = "rewrite-answer" if attempt else "write-answer"
            step_key = "answer:repair" if attempt else "answer:compose"
            if checkpoint:
                await checkpoint()
            round_no += 1
            limits = context_policy or policy(config)
            endpoint, packet = writing_packet(question, inquiry.facts, inquiry.findings,
                                              config, limits["output"], requirements, writing_feedback)
            key = "input" if responses_api else "messages"
            estimated = request_size(packet, key)
            if not attempt:
                related = related_proofs(inquiry, limits["input"] - estimated)
            if related:
                _, expanded = writing_packet(question, inquiry.facts, inquiry.findings, config, limits["output"],
                                             requirements, writing_feedback, related=related)
                expanded_size = request_size(expanded, key)
                if expanded_size <= min(limits["input"], estimated + MAX_EXTRA_TOKENS):
                    packet, estimated = expanded, expanded_size
                else:
                    related = []
            related_ids = [p["source"] for p in related]
            allowed = list(dict.fromkeys(cited + related_ids))
            record("撰写材料", f"提交引文 {len(cited)} 条，补充已读定义 {len(related)} 条",
                   sourceIds=allowed, submittedIds=cited, relatedIds=related_ids)
            observe(step_id, "model", "组织最终回答", "running",
                    [*message_parts(packet[key]), part("settings", "请求参数", {k: v for k, v in packet.items() if k != key})],
                    parent=final_parent, model=config["model"])
            final_parent = step_id
            elapsed_ms = None
            if estimated > limits["input"]:
                reason = "完整材料超过撰写请求的输入预算"
                parts = []
            else:
                record("组织最终回答", "根据原问题和已核验材料撰写")
                written = await step(step_key, lambda: compose_answer(endpoint, packet, config, transport, retry, allowed, requirements.citations))
                if checkpoint:
                    await checkpoint()
                reason = written["reason"]
                elapsed_ms = written["elapsedMs"]
                usage = written["usage"]
                tally_usage(usage)
                if context_policy:
                    actual = usage.get("input_tokens", usage.get("prompt_tokens"))
                    measured = type(actual) is int and actual >= 0
                    context_usage = dict(used=actual if measured else estimated, estimated=not measured,
                                         window=limits.get("window"), inputLimit=limits["input"],
                                         outputReserve=limits["output"], model=config["model"], round=round_no)
                    context_stats.append(dict(before=estimated, after=estimated, compacted=False, stage="write-answer"))
                emit({"type": "usage", "usage": usage_totals.copy(), "contextUsage": context_usage})
                parts = [part("output", "撰写正文", written["draft"]), part("metrics", "服务商用量", usage)]
                if not reason:
                    answer = written["draft"]
                    cited = list(dict.fromkeys(re.findall(r"\[(S\d+)\]", answer)))
            if reason and not attempt and written.get("repairable"):
                writing_feedback = reason
                observe(step_id, "model", "组织最终回答", "failed", parts, preview=reason, elapsedMs=elapsed_ms)
                record("重新撰写", reason)
                continue
            if reason:
                parts.append(part("diagnostic", "已使用逐项回答", reason))
                record("采用逐项回答", reason)
            observe(step_id, "model", "组织最终回答", "failed" if reason else "done", parts,
                    preview=reason or "已生成 Markdown 正文", elapsedMs=elapsed_ms)
            break
    used_related = [p for p in related if p["source"] in cited]
    if observer:
        proof_links = [part("input", f"已核对引文 {p['source']}", p, link=read_steps.get(p.get("readSource", p["source"])))
                       for finding in inquiry.findings for p in finding["evidence"] if p["source"] in cited]
        proof_links.extend(part("input", f"补充定义 {p['source']}", p, link=read_steps.get(p["readSource"]))
                           for p in used_related)
        observe("answer", "answer", "最终回答", "done",
                [part("input", "调查结论或历史摘录", inquiry.findings or history_answer), *proof_links,
                 part("output", "回答正文", answer)], parent=final_parent)
    emit({"type": "delta", "delta": answer})
    record("完成回答", f"{len(sources)} 个可追溯来源", citedIds=cited, relatedIds=[p["source"] for p in used_related])
    telemetry.record_citations(len(cited))
    extras = {}
    if context_policy:
        investigation_record = inquiry.export_record(repo, trace)
        if used_related:
            investigation_record["supplementalEvidence"] = used_related
        extras.update(contextUsage=context_usage, investigationRecord=investigation_record, contextRounds=context_stats)
    if archive_result:
        extras["historyCompaction"] = archive_result
    return dict(evidenceSnapshot={"retrieved": evidence_log, "citedIds": cited}, answer=answer, sources=sources, toolCalls=tool_calls, usage=usage_totals, trace=trace, mode="agent", model=config["model"], effort=config.get("effort", "default"), **extras)
