"""LoopForge dev-only paired fusion experiment. Run: python -m eval.compare_fusion"""
import argparse
import asyncio
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from statistics import mean
import tempfile

from eval.run_loopforge import CUTOFFS, copy_corpus, evidence_counts, read_dataset, score, validate, write_report
from repopilot.chunking import CHUNKER_VERSION
from repopilot.embeddings import make_embedder
from repopilot.hybrid import HybridRetrieval, chunk_key, fuse
from repopilot.query_rewrite import rewrite_query
from repopilot.rerank import rerank
from repopilot.retrieval import search
from repopilot.store import Store

POOL = 150
HEAD = 75
RRF_K = 60
VECTOR_WEIGHT = 2


def candidate_pools(lexical, dense):
    """Four rankings of the same two lists. Use production RRF for the control."""
    lexical, dense = lexical[:POOL], dense[:POOL]
    all_rrf = fuse(lexical, dense, len(lexical) + len(dense), k=RRF_K)
    def weighted_score(c):
        return sum(w / (RRF_K + c[key]) for key, w in
                   [('bm25Rank', 1), ('vectorRank', VECTOR_WEIGHT)] if c[key] is not None)
    weighted = sorted(({**c, 'score': weighted_score(c)} for c in all_rrf),
                      key=lambda c: (-c['score'], c['path'], c['start']))
    # Reserve each channel's head, fill free slots by weighted RRF, then order all
    # selected chunks by the same weighted RRF before the shared production reranker.
    keep = {chunk_key(c) for c in lexical[:HEAD] + dense[:HEAD]}
    for c in weighted:
        if len(keep) >= POOL:
            break
        keep.add(chunk_key(c))
    return {'vector': dense, 'current': all_rrf[:POOL], 'weighted': weighted[:POOL],
            'reserved': [c for c in weighted if chunk_key(c) in keep]}


def summary(rows):
    return {str(k): {'hitQuestions': sum(r[f'hit_rate_at_{k}'] for r in rows),
                     'hitRate': mean(r[f'hit_rate_at_{k}'] for r in rows),
                     'unionRecallMacro': mean(r[f'union_recall_at_{k}'] for r in rows),
                     'singleRecallMacro': mean(r[f'single_chunk_recall_at_{k}'] for r in rows),
                     'evidence': evidence_counts(rows, k)} for k in CUTOFFS}


def compare_groups(rows, control):
    out = {}
    for k in CUTOFFS:
        gains, losses = [], []
        for row, base in zip(rows, control, strict=True):
            assert row['id'] == base['id']
            for i, (a, b) in enumerate(zip(row['union_ranks_at_50'], base['union_ranks_at_50'], strict=True), 1):
                hit, was = a is not None and a <= k, b is not None and b <= k
                if hit != was:
                    (gains if hit else losses).append({'id': row['id'], 'group': i})
        out[str(k)] = {'gained': gains, 'lost': losses}
    return out


def window_rankings(query, weighted):
    """Only vary the window passed to the production reranker."""
    depth = max(CUTOFFS)
    frozen = weighted[:depth]
    bounded = rerank(query, frozen, depth)
    if sorted(map(chunk_key, bounded)) != sorted(map(chunk_key, frozen)):
        raise ValueError('窗口内重排改变了前 50 的片段集合。')
    return {'unranked': frozen, 'rerank150': rerank(query, weighted, depth), 'rerank50': bounded}


async def experiment(store, retriever, snapshot, cases, window=False):
    repo = store.get(snapshot['repo'])
    chunks = store.chunks(repo['id'])
    if retriever.status(repo, chunks, scope="full")['state'] != 'ready':
        raise ValueError('需要与快照匹配的本地向量索引。')
    final, raw = defaultdict(list), defaultdict(list)
    sizes = []
    for seq, case in enumerate(cases, 1):
        rewrite = rewrite_query(case['question'])
        lex = search(chunks, rewrite.lexical, POOL)
        dense = await retriever._vector_candidates(repo, chunks, rewrite.semantic, POOL, '')
        pools = candidate_pools(lex, dense)
        sizes.append({'id': case['id'], 'bm25': len(lex), 'vector': len(dense),
                      'deduplicatedUnion': len({chunk_key(c) for c in lex + dense}),
                      'selected': {name: len(pool) for name, pool in pools.items()}})
        if window:
            for name, ranking in window_rankings(rewrite.semantic, pools['weighted']).items():
                final[name].append(score(case, ranking))
        else:
            for name, pool in pools.items():
                pre = score(case, pool)
                raw[name].append(pre)
                final[name].append(pre if name == 'vector' else
                                   score(case, rerank(rewrite.semantic, pool, max(CUTOFFS))))
        print(f'{seq}/{len(cases)} {case["id"]}', flush=True)
    if window:
        return sizes, {name: {'metrics': summary(rows), 'cases': rows,
                              'evidenceChangesVsFullRerank': compare_groups(rows, final['rerank150']),
                              'evidenceChangesVsUnranked': compare_groups(rows, final['unranked'])}
                       for name, rows in final.items()}
    return sizes, {name: {'metrics': summary(rows), 'beforeRerank': summary(raw[name]),
                          'evidenceChangesVsCurrent': compare_groups(rows, final['current']),
                          'cases': rows} for name, rows in final.items()}


async def run(db, output, window=False):
    snapshot, cases, digest = read_dataset()
    dev = [c for c in cases if c['split'] == 'dev']
    scored = [c for c in dev if c['answerable']]
    if not scored:
        raise ValueError('开发集没有可评测的题目。')
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / 'corpus.db')
        try:
            engine = HybridRetrieval(store, make_embedder(db.resolve().parent))
            with closing(sqlite3.connect(Path(tmp) / 'corpus.db', uri=True)) as dest:
                copy_corpus(dest, db.resolve(), snapshot['repo'], True)
            validate(store.db, snapshot, dev)
            sizes, results = await experiment(store, engine, snapshot, scored, window)
        finally:
            store.close()
    report = dict(snapshot=snapshot, split='dev', scored=len(scored), excludedCount=len(dev)-len(scored),
                  completedAt=datetime.now(timezone.utc).isoformat(), datasetSha256=digest,
                  chunkerVersion=CHUNKER_VERSION, embeddingModel=engine.embedder.identity, scoringVersion=3,
                  config=dict(perChannel=POOL, retainedPool=POOL, cutoffs=list(CUTOFFS), rrfK=RRF_K,
                              currentWeights={'bm25': 1, 'vector': 1}, weightedWeights={'bm25': 1, 'vector': VECTOR_WEIGHT},
                              reservedHeadPerChannel=HEAD, reservedOrder='weighted',
                              reranked=['current', 'weighted', 'reserved'], groupNumbersStartAt=1),
                  candidates=sizes, results=results)
    if window:
        report['config'] = dict(perChannel=POOL, retainedPool=POOL, cutoffs=list(CUTOFFS), rrfK=RRF_K,
                                weights={'bm25': 1, 'vector': VECTOR_WEIGHT}, groupNumbersStartAt=1,
                                rerankWindows={'unranked': None, 'rerank150': POOL, 'rerank50': max(CUTOFFS)},
                                top50MembershipVerified=len(scored))
    write_report(output, report)
    print(json.dumps({n: v['metrics'] for n, v in results.items()}, ensure_ascii=False), flush=True)
    print(f'报告：{output.resolve()}', flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db', type=Path, default=Path('data/repopilot.db'))
    p.add_argument('--output', type=Path)
    p.add_argument('--rerank-window', action='store_true', help='固定 2:1 融合，比较不重排、150 内重排和 50 内重排')
    args = p.parse_args()
    filename = 'loopforge-dev-rerank-window.json' if args.rerank_window else 'loopforge-dev-fusion.json'
    asyncio.run(run(args.db, args.output or args.db.parent / 'evaluations' / filename, args.rerank_window))
