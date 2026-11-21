"""Complete partial functions after ranking, using a source-versioned Serena index."""
import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
import re

from .serena_languages import SUFFIXES, index_path

EXTRA_PER_HIT = 24
EXTRA_PER_SEARCH = 40
MAX_SOURCE_CHARS = 9000  # ask_agent.cite's existing payload cap
SCHEMA = 1


def group_symbols(symbols):
    groups = defaultdict(list)
    for s in symbols:
        groups[s['path']].append((s['start'], s['end'], s['name']))
    return dict(groups)


@lru_cache(maxsize=8)
def _merged(version, stamps):
    result = {}
    for path, language, _mtime, _size in stamps:
        try:
            data = json.loads(path.read_bytes())
            if data["schema"] == SCHEMA and data["indexVersion"] == version:
                groups = group_symbols(data["symbols"])
                result.update((p, spans) for p, spans in groups.items() if Path(p).suffix.lower() in SUFFIXES[language])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return result


def load_index(data_dir, version):
    if not re.fullmatch("[a-f0-9]{64}", version or ""):
        return {}
    stamps = []
    for language in SUFFIXES:
        path = index_path(Path(data_dir)/"serena", version, language)
        try:
            stat = path.stat()
        except OSError:
            continue
        stamps.append((path, language, stat.st_mtime_ns, stat.st_size))
    return _merged(version, tuple(stamps))


def complete(items, sources, symbols, budget=EXTRA_PER_SEARCH):
    """Return the same slots in the same order. Never clip or replace original evidence."""
    result = list(items)
    used = 0
    for j,c in enumerate(items[:5]):
        p,lo,hi = c['path'],c['start'],c['end']
        if p not in symbols or p not in sources:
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
