"""Build a chat from frozen request data for a durable investigation task."""
import hashlib
import os
from contextlib import nullcontext
from typing import Any

from .trajectory import part, structured_observer
from . import telemetry
from .chat_history import ChatHistory
from .context_budget import policy
from .conversation import HISTORY_LIMIT, RECENT_TURNS, REGENERATE, compact_turn, continuation_state, resolve_regeneration, summarize
from .models import select_model
from .model_resilience import ChatRetry, ModelCircuits
from .release import app_release
from .store import now
from .agent import ask_agent as conversational_agent
from .legacy_agent import ask_agent as legacy_agent


class ChatAnswers:
    """Freeze user context at submission and generate an answer against that repository version."""
    def __init__(self, store, documents, agent, compaction_transport=None):
        self.store, self.documents = store, documents
        self.agent, self.compaction_transport = agent, compaction_transport
        self.circuits = ModelCircuits(store)

    def freeze(self, repo, session_id, question, config, auto_wiki):
        """Capture conversation hints and version identifiers without persisting provider credentials."""
        original = question
        harness = os.getenv("REPOPILOT_QA_ENGINE", "conversation")
        if harness not in ("conversation", "investigation"):
            raise ValueError("未知的问答执行器")
        version = os.getenv("REPOPILOT_CONTEXT_POLICY", "v2")
        if version == "v2":
            until = self.store.db.execute("SELECT coalesce(max(id),0) FROM chats WHERE repo=? AND session_id=?",
                                          (repo["id"], session_id)).fetchone()[0]
            history_view = ChatHistory(self.store, repo["id"], session_id, until)
            limits = policy(config)
            recent = history_view.recent(min(8192, limits["input"] // 3), min(16384, limits["input"] // 2))
            prior, archive = history_view.archive(recent, limits)
            latest = recent[-1]["id"] if recent else None
            record = history_view.read({"turn_id": latest, "section": "investigation"}) if latest else None
            context = dict(contextPolicy="v2", historyUntil=until, budget=limits, recent=recent,
                           previousSummary=prior["summary"], archive=archive, lastInvestigation=record,
                           summary=None, handoff=None)
            if latest and harness == "conversation":
                context["priorEvidence"] = history_view.latest_evidence(latest, repo)
            # Retry uses the stored effective question, including earlier regenerations.
            if REGENERATE.fullmatch(original.strip()):
                eligible = self.store.context_history(repo["id"], session_id, repo["indexVersion"], HISTORY_LIMIT)
                question = resolve_regeneration(eligible, original)
        elif version == "v1":
            history = self.store.context_history(repo["id"], session_id, repo["indexVersion"], HISTORY_LIMIT)
            question = resolve_regeneration(history, original)
            context = dict(recent=history[-RECENT_TURNS:], summary=summarize(history[:-RECENT_TURNS], question),
                           handoff=continuation_state(history, question))
        else:
            raise ValueError("REPOPILOT_CONTEXT_POLICY 应为 v1 或 v2")
        return {
            "repo": repo["id"], "sessionId": session_id, "question": original, "effectiveQuestion": question,
            "repoSha": repo["sha"], "indexVersion": repo["indexVersion"], "mode": "investigate", "composeFinal": True,
            "qaEngine": harness,
            "model": config["model"], "effort": config.get("effort", "default"),
            "provider": hashlib.sha256(config["base"].encode()).hexdigest(), "trace": telemetry.outgoing_headers(),
            **context,
            "wikiHints": auto_wiki.hints(repo, question, evidence=os.getenv("REPOPILOT_WIKI_EVIDENCE", "0") == "1"),
            "documentTypes": self.documents.ready(repo),
        }

    @telemetry.measured("chat.answer")
    async def answer(self, request, *, on_event=None, progress=None):
        """Read a consistent source snapshot, then run the agent outside the database transaction."""
        store = self.store
        if request.get("mode", "investigate") != "investigate":
            raise ValueError("此任务使用已移除的检索方式，请重新提问。")
        recent, summary, handoff = (request[k] for k in ("recent", "summary", "handoff"))
        agent = self.agent
        if agent is conversational_agent and request.get("qaEngine", "investigation") == "investigation":
            agent = legacy_agent
        question = request.get("effectiveQuestion", request["question"])
        config = select_model(request["model"], request["effort"])
        if request.get("provider") != hashlib.sha256(config["base"].encode()).hexdigest():
            raise ValueError("模型服务地址已变化，请重新提问。")
        # A sync writes the repository row before changing its files in the same transaction.
        # Hold a shared row lock only while materializing this attempt's source snapshot.
        with (store.db if store.postgres else nullcontext()):
            if store.postgres:
                store.db.execute("SELECT id FROM repositories WHERE id=? FOR SHARE", (request["repo"],)).fetchone()
            repo = store.get(request["repo"])
            if not repo or repo["indexVersion"] != request["indexVersion"]:
                raise ValueError("源码版本已变化，请重新提问。")
            indexed_files = store.files(repo["id"])
        async def document_search(query, limit=6, path_filter=""):
            return await self.documents.search(repo, query, limit, path_filter)
        retry = ChatRetry(config, self.circuits, prior=progress.retry_history if progress else ())
        kwargs: dict[str, Any] = dict(repo=repo, files=indexed_files, question=question, retry=retry,
                      history=recent, summary=summary, config=config)
        if agent is conversational_agent and request.get("priorEvidence"):
            kwargs["prior_evidence"] = request["priorEvidence"]
        if not request.get("composeFinal"):
            # Preserve checkpoint order for runs submitted before the writing step existed.
            kwargs["compose_final"] = False
        if handoff:
            kwargs["continuation"] = handoff
        if ready := request["documentTypes"]:
            kwargs.update(document_search=document_search, document_types=ready)
        if hints := request["wikiHints"]:
            kwargs["wiki_hints"] = hints
        if progress is not None:
            kwargs.update(progress=progress, checkpoint=progress.boundary)
        if request.get("contextPolicy") == "v2":
            kwargs.update(context_policy=request["budget"], previous_summary=request["previousSummary"],
                          history_archive=request["archive"], last_investigation=request["lastInvestigation"],
                          history_view=ChatHistory(store, repo["id"], request["sessionId"], request["historyUntil"]),
                          compaction_transport=self.compaction_transport)
            return await agent(**kwargs, **({"on_event": on_event} if on_event else {}))

        async def run_agent():
            return await agent(**kwargs, **({"on_event": on_event} if on_event else {}))

        async def compress():
            observer = getattr(progress, "observe", None)
            header = dict(stepId="archive:end", kind="compact", label="更新会话摘要", round=0)
            if observer:
                observer({**header, "status": "running"}, [part("input", "当前问答", {"question": question, "answer": result["answer"]})])
            with telemetry.operation("chat.compact"):
                checkpoint, method = await compact_turn(
                    question, result["answer"], result.get("sources") or [], handoff, config, self.compaction_transport,
                    retry=retry, on_exchange=structured_observer(observer, "archive:end", 0),
                )
            if observer:
                observer({**header, "status": "done"}, [part("output", method, checkpoint)])
            entry = {"label": "更新会话状态", "detail": (
                "已由本轮模型压缩，供连续追问使用" if method == "model" else "本轮采用本地提取"
            )}
            if on_event:
                on_event({"type": "step", **entry})
            return {"trace": [*result.get("trace", []), entry], "continuationState": checkpoint,
                    "continuationStateMethod": method}

        result = await run_agent()
        compressed = await compress() if progress is None else (await progress.step("compact", compress))[0]
        return {**result, **compressed}

    @staticmethod
    def payload(request, result):
        payload = {"question": request["question"], **result, "createdAt": now(), "appRelease": app_release(),
                    "qaEngine": request.get("qaEngine", "investigation"),
                    "repoSha": request["repoSha"], "indexVersion": request["indexVersion"]}
        if request.get("effectiveQuestion", request["question"]) != request["question"]:
            payload["effectiveQuestion"] = request["effectiveQuestion"]
        if tid := telemetry.trace_id():
            payload["traceId"] = tid
        if request["summary"]:
            payload["sessionSummary"] = request["summary"]
        return payload
