"""Authenticate the replay evidence and call sites against the pinned GitHub tree."""
from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from eval.graphify_pair import GRAPH, WORK, tokens, write


def verify(condition, message):
    if not condition:
        raise ValueError(message)


def git_blob(content):
    data = content.encode("utf8")
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def visible_sources(arm, files):
    packet = arm["evidence"]
    verify(len(tokens(packet)) == arm["tokens"], "Incorrect evidence token count")
    # Split only on headers emitted by the formatter and validate every byte.
    matches = list(re.finditer(r"(?m)^\[S(\d+)\] ([^\n]+) L(\d+)\n", packet))
    visible = {}
    for i, match in enumerate(matches):
        index, path, start = match.groups()
        source = arm["sources"][i]
        verify(int(index) == i+1 and path == source["path"] and int(start) == source["start"], "Source ID drift")
        stop = matches[i+1].start()-2 if i+1 < len(matches) else len(packet)
        excerpt = packet[match.end():stop]
        lines = files[path].split("\n")[int(start)-1:source["end"]]
        verify("\n".join(lines).startswith(excerpt), f"Excerpt differs: {path}:{start}")
        complete = len(excerpt.split("\n")) if lines else 0
        if complete and excerpt.split("\n")[-1] != lines[complete-1]:
            complete -= 1
        visible["S"+index] = dict(path=path, start=int(start), lastCompleteLine=int(start)+complete-1)
    cited = set(re.findall(r"\[(S\d+)\]", arm["output"]["text"]))
    verify(bool(cited) and cited <= visible.keys(), "Answer cites invisible source")
    return visible


def audit():
    report = json.loads((WORK/"answers.json").read_bytes())
    snapshot = report["freeze"]["snapshot"]
    commit = snapshot["repo_sha"]
    tree = json.loads((WORK/"upstream-tree.json").read_bytes())
    verify(tree["sha"] == commit and not tree["truncated"], "Incomplete upstream tree")
    upstream = {f["path"]: f["sha"] for f in tree["tree"] if f["type"] == "blob"}
    with closing(sqlite3.connect(Path("data/repopilot.db").resolve().as_uri()+"?mode=ro", uri=True)) as db:
        files = dict(db.execute("select path, content from files where repo=?", (snapshot["repo"],)))
    for path, content in files.items():
        verify(upstream.get(path) == git_blob(content), f"Upstream blob differs: {path}")
        verify((GRAPH.parent.parent/path).read_bytes() == content.encode("utf8"), f"Graph input differs: {path}")
    graph_bytes = GRAPH.read_bytes()
    verify(hashlib.sha256(graph_bytes).hexdigest() == report["graphSha256"], "Graph changed")
    graph = json.loads(graph_bytes)
    nodes = {n["id"]: n for n in graph["nodes"]}
    calls = defaultdict(list)
    for edge in graph["edges"]:
        if edge["relation"] == "calls":
            calls[edge["source"], edge["target"]].append(edge)
    verify(report["cases"].keys() == report["freeze"]["cases"].keys(), "Incomplete replay")
    for case in report["cases"].values():
        arms = case["arms"]
        verify(arms["baseline"]["tokens"] == arms["graph"]["tokens"], "Unbalanced pair")
        for arm in arms.values():
            arm["visible"] = visible_sources(arm, files)
        graph_additions = []
        for ordinal, hit in enumerate(case["graphHits"], 6):
            sites = []
            for step in hit["route"]:
                a, b = step["a"], step["b"]
                caller, callee = (a, b) if step["direction"] == "out" else (b, a)
                edge = calls[caller, callee][0]
                path = nodes[caller]["source_file"]
                line = int(edge["source_location"][1:])
                text = files[path].split("\n")[line-1].strip()
                symbol = nodes[callee]["label"].split("(")[0].rsplit(".", 1)[-1]
                verify(bool(re.search(r"\b"+re.escape(symbol)+r"\s*\(", text)), f"Unsupported call site: {path}:{line}")
                sites.append(dict(path=path, line=line, text=text, blob=upstream[path],
                    url=f"https://github.com/{snapshot['repo']}/blob/{commit}/{path}#L{line}"))
            sid = f"S{ordinal}"
            graph_additions.append(dict(source=sid, sites=sites, visible=arms["graph"]["visible"].get(sid),
                cited=f"[{sid}]" in arms["graph"]["output"]["text"]))
        case["auditedGraphAdditions"] = graph_additions
    report["verifiedGitBlobs"] = len(files)
    destination = Path("data/evaluations/loopforge-graphify-pair.json")
    write(destination, report)
    print(destination, len(report["cases"]), len(files))


if __name__ == "__main__":
    audit()
