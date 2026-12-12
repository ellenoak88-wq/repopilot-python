"""Carry related implementation excerpts from the current investigation into final writing."""
import re
from pathlib import PurePosixPath

from .chunking import LANGUAGES, chunk_file
from .context_budget import packed, tokens
from .investigation import Investigation, LineProof, resolve_line_proof


MAX_EXTRA_TOKENS = 2400
MAX_DEFINITIONS = 4
_CALL = re.compile(r"\b([^\W\d]\w{2,})[ \t]*\(")
_KINDS = {
    "FunctionDef", "AsyncFunctionDef", "function_declaration", "function_definition",
    "method_declaration", "method_definition", "generator_function_declaration",
    "function_item", "variable_declarator", "local_function_statement",
}


def _definitions(inquiry: Investigation):
    """Index only delivered read_file excerpts. A name match is a lead, not proof of a call edge."""
    matches = {}
    for sid, source in inquiry.opened.items():
        path = source["path"]
        ext = PurePosixPath(path).suffix.lower()
        if ext != ".py" and (ext not in LANGUAGES or ext in {".json", ".html", ".css"}):
            continue
        visible = inquiry.visible_lines
        start = source["start"]
        if visible is not None and not visible.get(sid):
            continue
        try:
            chunks = chunk_file(path, source["text"], size=100, overlap=0)
        except (ImportError, OSError, OverflowError):
            # Missing optional grammar or parser failure must not discard the checked submission.
            continue
        for chunk in chunks:
            if chunk["kind"] not in _KINDS:
                continue
            name = chunk["scope"].rsplit(".", 1)[-1].split(" / ")[-1]
            lo = start + chunk["start"] - 1
            hi = lo + chunk["text"].rstrip().count("\n")
            if visible is not None and not all(n in visible[sid] for n in range(lo, hi + 1)):
                continue
            key = path, lo
            options = matches.setdefault(name, {})
            if key not in options or options[key]["endLine"] < hi:
                options[key] = dict(source=sid, startLine=lo, endLine=hi)
    return {name: next(iter(items.values())) for name, items in matches.items() if len(items) == 1}


def related_proofs(inquiry: Investigation, budget: int) -> list[LineProof]:
    """Follow at most two levels of names in checked quotes, without opening new files.

    Keep the original submissions intact. Only admitted ranges get source IDs, and
    the writer must still decide whether a definition supports the user's question.
    """
    remaining = min(budget, MAX_EXTRA_TOKENS)
    selected = [p for row in inquiry.findings for p in row["evidence"]]
    names = list(dict.fromkeys(name for p in selected for name in _CALL.findall(p["quote"])))
    if not names or remaining <= 0:
        return []
    definitions = _definitions(inquiry)
    extras: list[LineProof] = []
    for _ in range(2):
        following = []
        for name in names:
            candidate = definitions.pop(name, None)
            if not candidate:
                continue
            proof = resolve_line_proof(candidate, inquiry.opened, "补充原文", visible_lines=inquiry.visible_lines)
            if any(p["path"] == proof["path"] and p["startLine"] <= proof["startLine"]
                   and proof["endLine"] <= p["endLine"] for p in selected + extras):
                continue
            cost = tokens(packed(proof)) + 32
            if cost > remaining:
                continue
            remaining -= cost
            source = inquiry.cite(dict(path=proof["path"], start=proof["startLine"],
                                       end=proof["endLine"], text=proof["quote"]))
            proof["source"] = source["id"]
            extras.append(proof)
            if len(extras) == MAX_DEFINITIONS:
                return extras
            following.extend(_CALL.findall(proof["quote"]))
        names = list(dict.fromkeys(following))
    return extras
