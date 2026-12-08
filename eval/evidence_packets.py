"""Shared evidence packet formatting and budget checks for offline comparisons."""
from pathlib import Path
from typing import Any

from eval.graphify_pair import preview, tokens

ROOT = Path("data/evaluations")
SOURCE = ROOT/"dynamic-source-controlled.json"


def packet(items):
    """Format numbered sources in their supplied order."""
    return "\n\n".join(f"[S{i}] {c['path']} L{c['start']}-L{c['end']}\n{c['text']}" for i,c in enumerate(items,1))


def fit(initial, extra, cap, budget):
    """Append up to eight excerpts while keeping the packet within its token budget."""
    items = list(initial)
    for c in extra[:8]:
        candidate: dict[str, Any] = dict(preview(c, cap))
        while candidate["end"] >= candidate["start"] and len(tokens(packet([*items,candidate]))) > budget:
            candidate = {**candidate,"text":candidate["text"].rsplit("\n",1)[0],"end":candidate["end"]-1}
        if candidate["end"] >= candidate["start"] and candidate["text"].strip():
            items.append(candidate)
    return items


def overlaps(item, others):
    """Check whether any same-file excerpt covers 80% of the shorter span."""
    for other in others:
        if item["path"] == other["path"]:
            width = min(item["end"], other["end"]) - max(item["start"], other["start"]) + 1
            if width >= .8 * min(item["end"]-item["start"]+1, other["end"]-other["start"]+1):
                return True
    return False
