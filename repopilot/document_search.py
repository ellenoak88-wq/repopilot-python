import asyncio
from typing import Any

from .hybrid import fuse
from .locate import locate
from .query_rewrite import rewrite_query
from .retrieval import search
from .routing import plan_route
from .serena_search import explicit_names


class DocumentSourceSearch:
    """One request's snapshot. Documents rank by chapter; source hits are exact line ranges."""
    def __init__(self, engine, repo, docs, files, symbols):
        self.engine, self.repo, self.docs = engine, repo, docs
        self.files, self.symbols = files, symbols

    async def retrieve(self, query, limit=5, *, previous='', kind='any', gap=False, shown=()) -> dict[str, Any]:
        rewrite = rewrite_query(query, previous)
        route = plan_route(rewrite.semantic, rewrite.terms)
        anchored = bool(route.literals or explicit_names(query))
        code_only = gap and kind in ('code','config','tests')
        docs_only = gap and kind == 'docs'
        async def documents():
            if code_only or not self.docs:
                return [], ''
            lexical = await asyncio.to_thread(search, self.docs, rewrite.lexical, max(30,limit))
            dense, warning = [], ''
            if self.engine.status(self.repo,self.docs)['state'] == 'ready':
                try:
                    dense = await self.engine._vector_candidates(self.repo,self.docs,rewrite.semantic,max(30,limit), "" )
                except Exception:  # Embedding and database drivers use different failure types.
                    warning = '文档向量查询失败，使用 BM25。'
            else:
                warning = '文档索引未就绪，使用 BM25。'
            return fuse(lexical,dense,max(30,limit)), warning
        async def source():
            if docs_only or not (anchored or gap or rewrite.terms):
                return []
            return await asyncio.to_thread(locate,self.files,self.symbols,query,limit=limit,kind=kind,followup=previous,exclude=shown)
        (docs,warning), code = await asyncio.gather(documents(),source())
        docs = [d for d in docs if not any(s['path']==d['path'] and s['start']<=d['start'] and d['end']<=s['end'] for s in shown)]
        # Exact anchors take precedence. Unanchored hits are clues, not proof.
        ordered = code[:2]+docs[:2]+code[2:]+docs[2:] if anchored or code_only else docs[:2]+code[:2]+docs[2:]+code[2:]
        items = []
        budget = 12000 if not gap else 9000
        for item in ordered:
            length = len(item['text'])
            if length>budget: continue
            items.append(item)
            budget -= length
            if len(items)>=limit: break
        return dict(items=items,actual='locate',warning=warning,
                    detail=f'文档 BM25/向量与源码行定位：读取 {len(items)} 段；源码按命中行或符号展开')
