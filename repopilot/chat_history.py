"""Read conversation evidence within a frozen session boundary and page it independently of source code."""
import json

from .context_budget import packed, page, tokens
from .retrieval import search
from .investigation import INTEGER, STRING, schema, tool


TOOLS = [
    tool("search_history", "搜索本会话的历史原话与回答，可跨源码版本。", schema({"query": STRING, "limit": INTEGER}, ["query"])),
    tool("read_history", "分页读取历史，cursor 是字符偏移。纯历史问题可再传 answer_quote，以本页逐字引文作答。",
         schema({"turn_id": INTEGER, "section": STRING, "cursor": INTEGER, "max_tokens": INTEGER,
                 "answer_quote": STRING}, ["turn_id"])),
]


class ChatHistory:
    """Bind all history operations to one repository, session and inclusive maximum chat ID."""
    def __init__(self, store, repo, session, until):
        self.store = store
        self.params = (repo, session, until)
        self.where = ("repo=? AND session_id=? AND id<=? AND "
                      f"coalesce({store.array_length('memoriesUsed')},0)=0 AND "
                      f"coalesce({store.array_length('contextMemoryRefs')},0)=0")

    @classmethod
    def current(cls, store, repo, session):
        """Freeze the completed dialogue at the latest turn in this session."""
        until = store.db.execute("SELECT coalesce(max(id),0) FROM chats WHERE repo=? AND session_id=?",
                                 (repo, session)).fetchone()[0]
        return cls(store, repo, session, until)

    @property
    def previous(self):
        """Latest committed summary applicable to this frozen history."""
        prior = self.store.db.execute(
            "SELECT last_turn,summary FROM session_compactions WHERE repo=? AND session_id=? AND last_turn<=? "
            "ORDER BY last_turn DESC LIMIT 1", self.params).fetchone()
        return dict(end=prior[0], summary=prior[1]) if prior else {"end": 0, "summary": ""}

    def context_usage(self, limits, question=""):
        """Estimate retained dialogue tokens, counting the summary, unarchived Q&A and pending question once."""
        previous = self.previous
        used = tokens(previous["summary"]) + tokens(question)
        for _, q, a, _, _ in self.rows(previous["end"]):
            used += tokens(q or "") + tokens(a or "")
        threshold = limits["input"] * limits["trigger"] // 100 if limits else None
        return dict(used=used, threshold=threshold, estimated=True)

    def rows(self, after=0, *, descending=False):
        """Stream complete Q&A text in order; never load tool traces or source bodies here."""
        f = self.store.field
        cols = ",".join(f("payload", k) for k in ("question", "answer", "repoSha", "indexVersion"))
        ceiling = self.params[2]
        while after < ceiling:
            rows = self.store.db.execute(f"SELECT id,{cols} FROM chats WHERE {self.where} AND id>? AND id<=? "
                                         "ORDER BY id " + ("DESC" if descending else "ASC") + " LIMIT 32",
                                         (*self.params, after, ceiling)).fetchall()
            yield from rows
            if len(rows) < 32:
                break
            if descending:
                ceiling = rows[-1][0] - 1
            else:
                after = rows[-1][0]

    def recent(self, budget, latest_max=None):
        """Keep contiguous recent turns; an oversized latest answer remains addressable by cursor."""
        recent = []
        for tid, q, a, sha, version in self.rows(self.previous["end"], descending=True):
            item = dict(id=tid, question=q or "", answer=a or "", repoSha=sha, indexVersion=version)
            cost = tokens(packed(item))
            if not recent and latest_max and cost > budget:
                budget = latest_max
            if cost > budget:
                if not recent:
                    item["question"] = page(item["question"], 0, max(64, budget // 3))[0]
                    item["answer"], item["answerCursor"] = page(item["answer"], 0, max(64, budget // 2))
                    recent.append(item)
                break
            recent.append(item)
            budget -= cost
        return recent[::-1]

    def archive(self, recent, limits, question=""):
        """Freeze one unarchived prefix only after accumulated dialogue reaches the pressure threshold."""
        previous = self.previous
        usage = self.context_usage(limits, question)
        threshold = usage["threshold"]
        if threshold is None:
            return previous, None
        if usage["used"] < threshold:
            return previous, None
        size = tokens(packed(recent))
        parts = []
        end = previous["end"]
        for tid, q, a, _, _ in self.rows(previous["end"]):
            if recent and tid >= recent[0]["id"] and "answerCursor" not in recent[0]:
                break
            part = packed({"turn": tid, "question": q, "answer": a})
            parts.append(page(part, 0, max(512, threshold - size))[0])
            end = tid
            size += tokens(part)
            if size >= threshold:
                break
        return previous, ({"start": previous["end"], "end": end, "material": "\n".join(parts)} if parts else None)

    def search(self, args):
        """Rank eligible user and assistant messages independently with BM25 and return short previews."""
        query, limit = args.get("query"), args.get("limit", 5)
        if not isinstance(query, str) or not query.strip() or len(query) > 1000 or type(limit) != int:
            raise ValueError("无效的历史搜索参数")
        docs = [{"path": "", "text": text, "id": tid, "section": section, "commit": sha}
                for tid, q, a, sha, _ in self.rows()
                for section, text in (("question", q), ("answer", a)) if text]
        hits = search(docs, query, max(1, min(8, limit)))
        return [{k: hit[k] for k in ("id", "section", "commit")} |
                {"preview": page(hit["text"], max(0, hit["text"].lower().find(query.lower()) - 40), 160)[0]}
                for hit in hits]

    def read(self, args):
        """Read one section using character offsets; reject out-of-scope turns and invalid cursors."""
        tid, section = args.get("turn_id"), args.get("section", "answer")
        cursor, budget = args.get("cursor", 0), args.get("max_tokens", 1800)
        if (type(tid) != int or section not in ("question", "answer", "investigation")
                or type(cursor) != int or cursor < 0 or type(budget) != int or budget < 1):
            raise ValueError("无效的历史读取参数")
        row = self.store.db.execute(f"SELECT payload FROM chats WHERE {self.where} AND id=?",
                                    (*self.params, tid)).fetchone()
        if not row:
            raise ValueError("当前会话没有该轮对话")
        turn = json.loads(row[0])
        content = turn.get(section, "") if section != "investigation" else packed(
            turn.get("investigationRecord") or {"legacy": True, "handoff": turn.get("continuationState"),
                "sources": [{k: s.get(k) for k in ("id", "path", "start", "end")} for s in turn.get("sources", [])]})
        if cursor > len(content):
            raise ValueError("历史分页位置越界")
        body, following = page(content, cursor, min(3000, budget))
        return dict(turn=tid, section=section, commit=turn.get("repoSha"), text=body, nextCursor=following)
