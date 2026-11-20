"""Complete partial Go functions after ranking, using a source-versioned Serena index."""
import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
import re

EXTRA_PER_HIT = 24
EXTRA_PER_SEARCH = 40
MAX_SOURCE_CHARS = 9000  # ask_agent.cite's existing payload cap
SCHEMA = 1


def group_symbols(symbols):
    groups = defaultdict(list)
    for s in symbols:
        groups[s['path']].append((s['start'], s['end'], s['name']))
    return dict(groups)


@lru_cache(maxsize=4)
def _read(path, stamp):
    data = json.loads(path.read_bytes())
    if data['schema'] != SCHEMA or data['indexVersion'] != path.stem:
        raise ValueError('Serena index version mismatch')
    return group_symbols(data['symbols'])


def load_index(data_dir, version):
    if not re.fullmatch('[a-f0-9]{64}', version or ''):
        return {}
    path = Path(data_dir)/'serena'/f'{version}.json'
    try:
        stat = path.stat()
        return _read(path, (stat.st_mtime_ns, stat.st_size))
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def complete(items, sources, symbols, budget=EXTRA_PER_SEARCH):
    """Return the same slots in the same order. Never clip or replace original evidence."""
    result = list(items)
    used = 0
    for j,c in enumerate(items[:5]):
        p,lo,hi = c['path'],c['start'],c['end']
        if not p.endswith('.go') or p not in symbols or p not in sources:
            continue
        options = []
        for a,b,name in symbols[p]:
            overlap = min(hi,b)-max(lo,a)+1
            extra = max(0,lo-a)+max(0,b-hi)
            if overlap > 0 and 0 < extra <= min(EXTRA_PER_HIT, budget-used):
                options.append((-overlap,extra,a,b,name))
        if not options:
            continue
        lines = sources[p].split('\n')
        for _,extra,a,b,name in sorted(options):
            start,end = min(lo,a),max(hi,b)
            if not 1 <= start <= end <= len(lines):
                continue
            text = '\n'.join(lines[start-1:end])
            if len(text)>MAX_SOURCE_CHARS:
                continue
            result[j] = {**c, 'start':start,'end':end,'text':text,
                         'serenaCompletion':{'symbol':name,'originalStart':lo,'originalEnd':hi,'addedLines':extra}}
            used += extra
            break
    return result, used
