"""Persistent dense retrieval fused with BM25 using reciprocal rank fusion."""
import asyncio
import hashlib
import json
import math
import os
from .database import read_snapshot as snapshot_connection
import uuid
from pathlib import Path

from typing import NotRequired, TypedDict

from .chunking import chunk_file, search_text
from .completion import load_index
from .serena_search import explicit_names, named_definitions, search_symbols, symbol_documents
from .query_rewrite import rewrite_query
from .routing import file_kind, literal_search, plan_route
from .retrieval import search
from .store import now

MAX_VECTORS = 150_000


class RetrievalResult(TypedDict):
    items: list[dict]
    requested: str
    actual: str
    warning: str
    activeChannels: NotRequired[list[str]]
    priority: NotRequired[str]
    rewrite: NotRequired[dict]
    candidateCount: NotRequired[int]


def chunk_key(chunk):
    return (chunk["path"], chunk["start"], chunk["end"])


def fingerprint(repo, chunks, model):
    # Preserve existing vectors when the exact chunk coordinates and embedding inputs match.
    value = ["structure-v1", repo["sha"], model, [[*chunk_key(c), search_text(c)] for c in chunks]]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def normalize(vector, dimension=None):
    if not isinstance(vector, list) or not 1 <= len(vector) <= 4096 or (dimension and len(vector) != dimension):
        raise ValueError("向量维度无效。")
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in vector):
        raise ValueError("向量包含无效数值。")
    norm = math.sqrt(sum(v * v for v in vector))
    if not math.isfinite(norm) or norm <= 0:
        raise ValueError("向量长度无效。")
    return [v / norm for v in vector]


def fuse(lexical, semantic, limit, k=60, *, grep=(), serena=(), priority=None, priority_weight=3, definitions_first=False):
    merged = {}
    for label, ranked in (("bm25", lexical), ("vector", semantic), ("grep", grep), ("serena", serena)):
        seen = set()
        for rank, chunk in enumerate(ranked, 1):
            key = chunk_key(chunk)
            if key in seen:
                continue
            seen.add(key)
            item = merged.setdefault(key, {**chunk, "score": 0, "channels": [], "bm25Rank": None, "vectorRank": None})
            weight = priority_weight if label == priority else 1
            item["score"] += weight / (k + rank)
            item["channels"].append(label)
            item[label + "Rank"] = rank
    # Only exact declarations from the named-function route get reserved precedence.
    def fusion_order(item):
        return (definitions_first and "serena" not in item["channels"],
                -item["score"], item["path"], item["start"])

    return sorted(merged.values(), key=fusion_order)[:limit]


def dense_scores(vectors, query, owners, allowed):
    import numpy as np
    indices = [i for i, owner in enumerate(owners) if owner in allowed]
    if not indices:
        return []
    scores = np.asarray([vectors[i] for i in indices], dtype=np.float32) @ np.asarray(query, dtype=np.float32)
    best = {}
    for i, score in zip(indices, scores):
        owner = owners[i]
        best[owner] = max(best.get(owner, -1), float(score))
    return sorted(((i, s) for i, s in best.items() if s > 0), key=lambda pair: (-pair[1], pair[0]))


DOCUMENT_TYPES = {"markdown": (".md",), "json": (".json",), "yaml": (".yaml", ".yml"),
                  "toml": (".toml",), "text": (".txt",), "rst": (".rst",)}


def document_type(path):
    suffix = Path(path).suffix.lower()
    return next((kind for kind, suffixes in DOCUMENT_TYPES.items() if suffix in suffixes), None)


def index_tables(scope):
    if scope in DOCUMENT_TYPES:
        return f"doc_{scope}_indexes", f"doc_{scope}_batches"
    # Historical tables always contain the complete corpus (including source).
    if scope == "full":
        return "vector_indexes", "vector_batches"
    if scope == "routed":
        return "routed_vector_indexes", "routed_vector_batches"
    raise ValueError("不支持的向量索引范围。")


def vector_chunks(chunks, scope):
    # Use exactly the same classification used to route semantic candidates.
    if scope in DOCUMENT_TYPES:
        return [c for c in chunks if document_type(c["path"]) == scope]
    return chunks if scope == "full" else [c for c in chunks if file_kind(c["path"]) != "source"]


class HybridRetrieval:
    def __init__(self, store, embedder, *, serena_dir=None, source_backend="auto"):
        if source_backend not in ("auto", "grep", "serena"):
            raise ValueError("Unknown routed source backend")
        self.source_backend = source_backend
        self._symbol_cache = None
        self.store, self.embedder = store, embedder
        self.build_lock = asyncio.Lock()
        self.max_vectors = int(os.getenv("REPO_MAX_VECTOR_WINDOWS", MAX_VECTORS))
        if self.max_vectors < 1:
            raise ValueError("REPO_MAX_VECTOR_WINDOWS 必须为正整数。")
        self.db_file = store.filename
        self.serena_dir = Path(serena_dir) if serena_dir is not None else store.data_dir
        for scope in ("routed", "full", *DOCUMENT_TYPES):
            indexes, batches = index_tables(scope)
            with store.db:
                blob = "BYTEA" if store.postgres else "BLOB"
                store.db.execute(f"""CREATE TABLE IF NOT EXISTS {batches} (
                    repo TEXT NOT NULL, generation TEXT NOT NULL, seq INTEGER NOT NULL,
                    owners {blob} NOT NULL, vectors {blob} NOT NULL,
                    PRIMARY KEY(repo,generation,seq))""")
                store.db.execute(f"""CREATE TABLE IF NOT EXISTS {indexes} (
                    repo TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, model TEXT NOT NULL,
                    chunk_count INTEGER NOT NULL, vector_count INTEGER NOT NULL,
                    built_at TEXT NOT NULL, payload TEXT NOT NULL)""")

    def status(self, repo, chunks=None, *, scope="routed"):
        indexes, _ = index_tables(scope)
        chunks = self.store.chunks(repo["id"]) if chunks is None else chunks
        chunks = vector_chunks(chunks, scope)
        row = self.store.db.execute(f"SELECT fingerprint,model,chunk_count,vector_count,built_at FROM {indexes} WHERE repo=?", (repo["id"],)).fetchone()
        valid = bool(row and row["fingerprint"] == fingerprint(repo, chunks, self.embedder.identity))
        return dict(scope=scope, state="ready" if valid else "stale" if row else "missing", model=self.embedder.name,
                    chunkCount=len(chunks), windowLimit=self.max_vectors, indexedChunks=row["chunk_count"] if row else 0,
                    vectorCount=row["vector_count"] if row else 0, builtAt=row["built_at"] if row else None)

    def routed_read_scope(self, repo, chunks):
        state = self.status(repo, chunks)["state"]
        if state != "ready" and self.status(repo, chunks, scope="full")["state"] == "ready":
            return "full", "ready"  # Older full indexes remain usable before a routed build.
        return "routed", state

    async def document_chunks(self, rid, scope):
        suffixes = DOCUMENT_TYPES[scope]
        conditions = " OR ".join("lower(path) LIKE ?" for _ in suffixes)
        rows = self.store.db.execute(f"SELECT path,content FROM files WHERE repo=? AND ({conditions}) ORDER BY {self.store.path_order}",
                                     (rid, *("%" + suffix for suffix in suffixes))).fetchall()
        return await asyncio.to_thread(lambda: [chunk for path, content in rows for chunk in chunk_file(path, content)])

    async def build(self, repo, progress=lambda *_: None, *, force=False, scope="routed", on_windows=None, before_publish=None):
        indexes, batches = index_tables(scope)
        async with self.build_lock:
            if scope in DOCUMENT_TYPES:
                chunks = await self.document_chunks(repo["id"], scope)
            else:
                chunks = vector_chunks(self.store.chunks(repo["id"]), scope)
            if not chunks:
                if scope == "routed":
                    raise ValueError("没有需要向量化的文档或配置。源码仍可检索。")
                raise ValueError("当前仓库没有可建立向量索引的片段。")
            signature = fingerprint(repo, chunks, self.embedder.identity)
            if not force and self.status(repo, chunks, scope=scope)["state"] == "ready":
                return self.status(repo, chunks, scope=scope)
            counts = []
            for start in range(0, len(chunks), 128):
                progress(f"预检窗口：{start:,}/{len(chunks):,} 个片段", int(8 * start / len(chunks)))
                texts = [search_text(c) for c in chunks[start:start + 128]]
                batch_counts = await self.embedder.window_counts(texts)
                if len(batch_counts) != len(texts) or any(type(c) is not int or c < 1 for c in batch_counts):
                    raise ValueError("分词器返回的窗口数量无效。")
                counts.extend(batch_counts)
            total = sum(counts)
            if total > self.max_vectors:
                raise ValueError(f"预检需要 {total:,} 个向量窗口，上限 {self.max_vectors:,}。请缩小索引范围或调整 REPO_MAX_VECTOR_WINDOWS。")
            progress(f"预检通过：{total:,} 个窗口，上限 {self.max_vectors:,}，开始分批写入", 8)
            if on_windows:
                on_windows(0, total)
            repo_id = repo["id"]
            generation = uuid.uuid4().hex
            row = self.store.db.execute(f"SELECT payload FROM {indexes} WHERE repo=?", (repo_id,)).fetchone()
            active = json.loads(row[0]).get("generation", "") if row else ""
            # Recover abandoned staging batches after a process restart (single build worker).
            with self.store.db:
                self.store.db.execute(f"DELETE FROM {batches} WHERE repo=? AND generation<>?", (repo_id, active))
            try:
                dimension = await self._write_batches(repo_id, generation, chunks, counts, total, progress, batches, on_windows)
                if before_publish:
                    before_publish()
                current = self.store.get(repo_id)
                if not current or (current["indexVersion"], current.get("chunkerVersion")) != (repo["indexVersion"], repo.get("chunkerVersion")):
                    raise ValueError("仓库索引已变化，请重新建立向量索引。")
                payload = json.dumps(dict(generation=generation, dimension=dimension))
                with self.store.db:
                    self.store.db.execute(f"INSERT INTO {indexes} VALUES (?,?,?,?,?,?,?) ON CONFLICT(repo) DO UPDATE SET fingerprint=excluded.fingerprint,model=excluded.model,chunk_count=excluded.chunk_count,vector_count=excluded.vector_count,built_at=excluded.built_at,payload=excluded.payload",
                                          (repo_id, signature, self.embedder.identity, len(chunks), total, now(), payload))
                    self.store.db.execute(f"DELETE FROM {batches} WHERE repo=? AND generation<>?", (repo_id, generation))
            except BaseException:
                with self.store.db:
                    self.store.db.execute(f"DELETE FROM {batches} WHERE repo=? AND generation=?", (repo_id, generation))
                raise
            return self.status(repo, chunks, scope=scope)

    async def _write_batches(self, repo, generation, chunks, counts, total, progress, batches, on_windows=None):
        import numpy as np

        written = dimension = 0
        for start in range(0, len(chunks), 16):
            batch = chunks[start:start + 16]
            seen = [0] * len(batch)
            async for owners, vectors in self.embedder.document_batches([search_text(c) for c in batch]):
                if not owners or len(owners) != len(vectors):
                    raise ValueError("向量服务返回了不完整的片段结果。")
                for owner in owners:
                    if type(owner) is not int or not 0 <= owner < len(batch):
                        raise ValueError("向量片段编号无效。")
                    seen[owner] += 1
                values = np.asarray(vectors, dtype="<f4")
                if values.ndim != 2 or not 1 <= values.shape[1] <= 4096 or dimension not in (0, values.shape[1]):
                    raise ValueError("向量维度无效。")
                dimension = values.shape[1]
                norms = np.linalg.norm(values, axis=1, keepdims=True)
                if not np.isfinite(norms).all() or (norms <= 0).any():
                    raise ValueError("向量长度无效。")
                positions = np.asarray([start + owner for owner in owners], dtype="<i4")
                with self.store.db:
                    self.store.db.execute(f"INSERT INTO {batches} VALUES (?,?,?,?,?)",
                                          (repo, generation, written, positions.tobytes(), (values / norms).astype("<f4", copy=False).tobytes()))
                written += len(owners)
                if on_windows:
                    on_windows(written, total)
                progress(f"已写入 {written:,}/{total:,} 个向量窗口", 8 + int(89 * written / total))
            if seen != counts[start:start + len(batch)]:
                raise ValueError("实际向量窗口数量与预检不符。")
        return dimension

    def _source_symbols(self, repo, source_paths):
        if self.source_backend == "grep" or self.serena_dir is None or not source_paths:
            return [], set()
        version = repo.get("indexVersion")
        groups = load_index(self.serena_dir, version)
        if not groups:
            return [], set()
        cached = self._symbol_cache
        if cached is None or cached[0] != version or cached[1] is not groups:
            docs = symbol_documents(self.store.files(repo["id"]), groups)
            cached = self._symbol_cache = (version, groups, docs)
        scoped = [doc for doc in cached[2] if doc["path"] in source_paths]
        return scoped, {doc["path"] for doc in scoped}

    async def retrieve(self, repo, chunks, query, limit=6, mode="hybrid", path_filter="", previous_question="", intent_query="", document_search=None) -> RetrievalResult:
        if mode not in ("weighted", "hybrid", "bm25"):
            raise ValueError("不支持的检索方式。")
        scoped = [c for c in chunks if path_filter.lower() in c["path"].lower()]
        if mode == "bm25":
            lookup = rewrite_query(query, previous_question).semantic if previous_question else query
            items = [{**c, "channels": ["bm25"]} for c in search(scoped, lookup, limit)]
            return RetrievalResult(items=items, requested=mode, actual=mode, warning="")

        rewrite = rewrite_query(query, previous_question)
        if mode == "weighted":
            # Same two 150-deep lists and 2:1 vector weighting as the initial Agentic baseline.
            lexical = search(scoped, rewrite.lexical, 150)
            dense, warning = [], ""
            channels = ["bm25"]
            if scoped and self.status(repo, chunks, scope="full")["state"] == "ready":
                try:
                    dense = await self._vector_candidates(repo, chunks, rewrite.semantic, 150, path_filter)
                except Exception:
                    warning = "向量检索暂不可用，本次使用 BM25。"
                else:
                    channels.append("vector")
            elif scoped:
                warning = "全库向量索引未就绪，加权模式本次仅使用 BM25。"
            items = fuse(lexical, dense, limit, priority="vector", priority_weight=2)
            return RetrievalResult(items=items, requested=mode, actual="weighted" if "vector" in channels else "bm25",
                        activeChannels=channels, priority="vector", warning=warning,
                        rewrite=dict(terms=list(rewrite.terms), contextual=rewrite.contextual))
        pool_size = max(30, limit * 3)
        kinds = {c["path"]: file_kind(c["path"]) for c in scoped}
        route = plan_route(rewrite.semantic, rewrite.terms)
        priority = plan_route(intent_query).priority if intent_query and not route.literals else route.priority
        ordinary = [c for c in scoped if kinds[c["path"]] in {"other", "config"}]
        source_paths = {p for p, kind in kinds.items() if kind == "source"}
        symbols, indexed_paths = [], set()
        names = explicit_names(query) if self.source_backend == "auto" else set()
        if self.source_backend == "serena":
            docs, indexed_paths = self._source_symbols(repo, source_paths)
            symbols, matched_name = search_symbols(docs, rewrite.lexical, route.literals, pool_size) if docs else ([], False)
            if matched_name and priority == "grep":
                priority = "serena"
        elif names:
            docs, _ = self._source_symbols(repo, source_paths)
            symbols = named_definitions(docs, names, pool_size)
            if symbols:
                priority = "serena"
        grep_scope = [c for c in scoped if c["path"] not in indexed_paths and
                      (kinds[c["path"]] == "source" or (route.literals and kinds[c["path"]] != "readme"))]
        lexical = search(ordinary, rewrite.lexical, pool_size)
        exact = literal_search(grep_scope, route.grep_terms, pool_size)
        dense_paths = {path for path, kind in kinds.items() if kind != "source"}
        semantic = []
        active = []
        if ordinary:
            active.append("bm25")
        if grep_scope and route.grep_terms:
            active.append("grep")
        if indexed_paths or symbols:
            active.append("serena")
        actual, warning = "local", ""
        if dense_paths and document_search:
            semantic = await document_search(rewrite.semantic, pool_size, path_filter)
            if semantic:
                active.append("vector")
                actual = "hybrid"
        elif dense_paths:
            scope, state = self.routed_read_scope(repo, chunks)
            if state == "ready":
                try:
                    semantic = await self._vector_candidates(repo, chunks, rewrite.semantic, pool_size,
                                                             path_filter, eligible_paths=dense_paths, scope=scope)
                except Exception:
                    warning = "本地向量检索暂不可用。"
                else:
                    active.append("vector")
                    actual = "hybrid"
            else:
                warning = "向量索引尚未建立。" if state == "missing" else "向量索引已过期。"
            if warning and "readme" in kinds.values():
                warning += "本次无法召回 README.md。"

        candidates = fuse(lexical, semantic, pool_size, grep=exact, serena=symbols, priority=priority,
                          definitions_first=bool(names and symbols))
        return RetrievalResult(items=candidates[:limit], requested=mode, actual=actual,
                    warning=warning, candidateCount=len(candidates), activeChannels=active,
                    priority=priority, rewrite=dict(terms=list(rewrite.terms), contextual=rewrite.contextual))

    async def _vector_candidates(self, repo, chunks, query, limit, path_filter, *, eligible_paths=None, scope="full", query_vector=None):
        indexes, batches = index_tables(scope)
        chunks = vector_chunks(chunks, scope)
        vector = await self.embedder.query(query) if query_vector is None else query_vector
        allowed = {i for i, chunk in enumerate(chunks) if path_filter.lower() in chunk["path"].lower()
                   and (eligible_paths is None or chunk["path"] in eligible_paths)}

        def read(db):
            import numpy as np

            row = db.execute(f"SELECT fingerprint,payload FROM {indexes} WHERE repo=?", (repo["id"],)).fetchone()
            if not row or row[0] != fingerprint(repo, chunks, self.embedder.identity):
                raise ValueError("向量索引已变化。")
            index = json.loads(row[1])
            q = normalize(vector, index["dimension"])
            if "generation" not in index:
                return dense_scores(index["vectors"], q, index["owners"], allowed)
            best = np.zeros(len(chunks), dtype=np.float32)
            allowed_mask = np.zeros(len(chunks), dtype=bool)
            allowed_mask[list(allowed)] = True
            q = np.asarray(q, dtype=np.float32)
            scan = db.iter_batches if self.store.postgres else db.execute
            for owners, block in scan(f"SELECT owners,vectors FROM {batches} WHERE repo=? AND generation=? ORDER BY seq",
                                            (repo["id"], index["generation"])):
                matrix = np.frombuffer(block, dtype="<f4").reshape(-1, len(q))
                owner_ids = np.frombuffer(owners, dtype="<i4")
                mask = allowed_mask[owner_ids]
                if mask.any():
                    np.maximum.at(best, owner_ids[mask], np.einsum("ij,j->i", matrix[mask], q))
            return sorted(((i, float(best[i])) for i in allowed if best[i] > 0), key=lambda pair: (-pair[1], pair[0]))

        def read_snapshot():
            with snapshot_connection(self.db_file) as db:
                return read(db)

        ranked = await asyncio.to_thread(read_snapshot) if self.store.postgres or self.db_file else read(self.store.db)
        return [{**chunks[i], "score": score} for i, score in ranked[:limit]]
