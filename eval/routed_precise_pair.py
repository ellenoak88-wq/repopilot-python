"""Fresh paired replay from the archived routed arm's exact first excerpts."""
import argparse
import asyncio
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from eval.run_loopforge import read_dataset, validate, write_report
from eval.post_search import stages
from repopilot.agent import ask_agent
from repopilot.chunking import chunk_file
from repopilot.completion import complete, load_index
from repopilot.gap_retrieval import soft_search
from repopilot.locate import is_document, locate
from repopilot.models import select_model
from repopilot.routing import ERROR, ERROR_PHRASE
from repopilot.serena_search import explicit_names

MODES = ('routed','routed_precise')


def targets(query, files, symbols):
    """Require a real path/basename, an exact defined symbol or a literal error in source."""
    words=set(re.findall(r'[\w./-]+',query,re.ASCII))
    paths={f['path'] for f in files if f['path'] in words or Path(f['path']).name in words}
    names=explicit_names(query)
    # Tool queries are often lists of words; accept exact spelling from the symbol index.
    spans={p for p,rows in symbols.items() if any(name in names or name in words or
                name.rsplit('.',1)[-1] in names|words for _,_,name in rows)}
    errors=[m[1] for m in ERROR.finditer(query)]+[m[0] for m in ERROR_PHRASE.finditer(query)]
    if paths:
        return 'path',[f for f in files if f['path'] in paths]
    if spans:
        return 'symbol',[f for f in files if f['path'] in spans]
    if errors:
        matches=[f for f in files if any(e.casefold() in f['content'].casefold() for e in errors)]
        if matches: return 'error',matches
    return '',[]


async def run(a):
    raw=a.baseline.read_bytes()
    previous=json.loads(raw)
    snap,cases,digest=read_dataset()
    cases=[c for c in cases if c['answerable'] and c['split']=='dev']
    config=select_model(a.model)
    if not config['key']: raise ValueError('Missing provider credentials')
    old={r['id']:r for r in previous['answerRuns'] if r['mode']=='routed'}
    proto=dict(previous['protocol'])
    if (previous['datasetSha256']!=digest or proto['dataset']!=digest or proto['snapshot']!=snap['index_version']
            or proto['model']!=config['model'] or proto['effort']!=config['effort'] or
            proto['gatewayHash']!=hashlib.sha256(config['base'].encode()).hexdigest() or
            proto['cases']!=[c['id'] for c in cases] or set(old)!=set(proto['cases'])):
        raise ValueError('Baseline mismatch')
    proto.update(experiment='routed-precise-v1',baselineSha256=hashlib.sha256(raw).hexdigest())
    with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        validate(db,snap,cases)
        repo=json.loads(db.execute('SELECT metadata FROM repositories WHERE id=?',(snap['repo'],)).fetchone()[0])
        files=[dict(path=p,content=t) for p,t in db.execute('SELECT path,content FROM files WHERE repo=? ORDER BY path',(snap['repo'],))]
    source={f['path']:f['content'] for f in files}
    code=[f for f in files if not is_document(f['path'])]
    chunks=[c for f in files for c in chunk_file(f['path'],f['content'])]
    symbols=load_index(a.db.resolve().parent,repo['indexVersion'])
    report: dict[str, Any]=dict(protocol=proto,answerRuns=[],errors=[])
    if a.output.exists():
        report=json.loads(a.output.read_text(encoding='utf8'))
        if not a.resume or report['protocol']!=proto: raise ValueError('Refusing incompatible overwrite')
    done={(r['id'],r['mode']) for r in report['answerRuns']}
    gate=asyncio.Semaphore(a.workers)

    async def one(c,mode):
        key=(c['id'],mode)
        if key in done: return
        async with gate:
            base=old[c['id']]
            ids=next(s['sourceIds'] for s in base['trace'] if s['label']=='检索仓库')
            sources={s['id']:s for s in base['sources']}
            initial=[{k:sources[i][k] for k in ('path','start','end','text')} for i in ids]
            seen=list(initial)
            events=[]
            async def first(q,k):
                assert q==c['question'] and k==5
                return dict(actual='hybrid',items=initial)
            async def gap(q,kind):
                hits=[]
                if mode=='routed_precise' and kind!='docs':
                    trigger,subset=targets(q,code,symbols)
                    if subset:
                        hits=await asyncio.to_thread(locate,subset,symbols,q,kind=kind,limit=8,exclude=seen)
                        events.append(dict(query=q,trigger=trigger,count=len(hits)))
                if not hits:
                    ranked=await asyncio.to_thread(soft_search,chunks,q,kind)
                    hits=complete(ranked,source,symbols)[0]
                seen.extend(hits)
                return dict(items=hits)
            start=time.perf_counter()
            try:
                r=await ask_agent(repo=repo,files=files,chunks=chunks,question=c['question'],config=config,
                                  retriever=first,gap_retriever=gap)
                metrics=stages(r,c['evidence_groups'])
                groups={k:sorted(v[0]) for k,v in metrics.items()}
                if groups['initialTop5']!=base['groups']['initialTop5']:
                    raise ValueError('Frozen evidence mismatch')
                n=sum(s['label']=='模型分析' for s in r['trace'])
                report['answerRuns'].append(dict(id=key[0],mode=mode,required=len(c['evidence_groups']),groups=groups,
                    seconds=round(time.perf_counter()-start,2),rounds=n,usage=r['usage'],tools=r['toolCalls'],
                    events=events,answer=r['answer'],sources=r['sources'],trace=r['trace']))
                done.add(key)
                print(len(done), key,flush=True)
            except (ValueError,OSError,RuntimeError) as e:
                report['errors'].append(dict(id=key[0],mode=mode,error=str(e)))
                print('ERROR',key,str(e),flush=True)
            write_report(a.output,report)
    await asyncio.gather(*(one(c,m) for i,c in enumerate(cases) for m in (MODES if i%2==0 else MODES[::-1])))
    if len(done)!=2*len(cases): raise ValueError('Incomplete: resume missing arms')


if __name__=='__main__':
    load_dotenv()
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,required=True)
    p.add_argument('--baseline',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--resume',action='store_true')
    p.add_argument('--model',default='gpt-5.4-mini')
    p.add_argument('--workers',type=int,choices=range(1,9),default=6)
    asyncio.run(run(p.parse_args()))
