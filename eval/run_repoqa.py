"""Offline retrieval adaptation of RepoQA SNF, not the official generation benchmark."""
from typing import Any

import argparse
import asyncio
import gzip
import hashlib
import json
from pathlib import Path
import tempfile

from eval.compare_fusion import POOL, candidate_pools, window_rankings, summary, compare_groups
from eval.run_loopforge import score, write_report
from repopilot.chunking import CHUNKER_VERSION
from repopilot.embeddings import make_embedder
from repopilot.hybrid import HybridRetrieval
from repopilot.query_rewrite import rewrite_query
from repopilot.retrieval import search
from repopilot.store import Store

RELEASE = '2024-06-23'
SHA256 = 'c050a2ad90a7df89d9dc1f1c3b3b20683edd20a56293b35fcaae43dec115d681'
URL = f'https://github.com/evalplus/repoqa_release/releases/download/{RELEASE}/repoqa-{RELEASE}.json.gz'


def reference(needle, source):
    data = source.encode('utf-8')
    i, j = needle['start_byte'], needle['end_byte']
    if not 0 <= i < j <= len(data):
        raise ValueError('Invalid gold byte range')
    start = data.count(b'\n', 0, i) + 1
    end = data.count(b'\n', 0, j - 1) + 1
    if (start - 1, end) != (needle['start_line'], needle['end_line']):
        raise ValueError(f"Inconsistent gold lines: {needle['path']} {start}:{end}")
    return dict(path=needle['path'], start=start, end=end)


async def run(args):
    blob = args.dataset.read_bytes()
    if hashlib.sha256(blob).hexdigest() != SHA256:
        raise ValueError('Dataset SHA-256 mismatch')
    repos = json.loads(gzip.decompress(blob))[args.language]
    if args.repo:
        repos = [repo for repo in repos if repo['repo'] == args.repo]
        if not repos:
            raise ValueError('Repository is not part of this language subset')
    models = make_embedder(args.data_dir)
    names = ['bm25'] if args.bm25 else ['unranked', 'rerank150', 'rerank50']
    rows = {key: [] for key in names}
    manifests = []
    for source in repos:
        rid = source['repo']
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'bench.db')
            try:
                repo = store.save_repository(dict(id=rid, name=rid, sha=source['commit_sha']),
                                             [dict(path=p, content=s) for p,s in source['content'].items()])
                engine = HybridRetrieval(store, models)
                chunks = store.chunks(rid)
                print(f'{rid}: indexing {len(chunks)} chunks', flush=True)
                state = {'vectorCount': 0} if args.bm25 else await engine.build(repo,scope="full")
                for i, needle in enumerate(source['needles'], 1):
                    q = rewrite_query(needle['description'])
                    if args.bm25:
                        rankings = {'bm25': search(chunks, needle['description'], 50)}
                    else:
                        lex = search(chunks, q.lexical, POOL)
                        dense = await engine._vector_candidates(repo, chunks, q.semantic, POOL, '')
                        weighted = candidate_pools(lex, dense)['weighted']
                        rankings = window_rankings(q.semantic, weighted)
                    ref = reference(needle, source['content'][needle['path']])
                    case = dict(id=f'{rid}#{i}', evidence_groups=[dict(any_of=[ref])])
                    for key, ranking in rankings.items():
                        row = score(case, ranking)
                        row.update(target=ref, symbol=needle['name'])
                        rows[key].append(row)
                manifests.append(dict(repo=rid, sha=repo['sha'], files=len(source['content']), chunks=len(chunks),
                                      windows=state['vectorCount'], questions=len(source['needles'])))
                print(f'{rid}: {len(source["needles"])} scored', flush=True)
            finally:
                store.close()
    results = {k: dict(metrics=summary(v), changesVsUnranked=compare_groups(v,rows.get('unranked',v)), cases=v)
               for k,v in rows.items()}
    report: dict[str, Any] = dict(dataset='RepoQA Searching Needle Function', release=RELEASE, source=URL, sha256=SHA256,
                  language=args.language, questionCount=len(rows[names[0]]), repositories=manifests,
                  protocol='source files in release; full target function span; retrieval only; original descriptions',
                  chunker=CHUNKER_VERSION, embedding=models.identity, perChannel=POOL, weights={'vector':2,'bm25':1},
                  cutoffs=[5,50], results=results)
    suffix = '-bm25' if args.bm25 else ''
    if args.repo:
        suffix += '-' + args.repo.replace('/', '-')
    if args.bm25:
        report.update(embedding=None, perChannel=50, weights=None)
    write_report(args.output or args.data_dir/'evaluations'/f'repoqa-{args.language}-{RELEASE}{suffix}.json',report)
    print(json.dumps({k:v['metrics'] for k,v in results.items()}),flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--dataset', type=Path, default=Path(f'data/benchmarks/repoqa/repoqa-{RELEASE}.json.gz'))
    p.add_argument('--data-dir', type=Path, default=Path('data'))
    p.add_argument('--output', type=Path)
    p.add_argument('--repo', help='Optional single repository for a quick paired evaluation')
    p.add_argument('--bm25', action='store_true', help='Run only the production lexical baseline')
    p.add_argument('--language', default='go', choices=['go','python','cpp','rust','typescript','java'])
    asyncio.run(run(p.parse_args()))
