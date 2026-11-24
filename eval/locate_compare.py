"""Compare default first evidence on a frozen public corpus. Optional same-model answer replay."""
import argparse
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import hashlib
import time

from eval.run_loopforge import copy_corpus, evidence_counts, read_dataset, score, validate, write_report
from eval.post_search import stages
from repopilot.agent import ask_agent
from repopilot.completion import complete, load_index
from repopilot.document_search import DocumentSourceSearch
from repopilot.embeddings import make_embedder
from repopilot.gap_retrieval import soft_search
from repopilot.hybrid import HybridRetrieval
from repopilot.models import select_model
from repopilot.store import Store


async def run(args):
    snapshot, dataset, digest = read_dataset()
    cases = [c for c in dataset if c['split']=='dev' and c['answerable']]
    directory = args.db.resolve().parent
    with tempfile.TemporaryDirectory() as tmp, closing(Store(Path(tmp)/'snap.db')) as store:
        rid = snapshot['repo']
        emb = make_embedder(directory)
        old = HybridRetrieval(store,emb,serena_dir=directory)
        docs = HybridRetrieval(store,emb,documents=True)
        assert store.filename is not None
        with closing(sqlite3.connect(store.filename.as_uri(),uri=True)) as dest:
            copy_corpus(dest,args.db.resolve(),rid,True)
        validate(store.db,snapshot,cases)
        repo = store.get(rid)
        assert repo is not None
        if args.all_answers and args.output.exists() and not args.resume:
            raise ValueError('Report already exists; use --resume or choose a new output file')
        print('Validated frozen corpus; preparing document index', flush=True)
        if getattr(args,'doc_cache',None):
            with closing(sqlite3.connect(store.filename.as_uri(),uri=True)) as dest:
                dest.execute('ATTACH DATABASE ? AS cached', (args.doc_cache.resolve().as_uri()+'?mode=ro',))
                with dest:
                    for t in ('document_indexes','document_batches'):
                        dest.execute(f'INSERT INTO {t} SELECT * FROM cached.{t} WHERE repo=?',(rid,))
            if docs.status(repo)['state']!='ready':
                raise ValueError('Document index fingerprint mismatch')
        else:
            await docs.build(repo)
        if old.status(repo)['state'] != 'ready':
            raise ValueError('Expected matching legacy index')
        files, chunks = store.files(rid), store.chunks(rid)
        symbols = load_index(directory,repo['indexVersion'])
        locator = DocumentSourceSearch(docs,repo,store.chunks(rid,documents=True),files,symbols)
        source = {f['path']:f['content'] for f in files}
        async def baseline(query,limit):
            result = await old.retrieve(repo,chunks,query,limit)
            result['items'], _ = complete(result['items'],source,symbols)
            return result
        async def gap(query,kind):
            items = soft_search(chunks,query,kind)
            return {'items':complete(items,source,symbols)[0]}
        async def empty(query,limit):
            return dict(items=[],actual='local',warning='')
        rows = {}
        answers = []
        report = dict(snapshot=snapshot,datasetSha256=digest,split='dev',questionCount=len(cases),
                      method='First evidence @5, no chat history or Wiki hints; answer replay uses the same model and tool-round cap. Citation coverage is not correctness.')
        if args.all_answers:
            await full_replay(args, cases, repo, files, chunks, locator, baseline, gap, empty, report)
            return
        for mode,first in ([] if args.answers_only else [('routed',baseline),('locate',locator.retrieve),('agent_only',empty)]):
            metrics = []
            for c in cases:
                initial = await first(c['question'],5)
                if initial.get('warning'): raise ValueError(initial['warning'])
                metrics.append(score(c,initial['items']))
            rows[mode] = evidence_counts(metrics,5)
        report.update(firstEvidence=rows,answerRuns=answers)
        write_report(args.output,report)
        for case_id in args.answer_ids:
            c = next(c for c in cases if c['id']==case_id)
            for mode,first in [('routed',baseline),('locate',locator.retrieve),('agent_only',empty)]:
                started = time.perf_counter()
                config = select_model(args.model)
                result = await ask_agent(repo=repo,files=files,chunks=chunks,question=c['question'],retriever=first,
                    config=config,gap_retriever=gap,locator=None if mode=='routed' else locator)
                stage = stages(result,c['evidence_groups'])
                answers.append(dict(id=case_id,mode=mode,model=config['model'],seconds=round(time.perf_counter()-started,2),
                    tools=result['toolCalls'],usage=result['usage'],citedGroups=len(stage['finalCited'][0]),required=len(c['evidence_groups']),
                    answer=result['answer'],sources=result['sources']))
                print(case_id,mode,answers[-1]['citedGroups'],flush=True)
                write_report(args.output,report)


async def full_replay(args,cases,repo,files,chunks,locator,baseline,gap,empty,report):
    """Fresh sessions; rotate arm order and checkpoint every completed arm."""
    modes = {'routed': baseline, 'locate': locator.retrieve, 'agent_only': empty}
    config = select_model(args.model)
    if not config['key']:
        raise ValueError('Missing model credentials')
    protocol = dict(version=1,model=config['model'],effort=config['effort'],cases=[c['id'] for c in cases],
                    dataset=report['datasetSha256'],snapshot=repo['indexVersion'],
                    gatewayHash=hashlib.sha256(config['base'].encode()).hexdigest(),
                    maxToolRounds=4,history=False,wiki=False)
    if args.resume and args.output.exists():
        prev = json.loads(args.output.read_text(encoding='utf-8'))
        if prev.get('protocol') != protocol:
            raise ValueError('Protocol mismatch')
        report.update(prev)
    report.update(protocol=protocol)
    report.setdefault('errors',[])
    answers = report.setdefault('answerRuns',[])
    done = {(a['id'],a['mode']) for a in answers}
    gate = asyncio.Semaphore(args.workers)
    async def trial(c,mode):
        async with gate:
            key = (c['id'], mode)
            if key in done:
                return
            counts = {'warning': ''}
            async def first(query,limit):
                result = await modes[mode](query,limit)
                counts['warning'] = result.get('warning','')
                if counts['warning']:
                    raise RuntimeError(counts['warning'])
                return result
            started = time.perf_counter()
            try:
                r = await ask_agent(repo=repo,files=files,chunks=chunks,question=c['question'],
                    retriever=first,config=config,gap_retriever=gap,locator=None if mode=='routed' else locator)
                stage = stages(r,c['evidence_groups'])
                a = dict(id=c['id'],category=c.get('category'),mode=mode,model=config['model'],
                         seconds=round(time.perf_counter()-started,2),tools=r['toolCalls'],usage=r['usage'],
                         rounds=sum(s['label']=='模型分析' for s in r['trace']),
                         groups={k:sorted(v[0]) for k,v in stage.items()},
                         required=len(c['evidence_groups']),answer=r['answer'],sources=r['sources'],trace=r['trace'])
                answers.append(a)
                done.add(key)
                print(f"{len(done)}/{len(cases)*3} {key}",flush=True)
            except (ValueError,RuntimeError,OSError) as exc:
                report['errors'].append(dict(id=key[0],mode=mode,error=str(exc),seconds=round(time.perf_counter()-started,2)))
                print(f'ERROR {key}: {exc}',flush=True)
            write_report(args.output,report)
    order=list(modes)
    await asyncio.gather(*(trial(c,mode) for i,c in enumerate(cases) for mode in order[i%3:]+order[:i%3]))
    if len(done)!=len(cases)*3:
        raise ValueError('Incomplete report: use --resume for missing arms')


if __name__=='__main__':
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True,help='Archived or exported LoopForge corpus with a valid legacy index')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--answer-ids',nargs='*',default=[])
    parser.add_argument('--answers-only',action='store_true',help='Skip the full first-evidence replay for answer spot checks')
    parser.add_argument('--all-answers',action='store_true')
    parser.add_argument('--doc-cache',type=Path,help='Optional SQLite copy of the matching document index')
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--workers',type=int,choices=range(1,9),default=4)
    parser.add_argument('--model',default='gpt-5.4-mini')
    asyncio.run(run(parser.parse_args()))
