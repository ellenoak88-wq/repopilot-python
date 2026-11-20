"""RepoQA paired experiment: source-only Serena function index vs frozen hybrid retrieval."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
from statistics import mean
import subprocess
import sys
import tempfile

from eval.compare_fusion import compare_groups, summary
from eval.run_loopforge import score, write_report
from eval.run_repoqa import RELEASE, SHA256, reference
from repopilot.hybrid import chunk_key
from repopilot.retrieval import search


def interleave(base, symbols, k=50):
    out, seen = [], set()
    a,b = iter(base), iter(symbols)
    for _ in range(len(base)+len(symbols)):
        for stream in (a,a,b):
            for item in stream:
                key=chunk_key(item)
                if key not in seen:
                    out.append(item)
                    seen.add(key)
                    break
            if len(out)==k:
                return out
    return out


def line_budget(items, budget):
    """Simulate a prefix reader with a hard line budget, including partial last result."""
    out=[]
    for item in items:
        if budget<=0:
            break
        end=min(item['end'], item['start']+budget-1)
        out.append({**item,'end':end})
        budget-=end-item['start']+1
    return out


def symbol_index(source, exe):
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)/'src'
        root.mkdir()
        (root/'go.mod').write_text('module example.invalid/bench\n\ngo 1.23\n',encoding='utf8')
        for path, text in source['content'].items():
            if not path.endswith('.go'):
                continue
            f=(root/path).resolve()
            if not f.is_relative_to(root) or f==root:
                raise ValueError(f'Invalid source path: {path}')
            f.parent.mkdir(exist_ok=True,parents=True)
            f.write_bytes(text.encode('utf8'))
        dest=Path(tmp)/'symbols.json'
        env={**os.environ,'GOPROXY':'off','GOSUMDB':'off','GOTOOLCHAIN':'local','GOWORK':'off','CGO_ENABLED':'0','GOTELEMETRY':'off'}
        subprocess.run([exe,'-B',str(Path(__file__).with_name('serena_symbols.py')),str(root),str(dest)],
                       env=env,check=True,timeout=900)
        index=json.loads(dest.read_bytes())
    docs=[]
    lines={p:s.split('\n') for p,s in source['content'].items()}
    for sym in index.pop('symbols'):
        a,b=sym['start'],sym['end']
        if not 1<=a<=b<=len(lines[sym['path']]):
            raise ValueError(f'Invalid Serena range: {sym}')
        docs.append(dict(path=sym['path'],start=a,end=b,scope=sym['name'],
                         text='\n'.join(lines[sym['path']][a-1:b])))
    if not docs:
        raise ValueError('No Serena symbol candidates')
    return docs,index


def run(args):
    data=args.dataset.read_bytes()
    if hashlib.sha256(data).hexdigest()!=SHA256:
        raise ValueError('RepoQA release mismatch')
    sources=json.loads(gzip.decompress(data))['go']
    baseline=json.loads(args.baseline.read_bytes())
    if baseline['sha256']!=SHA256 or baseline['questionCount']!=100 or baseline['language']!='go':
        raise ValueError('Invalid baseline report')
    refrows={r['id']:r for r in baseline['results']['unranked']['cases']}
    versions={r['repo']:r['sha'] for r in baseline['repositories']}
    rows={s:[] for s in ('hybrid','symbols','hybrid_serena')}
    diagnostics={s:[] for s in rows}
    manifests=[]
    for source in sources:
        rid=source['repo']
        if versions[rid]!=source['commit_sha']:
            raise ValueError('Commit mismatch')
        print(f'Indexing {rid}',flush=True)
        docs,meta=symbol_index(source,args.python)
        manifests.append(dict(repo=rid,sha=versions[rid],symbols=len(docs),**meta))
        for i,n in enumerate(source['needles'],1):
            cid=f'{rid}#{i}'
            base=refrows[cid]['results_at_50']
            symbols=search(docs,n['description'],50)
            lists={'hybrid':base,'symbols':symbols,'hybrid_serena':interleave(base,symbols)}
            ref=reference(n,source['content'][n['path']])
            case=dict(id=cid,evidence_groups=[dict(any_of=[ref])])
            budget=sum(c['end']-c['start']+1 for c in base[:5])
            for name,items in lists.items():
                row=score(case,items)
                if name=='hybrid' and row['union_ranks_at_50']!=refrows[cid]['union_ranks_at_50']:
                    raise ValueError('Baseline score drift')
                rows[name].append(row)
                decl=next((j for j,c in enumerate(items,1) if c['path']==ref['path'] and c['start']<=ref['start']<=c['end']),None)
                clipped=score(case,line_budget(items[:5],budget))
                diagnostics[name].append(dict(id=cid,declarationLineRank=decl,
                    linesTop5=sum(c['end']-c['start']+1 for c in items[:5]),budget=budget,
                    budgetHit5=clipped['hit_rate_at_5']))
        print(f'{rid}: {len(docs)} symbols; {len(source["needles"])} scored',flush=True)
    if len(manifests)!=10 or len(rows['hybrid'])!=100:
        raise ValueError('Incomplete run')
    results={}
    for name,rs in rows.items():
        ds=diagnostics[name]
        results[name]=dict(metrics=summary(rs),changesVsHybrid=compare_groups(rs,rows['hybrid']),
                 declarationHits={str(k):sum(0<(d['declarationLineRank'] or 999)<=k for d in ds) for k in (5,50)},
                 equalLineBudgetHits5=sum(d['budgetHit5'] for d in ds),
                 meanLines5=mean(d['linesTop5'] for d in ds), diagnostics=ds,cases=rs)
    report=dict(dataset='RepoQA Go',release=RELEASE,sha256=SHA256,questions=100,repositories=manifests,
                baselineSha256=hashlib.sha256(args.baseline.read_bytes()).hexdigest(),
                protocol='hybrid 2 slots, Serena full symbol BM25 1 slot, dedup by path/start/end; no LLM',
                results=results)
    write_report(args.output,report)
    print(json.dumps({k:[v['metrics'],v['declarationHits'],v['equalLineBudgetHits5'],v['meanLines5']] for k,v in results.items()}))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--python',required=True,help='Interpreter with serena-agent==2.1.0')
    p.add_argument('--dataset',type=Path,default=Path(f'data/benchmarks/repoqa/repoqa-{RELEASE}.json.gz'))
    p.add_argument('--baseline',type=Path,default=Path(f'data/evaluations/repoqa-go-{RELEASE}.json'))
    p.add_argument('--output',type=Path,default=Path('data/evaluations/repoqa-go-serena.json'))
    run(p.parse_args())
