"""Locate source lines inside a selected passage and expand a syntactic block."""
from pathlib import PurePosixPath
import re
from .retrieval import tokenize

TARGET = re.compile(r"^([^\s#:=]+)\s*:(?!=)")
KEY = re.compile(r"^(\s*)[\"']?[\w.-]+[\"']?\s*[:=]")
SHELL = re.compile(r"\b(?:if|case|for|while)\b|[\\{]\s*$")


def focus(c, question, query, files, symbols):
    path = c["path"]
    lines = files[path].split("\n")
    lo, hi = c["start"]-1, c["end"]
    named = set(re.findall(r"[A-Za-z_][\w]*", question + " " + query))
    for start, end, name in symbols.get(path, ()):
        if name in named and start <= hi and end > lo:
            return {**c, "start":start, "end":end, "text":"\n".join(lines[start-1:end])}
    terms = set(tokenize(question + " " + query))
    score = lambda line: len(terms.intersection(tokenize(line)))
    at = max(range(lo, hi), key=lambda i: score(lines[i]))
    name = PurePosixPath(path).name.lower()
    left, right = max(lo, at-3), min(hi, at+9)
    if name in ("makefile", "gnumakefile") or name.endswith(".mk"):
        targets = [i for i in range(lo,hi) if TARGET.match(lines[i])]
        if targets:
            left = max(targets, key=lambda i: (bool(set(tokenize(TARGET.findall(lines[i])[0])) & set(tokenize(question))), score(lines[i]), -abs(i-at)))
            right = next((i for i in range(left+1,len(lines)) if TARGET.match(lines[i])), len(lines))
    elif name.endswith((".yaml",".yml",".toml",".ini",".json")):
        keys = [i for i in range(lo,at+1) if KEY.match(lines[i])]
        if keys:
            left = keys[-1]
            indent = len(lines[left])-len(lines[left].lstrip())
            right = next((i for i in range(left+1,len(lines)) if lines[i].strip() and len(lines[i])-len(lines[i].lstrip())<=indent),len(lines))
    elif name.endswith((".sh",".bash")):
        left = next((i for i in range(at, max(-1,at-12),-1) if SHELL.search(lines[i])),left)
        right = next((i+1 for i in range(at,min(len(lines),at+24)) if lines[i].strip() in ("fi","esac","done","}")), right)
    return {**c,"start":left+1,"end":right,"text":"\n".join(lines[left:right])}
