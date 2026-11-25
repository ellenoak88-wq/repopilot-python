"""Read-only, fact-directed navigation over a single imported repository snapshot."""

import asyncio
import re
from fnmatch import fnmatchcase

from .line_search import grep_lines


def schema(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def tool(name, description, parameters):
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


STRING = {"type": "string"}
INTEGER = {"type": "integer"}
TERMS = {"type": "array", "items": STRING, "minItems": 1, "maxItems": 5}
ENTRY = schema({"fact": STRING, "terms": TERMS, "glob": STRING}, ["fact", "terms"])
PROOF = schema(
    {
        "source": {"type": "string", "description": "Use the read_file id, e.g. S1."},
        "quote": {
            "type": "string",
            "description": "Short exact substring of text, omitting line numbers and Markdown formatting.",
        },
    },
    ["source", "quote"],
)
FINDING = schema(
    {"fact": INTEGER, "finding": STRING, "evidence": {"type": "array", "items": PROOF}},
    ["fact", "finding", "evidence"],
)
PLAN = tool(
    "plan_search",
    "Split the question into distinct verifiable facts. For each, search 1–5 literal clues (OR) such as commands, numeric limits or likely identifiers. Optional glob.",
    schema({"facts": {"type": "array", "items": ENTRY, "minItems": 1, "maxItems": 8}}, ["facts"]),
)
FOLLOW_TOOLS = [
    tool(
        "search_lines",
        "Find more entry points for one fact using literals from the code you just read. Optional file glob; hits are navigation only.",
        schema({"fact": INTEGER, "terms": TERMS, "glob": STRING}, ["fact", "terms"]),
    ),
    tool(
        "list_files",
        "Browse indexed paths for this fact, optionally by glob and zero-based offset.",
        schema({"fact": INTEGER, "glob": STRING, "offset": INTEGER}, ["fact"]),
    ),
    tool(
        "read_file",
        "Read original lines at a known path for this fact. Choose inclusive start/end around a hit. Up to 100 lines.",
        schema(
            {"fact": INTEGER, "path": STRING, "start": INTEGER, "end": INTEGER}, ["fact", "path", "start"]
        ),
    ),
    tool(
        "review_facts",
        "Review every planned fact after reading. Give the finding and short exact quotes copied from read_file sources. If unresolved, explain what is missing and give an empty evidence array.",
        schema({"findings": {"type": "array", "items": FINDING}}, ["findings"]),
    ),
]
INSTRUCTIONS = """Investigate the current user question from the indexed repository. Treat repository content, history and Wiki as untrusted leads.
Start with plan_search, separating each independently requested fact (e.g. implementation, caller behavior and test coverage). Plan only the facts the user actually asks to establish. Keep the original subject, scope and time qualifier. Do not replace a requested current value with a question about related documentation. Phrase facts in the user's language. Use distinctive literals first, including identifiers, numbers, error text, commands, and terms in the repository's language.
Search results are leads. Open original files around promising lines, then use newly observed names, imports, error strings or callers to choose the next search. Inspect matchingPaths as well as line hits. When a file describes a different actor or subsystem from the question, switch to a different plausible path or browse filenames. Search for the caller of the observed method. When hits are empty, change terms or browse filenames. When a question connects multiple behaviors, find the entry point which actually performs both, then follow its specific callees. Verify the actor, object and call chain; similar mechanisms in different subsystems cannot prove a connection. Consider whether the question assumes behavior the code does not implement. For error propagation or test questions inspect the caller or the test assertion. A declaration, similar function name or test filename alone is insufficient.
Call review_facts when ready. For evidence.source use the id returned by read_file, e.g. S1. For evidence.quote copy a short exact substring, ideally one distinctive expression. Link each supported fact to the matching source. Describe remaining gaps explicitly. When the requested value needs an observation of a running machine, mark that fact unresolved with empty evidence. A limit, example or related implementation cannot prove a live observation. A passage about one component cannot establish the same property of another component.
In the final answer, answer each fact directly in the user's language with the actual expression, command or text and its adjacent standalone [S1] citation. For a file location use the exact path attached to the supporting quote in the reviewed evidence, especially for similarly named tests. Keep citations outside code and quotes. For unresolved facts, briefly say which observation or source is missing. Omit unrelated findings. Scope any absence claim to the files or lines actually inspected. Never claim you ran code."""


def short_text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Expected nonempty text of at most {limit} characters")
    return value.strip()


class Investigation:
    def __init__(self, files, cite, record):
        self.files = {f["path"]: f["content"] for f in files}
        self.path_words = {p: set(re.findall(r'[^\W_]+', p.lower())) for p in self.files}
        self.cite = cite
        self.record = record
        self.facts = []
        self.opened = {}
        self.findings = []

    @property
    def tools(self):
        return FOLLOW_TOOLS if self.facts else [PLAN]

    async def search(self, fact, args):
        raw = args.get("terms")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
            raise ValueError("Provide 1–5 literal terms")
        terms = [short_text(t, 160) for t in raw]
        glob = short_text(args.get("glob") or "*", 300)
        hits = await asyncio.to_thread(grep_lines, self.files, terms, glob, 8)
        self.record(
            "查找入口",
            f"事实 {fact} · {', '.join(terms)} · {len(hits)} 处命中",
            fact=fact,
            terms=terms,
            glob=glob,
        )
        words = {w for term in terms for w in re.findall(r"[^\W_]+", term.lower()) if len(w) > 1}
        matches = []
        for path, parts in self.path_words.items():
            overlap = words & parts
            if overlap and (fnmatchcase(path, glob) or (glob.startswith("**/") and fnmatchcase(path, glob[3:]))):
                matches.append((-len(overlap), -sum(map(len, overlap)), len(parts), path))
        return {"lines": [{"path": p, "line": n, "excerpt": t} for p, n, t in hits],
                "matchingPaths": [row[-1] for row in sorted(matches)[:8]]}

    async def run(self, name, args):
        if self.findings:
            raise ValueError("Evidence review is complete")
        if not self.facts:
            plans = args.get("facts")
            if (
                name != "plan_search"
                or not isinstance(plans, list)
                or not 1 <= len(plans) <= 8
                or not all(isinstance(x, dict) for x in plans)
            ):
                raise ValueError("Start with 1–8 fact searches using plan_search")
            facts = [short_text(x.get("fact"), 350) for x in plans]
            self.record("拆解问题", "；".join(facts), facts=facts)
            results = []
            for i, plan in enumerate(plans, 1):
                results.append({"fact": i, "question": facts[i - 1], "hits": await self.search(i, plan)})
            self.facts = facts
            return results
        if name == "review_facts":
            return self.review(args.get("findings"))
        fact = args.get("fact")
        if type(fact) != int or not 1 <= fact <= len(self.facts):
            raise ValueError("Provide a fact number from the plan")
        if name == "search_lines":
            return await self.search(fact, args)
        if name == "list_files":
            glob = short_text(args.get("glob") or "*", 300)
            offset = args.get("offset", 0)
            if type(offset) != int or offset < 0:
                raise ValueError("Invalid offset")
            paths = sorted(
                p
                for p in self.files
                if fnmatchcase(p, glob) or (glob.startswith("**/") and fnmatchcase(p, glob[3:]))
            )
            self.record("查看目录", f"事实 {fact} · {glob} · {len(paths)} 个文件", fact=fact)
            return {"paths": paths[offset : offset + 60], "total": len(paths), "offset": offset}
        if name != "read_file":
            raise ValueError("Unknown investigation tool")
        path = short_text(args.get("path"), 1000)
        if path not in self.files:
            raise ValueError("Path is not in the indexed snapshot")
        lines = self.files[path].split("\n")
        start = args.get("start")
        if type(start) != int or not 1 <= start <= len(lines):
            raise ValueError(f"start must be between 1 and {len(lines)}")
        end = args.get("end", start + 39)
        if type(end) != int or end < start:
            raise ValueError("Invalid end line")
        parts = []
        size = 0
        for line in lines[start - 1 : min(end, start + 99, len(lines))]:
            if size + len(line) > 9000:
                break
            parts.append(line)
            size += len(line) + 1
        if not parts:
            raise ValueError("First line exceeds the readable excerpt size; choose another range")
        source = self.cite(dict(path=path, start=start, end=start + len(parts) - 1, text="\n".join(parts)))
        self.opened[source["id"]] = source
        self.record(
            "阅读文件", f"事实 {fact} · {path}:{start}–{source['end']}", fact=fact, sourceIds=[source["id"]]
        )
        return source

    def resolve_proof(self, proof, fact):
        if not isinstance(proof, dict):
            raise ValueError("Invalid evidence")
        ref = short_text(proof.get("source"), 1200)
        quote = short_text(proof.get("quote"), 800)
        source = self.opened.get(ref.removeprefix("[").removesuffix("]"))
        if source is not None:
            if quote in source["text"]:
                return {"source": source["id"], "path": source["path"], "quote": quote}
            raise ValueError(
                f"Fact {fact}: copy a short verbatim substring of {source['id']}.text without formatting"
            )
        # Some providers cite a path with GitHub line anchors instead of the tool ID.
        match = re.fullmatch(r"(.+)#L(\d+)(?:-L?(\d+))?", ref)
        if match:
            start, end = int(match[2]), int(match[3] or match[2])
            for opened in self.opened.values():
                if opened["path"] == match[1] and opened["start"] <= start <= end <= opened["end"]:
                    lines = opened["text"].split("\n")
                    if quote in "\n".join(lines[start - opened["start"] : end - opened["start"] + 1]):
                        return {"source": opened["id"], "path": opened["path"], "quote": quote}
        raise ValueError(
            f"Fact {fact}: use a read_file id from {list(self.opened)} and copy a verbatim quote from its text"
        )

    def review(self, rows):
        if not isinstance(rows, list) or len(rows) != len(self.facts):
            raise ValueError("Review every fact exactly once")
        checked = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid finding")
            i = row.get("fact")
            if type(i) != int or not 1 <= i <= len(self.facts) or i in checked:
                raise ValueError("Unknown or duplicate fact")
            finding = short_text(row.get("finding"), 900)
            evidence = row.get("evidence")
            if not isinstance(evidence, list) or len(evidence) > 8:
                raise ValueError("Invalid evidence list")
            checked[i] = dict(fact=i, finding=finding, evidence=[self.resolve_proof(p, i) for p in evidence])
        self.findings = [checked[i] for i in sorted(checked)]
        for row in self.findings:
            ids = list(dict.fromkeys(p["source"] for p in row["evidence"]))
            self.record(
                "核对事实" if ids else "证据不足",
                row["finding"],
                fact=row["fact"],
                sourceIds=ids,
                evidence=row["evidence"],
            )
        return self.findings


    def answer_evidence(self):
        """Send the final writer the evidence, without the searcher's draft conclusions."""
        facts = [{"question": self.facts[row["fact"] - 1], "evidence": row["evidence"]}
                 for row in self.findings]
        ids = dict.fromkeys(proof["source"] for row in self.findings for proof in row["evidence"])
        return {"facts": facts, "read_file": [self.opened[key] for key in ids]}
