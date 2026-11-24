"""Aggregate the paired routed/precise trial without assuming every turn used the new path."""
from argparse import ArgumentParser
from collections import Counter
import json
from pathlib import Path
from statistics import median

from eval.run_loopforge import write_report


from typing import Any


def summarize(report) -> dict[str, Any]:
    modes=('routed','routed_precise')
    ids=report['protocol']['cases']
    rows={(r['id'],r['mode']):r for r in report['answerRuns']}
    if set(rows)!={(i,m) for i in ids for m in modes} or len(rows)!=len(report['answerRuns']):
        raise ValueError('Incomplete or duplicate pairs')
    metrics={}
    pairs=[]
    for m in modes:
        counts=Counter()
        costs=[]
        for i in ids:
            r=rows[i,m]; g=r['groups']
            if r['usage']['reportedRounds']!=r['rounds']: raise ValueError('Missing supplier usage')
            costs.append(r['usage']['input']+r['usage']['output'])
            counts.update(dict(required=r['required'],initial=len(g['initialTop5']),afterSearch=len(g['afterSearch']),
                visible=len(g['afterAllReads']),final=len(g['finalCited']),complete=int(len(g['finalCited'])==r['required']),
                input=r['usage']['input'],output=r['usage']['output'],tools=r['tools'],rounds=r['rounds']))
        metrics[m]={**counts,'tokens':sum(costs),'medianTokens':median(costs),'perComplete':sum(costs)/counts['complete'] if counts['complete'] else None}
    exact=Counter()
    for i in ids:
        old,new=(rows[i,m] for m in modes)
        if old['groups']['initialTop5']!=new['groups']['initialTop5']: raise ValueError('Unpaired first evidence')
        a,b=(set(r['groups']['finalCited']) for r in (old,new))
        hits=[e for e in new['events'] if e['count']]
        exact.update(e['trigger'] for e in hits)
        pairs.append(dict(id=i,winner='tie' if len(a)==len(b) else 'candidate' if len(b)>len(a) else 'control',
                          gained=sorted(b-a),lost=sorted(a-b),precisionUsed=bool(hits),
                          attempted=len(new['events']),applied=len(hits),
                          tokensDelta=sum(new['usage'][k]-old['usage'][k] for k in ('input','output'))))
    return dict(metrics=metrics,questionPairs=pairs,
                winners=dict(Counter(r['winner'] for r in pairs)),
                usedWinners=dict(Counter(r['winner'] for r in pairs if r['precisionUsed'])),
                attempts=sum(r['attempted'] for r in pairs),applied=sum(r['applied'] for r in pairs),triggers=dict(exact),
                questionsApplied=sum(r['precisionUsed'] for r in pairs),failedAttempts=report['errors'])


if __name__=='__main__':
    p=ArgumentParser(description=__doc__)
    p.add_argument('raw',type=Path);p.add_argument('summary',type=Path)
    a=p.parse_args()
    write_report(a.summary,summarize(json.loads(a.raw.read_text(encoding='utf8'))))
