"""Summarize frozen dev replays, preserving question-level pairing and evidence identity."""
import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median

from eval.run_loopforge import write_report


def summarize(report):
    ids=report['protocol']['cases']
    arms=('routed','locate','agent_only')
    runs={(r['id'],r['mode']):r for r in report['answerRuns']}
    if len(runs)!=len(report['answerRuns']) or set(runs)!={(i,m) for i in ids for m in arms}:
        raise ValueError('Expected one successful run for every question and arm')
    aggregate={}
    def group(r,stage):
        return set(r['groups'][stage])
    first='initialTop5'; seen='afterAllReads'; cited='finalCited'
    rows=[]
    for mode in arms:
        samples=[runs[i,mode] for i in ids]
        if any(s['usage']['reportedRounds']!=s['rounds'] for s in samples):
            raise ValueError('Incomplete supplier usage; do not treat missing usage as zero')
        a=Counter()
        token_samples=[]
        for r in samples:
            f,v,c=(group(r,k) for k in (first,seen,cited))
            assert f<=v and c<=v
            need=r['required']
            a.update({'required':need,'initial':len(f),'afterSearch':len(group(r,'afterSearch')),
                'visible':len(v),'final':len(c),'fullQuestions':int(len(c)==need),'hitQuestions':int(bool(c)),
                'zeroQuestions':int(not c),'addedVisible':len(v-f),'addedCited':len(c-f),
                'missingInitially':need-len(f),'questionsMissingInitially':int(len(f)<need),
                'questionsNewCited':int(bool(c-f)), 'questionsNewVisible':int(bool(v-f)),
                'questionsUsedEvidenceTools':int(any(s['label'] in ('补充检索','阅读文件') for s in r['trace'])),
                'input':r['usage']['input'],'output':r['usage']['output'],'rounds':r['rounds'],'tools':r['tools']})
            token_samples.append(r['usage']['input']+r['usage']['output'])
        aggregate[mode]={**a,'tokens':sum(token_samples),'medianTokens':median(token_samples),
                         'medianSeconds':median(r['seconds'] for r in samples),
                         'tokensPerFullyCoveredQuestion':(sum(token_samples)/a['fullQuestions'] if a['fullQuestions'] else None)}
    net=Counter()
    for i in ids:
        old,new=runs[i,'routed'],runs[i,'locate']
        fo,fn=group(old,first),group(new,first)
        co,cn=group(old,cited),group(new,cited)
        lost=fo-fn
        recovered=lost & cn
        vis=lost & group(new,seen)
        net.update({'oldOnlyInitial':len(lost),'oldOnlyInitialVisibleAgain':len(vis),'oldOnlyInitialCitedAgain':len(recovered),
                    'oldOnlyInitialQuestions':int(bool(lost)), 'newOnlyInitial':len(fn-fo),
                    'newOnlyFinal':len(cn-co),'oldOnlyFinal':len(co-cn),
                    'wins':int(len(cn)>len(co)),'ties':int(len(cn)==len(co)),'losses':int(len(cn)<len(co))})
        rows.append(dict(id=i,category=old['category'],needed=old['required'],
                         oldFirst=sorted(fo),newFirst=sorted(fn),oldFinal=sorted(co),newFinal=sorted(cn),
                         lostInitial=sorted(lost),seenAgain=sorted(vis),citedAgain=sorted(recovered),
                         pureFinal=runs[i,'agent_only']['groups'][cited]))
    return dict(questionCount=len(ids),aggregate=aggregate,paired=dict(net),pairs=rows,
                failedAttempts=report['errors'],scope='Successful-response provider input and output tokens; gold span coverage, not semantic correctness.')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('raw',type=Path)
    p.add_argument('summary',type=Path)
    a=p.parse_args()
    write_report(a.summary,summarize(json.loads(a.raw.read_text(encoding='utf-8'))))
