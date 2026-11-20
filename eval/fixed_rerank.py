"""Compare rerankers on frozen candidates; lock a dev winner before the Go evaluation."""
import argparse
import gzip
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from eval.compare_fusion import compare_groups, summary
from eval.run_loopforge import read_dataset, score, validate, write_report
from eval.run_repoqa import RELEASE, SHA256, reference
from repopilot.chunking import CHUNKER_VERSION, chunk_file
from repopilot.hybrid import chunk_key
from repopilot.rerank import rerank

D = Path('data/evaluations')
DEV = D / 'loopforge-dev-rerank-window.json'
GO = D / f'repoqa-go-{RELEASE}.json'
LOCK = D / 'loopforge-dev-fixed-rerank.json'
REV = '1427fd652930e4ba29e8149678df786c240d8825'
MODEL = 'cross-encoder/mmarco-mMiniLMv2-L12-H384-v1'
WEIGHTS = {'model_quint8_avx2.onnx': '6c2513767fb63d008a4377bef7a7a3555433d9436342bb53e35a3a72ffc52d4b',
           'tokenizer.json': '62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626'}
ORDER = ['unranked', 'rules', 'ce', 'blend']
POLICY = 'Top5 macro union, then Top5 macro single, then simplicity: ' + ', '.join(ORDER)
MODEL_DIR = Path('data/models/mmarco-ce-1427fd6')


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def require(ok, why):
    if not ok:
        raise ValueError(why)


class Encoder:
    def __init__(self):
        for name, expected in WEIGHTS.items():
            require(digest(MODEL_DIR/name) == expected, f'Unexpected hash: {name}')
        self.tok = Tokenizer.from_file(str(MODEL_DIR/'tokenizer.json'))
        self.tok.enable_truncation(max_length=256)
        self.tok.enable_padding(pad_id=self.tok.token_to_id('<pad>'), pad_token='<pad>')
        opt = ort.SessionOptions()
        opt.intra_op_num_threads = 4
        self.model = ort.InferenceSession(str(MODEL_DIR/'model_quint8_avx2.onnx'), opt,
                                          providers=['CPUExecutionProvider'])
        self.inputs = [x.name for x in self.model.get_inputs()]

    def order(self, q, pool):
        scores = []
        for pos in range(0, len(pool), 8):
            pairs = [(q, f"{c['path']} {c.get('scope', '')}\n{c['text']}") for c in pool[pos:pos+8]]
            enc = self.tok.encode_batch(pairs)
            attrs = {'input_ids': 'ids', 'attention_mask': 'attention_mask', 'token_type_ids': 'type_ids'}
            batch = {k: np.asarray([getattr(e, attrs[k]) for e in enc], dtype=np.int64) for k in self.inputs}
            output = self.model.run(None, batch)[0]
            if not isinstance(output, np.ndarray):
                raise ValueError("Expected a dense array of reranker scores")
            values = output.reshape(-1)
            require(len(values) == len(pairs) and np.isfinite(values).all(), 'Invalid CE scores')
            scores.extend(values)
        return sorted(range(len(pool)), key=lambda i: -scores[i])


def ranking(name, q, pool, order):
    if name == 'unranked':
        return pool
    if name == 'rules':
        return rerank(q, pool, len(pool))
    if name == 'ce':
        return [pool[i] for i in order]
    require(name == 'blend', 'Unknown reranker')
    rank = {i: j for j, i in enumerate(order, 1)}
    return [pool[i] for i in sorted(range(len(pool)), key=lambda i: -(1/(61+i)+1/(60+rank[i])))]


def tasks(stage, source):
    if stage == 'dev':
        snap, cases, sha = read_dataset()
        require(snap == source['snapshot'] and sha == source['datasetSha256'], 'LoopForge snapshot changed')
        cases = [c for c in cases if c['split'] == 'dev' and c['answerable']]
        with closing(sqlite3.connect(Path('data/repopilot.db').resolve().as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            validate(db, snap, cases)
            files = dict(db.execute('SELECT path,content FROM files WHERE repo=?', (snap['repo'],)))
        for c in cases:
            yield c, c['question'], files
    else:
        gz = Path(f'data/benchmarks/repoqa/repoqa-{RELEASE}.json.gz')
        require(digest(gz) == SHA256 == source['sha256'], 'RepoQA snapshot changed')
        commits = {r['repo']: r['sha'] for r in source['repositories']}
        for r in json.loads(gzip.decompress(gz.read_bytes()))['go']:
            require(commits[r['repo']] == r['commit_sha'], 'Repo commit changed')
            for i, n in enumerate(r['needles'], 1):
                ref = reference(n, r['content'][n['path']])
                yield dict(id=f"{r['repo']}#{i}", evidence_groups=[dict(any_of=[ref])]), n['description'], r['content']


def run(stage):
    code_hash = digest(Path(__file__))
    source_path = DEV if stage == 'dev' else GO
    source = json.loads(source_path.read_bytes())
    require(source.get('chunkerVersion', source.get('chunker')) == CHUNKER_VERSION, 'Chunker changed')
    winner = None
    if stage == 'dev':
        names = ORDER
    else:
        lock = json.loads(LOCK.read_bytes())
        require(lock['codeSha256'] == code_hash and lock['candidateReportSha256'] == digest(DEV), 'Stale dev selection')
        winner = lock['winner']
        names = list(dict.fromkeys(['unranked', 'rules', winner]))
    inputs = {r['id']:r for r in source['results']['unranked']['cases']}
    controls = {r['id']:r for r in source['results']['rerank50']['cases']}
    rows = {name:[] for name in names}
    ce = Encoder() if {'blend','ce'}.intersection(names) else None
    times = []
    old_files = None
    cache = {}
    seen = set()
    for case, query, files in tasks(stage, source):
        cid = case['id']
        require(cid not in seen, 'Duplicate case')
        seen.add(cid)
        if files is not old_files:
            cache = {}
            old_files = files
        coords = inputs[cid]['results_at_50']
        pool = []
        for c in coords:
            path = c['path']
            if path not in cache:
                cache[path] = {chunk_key(x):x for x in chunk_file(path, files[path])}
            pool.append(dict(cache[path][chunk_key(c)], score=0))
        keys = set(map(chunk_key,pool))
        require(len(keys)==len(pool)==50, 'Invalid pool')
        start = perf_counter()
        order = ce.order(query,pool) if ce else []
        if ce:
            times.append(perf_counter()-start)
        for name in names:
            ranked = ranking(name,query,pool,order)
            require(len(ranked)==50 and set(map(chunk_key,ranked))==keys, 'Pool changed')
            row = score(case,ranked)
            if name in ('rules','unranked'):
                target = (controls if name=='rules' else inputs)[cid]
                require(row['results_at_50']==target['results_at_50'] and row['union_ranks_at_50']==target['union_ranks_at_50'],
                        f'Control drift: {cid}')
            rows[name].append(row)
        if len(seen)%10 == 0:
            print(f'{stage}: {len(seen)} scored',flush=True)
    require(seen==set(inputs)==set(controls) and len(seen)==(26 if stage=='dev' else 100), 'Incomplete stage')
    metrics = {name: summary(rs) for name, rs in rows.items()}
    results = {name:dict(metrics=metrics[name],changesVsUnranked=compare_groups(rs,rows['unranked']),cases=rs) for name,rs in rows.items()}
    if stage == 'dev':
        winner = max(names, key=lambda n: (metrics[n]['5']['unionRecallMacro'], metrics[n]['5']['singleRecallMacro']))
    report=dict(stage=stage,winner=winner,selectionPolicy=POLICY,questionCount=len(seen), candidateReportSha256=digest(source_path),
                codeSha256=code_hash,model=MODEL,revision=REV,maxTokens=256,batchSize=8,blend='equal RRF, k=60',
                ceMedianSeconds=median(times) if times else None,results=results)
    if stage=='go':
        report['devSelectionSha256']=digest(LOCK)
    write_report(LOCK if stage=='dev' else D/'repoqa-go-fixed-rerank.json', report)
    print('winner',winner, json.dumps({n:v['metrics'] for n,v in results.items()}),flush=True)


if __name__ == '__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage',choices=['dev','go'])
    run(p.parse_args().stage)
