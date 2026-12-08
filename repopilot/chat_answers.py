"""Build a chat from frozen request data for both live and durable entry points."""
import asyncio
import hashlib
import os
from contextlib import nullcontext
from typing import Any

from . import telemetry
from .completion import complete, load_index
from .conversation import HISTORY_LIMIT, RECENT_TURNS, compact_turn, continuation_state, followup_search_hint, resolve_regeneration, summarize
from .gap_retrieval import soft_search
from .models import select_model
from .model_resilience import ChatRetry, ModelCircuits
from .release import app_release
from .store import now


class ChatAnswers:
    """Freeze user context at submission and generate an answer against that repository version."""
    def __init__(self, store, hybrid, documents, data_dir, agent, compaction_transport=None):
        self.store, self.hybrid, self.documents = store, hybrid, documents
        self.data_dir, self.agent, self.compaction_transport = data_dir, agent, compaction_transport
        self.circuits = ModelCircuits(store)

    def freeze(self, repo, session_id, question, mode, config, auto_wiki):
        """Capture conversation hints and version identifiers without persisting provider credentials."""
        history = self.store.context_history(repo["id"], session_id, repo["indexVersion"], HISTORY_LIMIT)
        original = question
        question = resolve_regeneration(history, original)
        return {
            "repo": repo["id"], "sessionId": session_id, "question": original, "effectiveQuestion": question,
            "repoSha": repo["sha"], "indexVersion": repo["indexVersion"], "mode": mode,
            "model": config["model"], "effort": config.get("effort", "default"),
            "provider": hashlib.sha256(config["base"].encode()).hexdigest(), "trace": telemetry.outgoing_headers(),
            "recent": history[-RECENT_TURNS:], "summary": summarize(history[:-RECENT_TURNS], question),
            "handoff": continuation_state(history, question),
            "wikiHints": auto_wiki.hints(repo, question, evidence=os.getenv("REPOPILOT_WIKI_EVIDENCE", "0") == "1"),
            "documentTypes": self.documents.ready(repo) if mode == "investigate" else [],
        }

    @telemetry.measured("chat.answer")
    async def answer(self, request, *, on_event=None, progress=None):
        """Read a consistent source snapshot, then run the agent outside the database transaction."""
        store, hybrid, documents, data_dir = self.store, self.hybrid, self.documents, self.data_dir
        recent, summary, handoff = (request[k] for k in ("recent", "summary", "handoff"))
        question, retrieval_mode = request.get("effectiveQuestion", request["question"]), request["mode"]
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
            indexed_chunks = [] if retrieval_mode == "investigate" else store.chunks(repo["id"])
        managed = documents.managed(repo["id"])
        async def document_search(query, limit=6, path_filter=""):
            return await documents.search(repo, query, limit, path_filter)
        investigate = retrieval_mode == "investigate"
        source_text = {} if investigate else {f["path"]: f["content"] for f in indexed_files}
        symbols = {} if investigate else load_index(data_dir, repo.get("indexVersion"))

        async def retrieve(query, limit):
            previous = ""
            if handoff and query == question:
                previous = followup_search_hint(handoff)
            result = await hybrid.retrieve(repo, indexed_chunks, query, limit, mode=retrieval_mode,
                                           previous_question=previous, intent_query=question if query != question else "",
                                           document_search=document_search if managed else None)
            return complete_sources(result)

        def complete_sources(result):
            if symbols:
                items, added = complete(result["items"], source_text, symbols)
                result = {**result, "items": items, "serenaAddedLines": added}
            return result
        async def gap_retrieve(query, kind):
            items = await asyncio.to_thread(soft_search, indexed_chunks, query, kind)
            return complete_sources(dict(items=items, actual="soft", warning=""))

        retry = ChatRetry(config, self.circuits, prior=progress.retry_history if progress else ())
        kwargs: dict[str, Any] = dict(repo=repo, files=indexed_files, chunks=indexed_chunks, question=question, retriever=retrieve, retry=retry,
                      history=recent, summary=summary, config=config)
        if handoff:
            kwargs["continuation"] = handoff
        if investigate:
            kwargs["investigate"] = True
            if ready := request["documentTypes"]:
                kwargs.update(document_search=document_search, document_types=ready)
        elif retrieval_mode != "bm25":
            kwargs["gap_retriever"] = gap_retrieve
        if hints := request["wikiHints"]:
            kwargs["wiki_hints"] = hints
        if progress is not None:
            kwargs.update(progress=progress, checkpoint=progress.boundary)

        async def run_agent():
            return await self.agent(**kwargs, **({"on_event": on_event} if on_event else {}))

        async def compress():
            with telemetry.operation("chat.compact"):
                checkpoint, method = await compact_turn(
                    question, result["answer"], result.get("sources") or [], handoff, config, self.compaction_transport,
                    retry=retry,
                )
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
                    "repoSha": request["repoSha"], "indexVersion": request["indexVersion"]}
        if request.get("effectiveQuestion", request["question"]) != request["question"]:
            payload["effectiveQuestion"] = request["effectiveQuestion"]
        if tid := telemetry.trace_id():
            payload["traceId"] = tid
        if request["summary"]:
            payload["sessionSummary"] = request["summary"]
        return payload
