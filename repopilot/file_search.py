"""File-level search over the indexed snapshot. Each query has two independent weighted lexical rankings."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from math import log1p
from pathlib import PurePosixPath
import re

from .retrieval import tokenize, search

META = re.compile(r"^\s*(?://+|#|/\*|\*|--\s)\s*(.{1,250})|^\s*[\"']?([\w.-]+)[\"']?\s*[:=]")
ENGLISH = re.compile(r"[A-Za-z0-9_./-]+")
QUOTES = re.compile(r"[`“\"]([^`”\"\n]+)[`”\"]")


class FileIndex:
    def __init__(self, files, chunks):
        self.by_file = defaultdict(list)
        for c in chunks:
            self.by_file[c["path"]].append(c)
        self.postings = defaultdict(list)
        for path, content in files.items():
            meta = set()
            for c in self.by_file[path]:
                if c.get("scope"):
                    meta.update(tokenize(c["scope"]))
            for line in content.splitlines():
                m = META.match(line)
                if m:
                    meta.update(tokenize(m[1] or m[2]))
            path_terms = set(tokenize(path))
            name_terms = set(tokenize(PurePosixPath(path).name))
            for term in meta | path_terms:
                self.postings[term].append((path, 1 + 2*(term in path_terms) + 2*(term in name_terms)))
        self.size = len(files)

    def rank(self, query):
        scores = defaultdict(float)
        for term in sorted(set(tokenize(query))):
            docs = self.postings.get(term, ())
            weight = log1p((self.size - len(docs) + .5)/(len(docs) + .5))
            for path, boost in docs:
                scores[path] += weight * boost
        return sorted(scores, key=lambda p: (-scores[p], p))

    def files(self, question, rewrite):
        anchors = ENGLISH.findall(question) + QUOTES.findall(question)
        with ThreadPoolExecutor(max_workers=2) as pool:
            ranks = pool.map(self.rank, (question, " ".join(ENGLISH.findall(rewrite) + anchors)))
            merged = defaultdict(float)
            for ranking in ranks:
                for i, path in enumerate(ranking[:100]):
                    merged[path] += 1/(20+i)
        return sorted(merged, key=lambda p: (-merged[p], p))[:10]

    def passages(self, paths, query):
        chunks = [c for p in paths for c in self.by_file[p]]
        return search(chunks, query, len(chunks))
