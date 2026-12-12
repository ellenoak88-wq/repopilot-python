"""Replay just the independent writer without optional definitions, in a CLI worker."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import re
from time import monotonic
from unittest.mock import patch

from eval.cross_repo.three_arm import digest, failure
from eval.direct_pair import score
from repopilot import agent
from repopilot.answer_writer import compose_answer, writing_packet
from repopilot.execution_view import usage_snapshot


_STATE: ContextVar[dict] = ContextVar("writer_inputs")


@contextmanager
def capture():
    """Observe the pinned historical baseline only. The live writer no longer expands evidence."""
    related_proofs = getattr(agent, "related_proofs", None)
    if related_proofs is None:
        raise RuntimeError("AB replay requires the historical 4520f97 production code")

    def packet(question, facts, findings, config, limit, requirements, correction, **kwargs):
        request = writing_packet(question, facts, findings, config, limit, requirements, correction, **kwargs)
        state = _STATE.get()
        if "material" not in state:
            state.update(start=monotonic(), material=deepcopy((facts, findings)),
                         requirements=requirements, prompt=digest(request[1]))
        return request

    def extras(inquiry, budget):
        _STATE.get()["fallback"] = inquiry.answer()
        return related_proofs(inquiry, budget)

    async def write(*args):
        result = await compose_answer(*args)
        _STATE.get()["usage"].append(usage_snapshot(result["usage"]))
        return result

    with patch.object(agent, "writing_packet", packet), patch.object(agent, "related_proofs", extras), \
            patch.object(agent, "compose_answer", write):
        yield


async def without_extras(kwargs, state, a, sources):
    """Match the production repair, fallback and input limit with a fresh writer retry budget."""
    started = monotonic()
    config, limits = kwargs["config"], kwargs["context_policy"]
    facts, findings = state["material"]
    allowed = list(dict.fromkeys(p["source"] for r in findings for p in r["evidence"]))
    retry = agent.ChatRetry(config, agent.ModelCircuits())
    correction = ""
    answer = state["fallback"]
    usage = {k: v - sum(u[k] for u in state["usage"]) for k, v in a["usage"].items()}
    shared = usage.copy()
    labels = [x for x in a["labels"] if x not in ("重新撰写", "采用逐项回答", "组织最终回答", "撰写材料", "完成回答")]
    for attempt in range(2):
        endpoint, packet = writing_packet(kwargs["question"], facts, findings, config, limits["output"],
                                          state["requirements"], correction)
        if not attempt and digest(packet) != state["prompt"]:
            raise ValueError("Writer input differs before expansion")
        labels.append("撰写材料")
        if agent.request_size(packet, "messages") > limits["input"]:
            labels.append("采用逐项回答")
            break
        labels.append("组织最终回答")
        result = await compose_answer(endpoint, packet, config, None, retry, allowed, state["requirements"].citations)
        for k, amount in usage_snapshot(result["usage"]).items():
            usage[k] += amount
        if not result["reason"]:
            answer = result["draft"]
            break
        if attempt or not result["repairable"]:
            labels.append("采用逐项回答")
            break
        correction = result["reason"]
        labels.append("重新撰写")
    ids = set(re.findall(r"\[(S\d+)\]", answer))
    return dict(a, answer=answer, status="ok" if answer.strip() else "empty",
                labels=labels+["完成回答"], sources=[s for s in sources if s["id"] in ids],
                unknown=sorted(ids-set(allowed)), usage=usage, sharedUsage=shared,
                seconds=round(a["investigationSeconds"]+monotonic()-started, 2), extras=[])


async def run_pair(kwargs):
    """Run exactly one investigation. Save A even if the B writer encounters an exception."""
    state: dict = {"usage": []}
    token = _STATE.set(state)
    started = monotonic()
    try:
        result = await asyncio.wait_for(agent.ask_agent(**kwargs), 540)
    finally:
        _STATE.reset(token)
    a = dict(score(result, []), seconds=round(monotonic()-started, 2), extras=[], submitted=[],
             writerHash=state.get("prompt"), investigationSeconds=round(state.get("start", monotonic())-started, 2))
    if "material" not in state:
        return {"A": a, "B": dict(a, sharedUsage=a["usage"])}
    by_id = {s["id"]: s for s in result["sources"]}
    packet = next(t for t in result["trace"] if t["label"] == "撰写材料")
    a["submitted"] = [by_id[i] for i in packet["submittedIds"]]
    a["extras"] = [by_id[i] for i in packet["relatedIds"]]
    try:
        b = await without_extras(kwargs, state, a, result["sources"])
    except Exception as exc:
        b = failure(exc)
    return {"A": a, "B": b}
