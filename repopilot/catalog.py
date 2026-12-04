"""Extract a named Markdown column or a heading-scoped list from a pinned file."""
import re
from collections import Counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .investigation import Investigation, ReviewedFact

HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
BULLET = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+(.+)$")


def cells(line):
    return [v.strip() for v in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def identifier(cell):
    cell = cell.strip()
    link = re.fullmatch(r"\[([^\]]+)\]\([^)]+\)", cell)
    if link:
        cell = link[1]
    cell = cell.strip("\x60").strip()
    return cell if re.fullmatch(r"[\w@./:+-]+(?: [\w@./:+-]+){0,6}",cell) else None


def extract(lines, column, heading=""):
    """Return original (section, line number, name) rows plus unparsed row count."""
    stack = []
    rows = []
    skipped = sections = 0
    index = None
    fence = ""
    for i, raw in enumerate(lines):
        line = raw.strip()
        mark = re.match(r"^(\x60{3,}|~{3,})", line)
        if fence:
            if re.fullmatch(re.escape(fence[0])+"{"+str(len(fence))+",}",line):
                fence = ""
            continue
        if mark:
            fence = mark[1]
            index = None
            continue
        title = HEADING.match(raw)
        if title:
            level, name = len(title[1]), title[2]
            stack = [(n,s) for n,s in stack if n<level] + [(level,name)]
            sections += int(name == heading)
            index = None
            continue
        if heading and heading not in [s for _,s in stack]:
            continue
        if column:
            if "|" not in line:
                index = None
                continue
            values = cells(line)
            if i+1<len(lines) and all(re.fullmatch(r":?-{3,}:?",v) for v in cells(lines[i+1])):
                matching = [j for j,v in enumerate(values) if v.casefold()==column.casefold()]
                index = matching[0] if len(matching)==1 else None
                continue
            if index is None or all(re.fullmatch(r":?-{3,}:?",v) for v in values):
                continue
            value = identifier(values[index]) if index<len(values) else None
        else:
            bullet = BULLET.match(line)
            if not bullet:
                continue
            first = re.split(r"\s+[—–-]\s+|[：:]\s+",bullet[1],maxsplit=1)[0]
            value = identifier(first)
        if value:
            rows.append((stack[-1][1] if stack else "",i+1,value))
        else:
            skipped += 1
    if heading and sections != 1:
        raise ValueError("Choose a unique Markdown section heading")
    return rows, skipped


def simple_column(fact):
    # Narrow fallback for old tool transcripts. Qualified requests use ordinary fact review.
    match = re.fullmatch(r"(?:具体|请|全部|所有|列出|列举|分别|是|有|含|哪[些几]?|\s|\d+|项|个)*(技能|插件|命令|斜杠命令)(?:的?名称|有哪些|分别是什么|是什么)?[？?。]?",fact.strip())
    if match:
        return {"技能":"Skill","插件":"Plugin","命令":"Command","斜杠命令":"Command"}[match[1]]
    return None


def collect(inquiry: "Investigation", fact: int, path: str, column: str, heading: str = "",
            expected: int | None = None) -> "ReviewedFact | None":
    if not column and not heading:
        raise ValueError("A list requires a named section")
    sources = [s for s in inquiry.opened.values() if s["path"]==path]
    if not sources or not path.lower().endswith((".md",".markdown",".mdx")):
        raise ValueError("Read the Markdown catalog first")
    if inquiry.captured_reads_only:
        captured = [""] * max(s["end"] for s in sources)
        for source in sources:
            for n,line in enumerate(source["text"].split("\n"), source["start"]-1):
                if n < len(captured):
                    captured[n] = line
        lines = captured
    elif path in inquiry.files:
        lines = inquiry.files[path].split("\n")
    else:
        return None
    rows, skipped = extract(lines,column,heading)
    if not rows:
        return None
    names = Counter()
    output = []
    proofs = {}
    missing = []
    for section,number,name in rows:
        if not any(s["start"]<=number<=s["end"] for s in sources):
            missing.append(number)
    # Re-open only uncovered rows, in bounded read_file-sized windows.
    supplementary = 0
    while missing and not inquiry.captured_reads_only and supplementary < 32:
        start = missing[0]
        end = min(start+39,len(lines))
        while end>start and len("\n".join(lines[start-1:end]))>9000:
            end -= 1
        text = "\n".join(lines[start-1:end])
        if len(text)>9000:
            break
        source = inquiry.cite(dict(path=path,start=start,end=end,text=text))
        sources.append(source)
        inquiry.opened[source["id"]] = source
        supplementary += 1
        inquiry.record("阅读文件",f"补读清单 {path} L{start}–{end}",fact=fact,sourceIds=[source["id"]])
        if inquiry.on_catalog_read:
            inquiry.on_catalog_read(source)
        missing = [n for n in missing if n>end]
    last = None
    for section,number,name in rows:
        s = next((s for s in sources if s["start"]<=number<=s["end"]),None)
        if not s:
            continue
        # Bind to the exact line inside the cited excerpt, including on historical replay.
        original = s["text"].split("\n")
        offset = number-s["start"]
        if offset>=len(original) or original[offset]!=lines[number-1]:
            skipped += 1
            continue
        names[name] += 1
        if names[name]>1:
            continue
        sid = s["id"]
        proofs[sid] = {"source":sid,"path":path,"quote":original[offset]}
        key = (section,sid)
        if last!=key:
            output.append([section,sid,number,number,[]])
        output[-1][3] = number
        output[-1][4].append(name)
        last = key
    if not names:
        return None
    report = [f"从所选清单核实 {len(names)} 个不同名称。"]
    for title,sid,start,end,items in output:
        # Keep repository headings as inert inline code; names were validated above.
        title = re.sub(r"[\x60\[\]\r\n]","",title)
        prefix = f"\x60{title}\x60 · " if title else ""
        report.append(prefix+"、".join(f"\x60{n}\x60" for n in items)+f" [L{start}–{end}] [{sid}]")
    if inquiry.captured_reads_only:
        report.append("核对范围为历史已读取的原文行。")
    if expected and expected!=len(names):
        report.append(f"题目预期 {expected} 项，与核实数量相差 {abs(expected-len(names))} 项。")
    if skipped or missing:
        report.append(f"仍有 {skipped+len(missing)} 行未核实。")
    duplicates = sum(n-1 for n in names.values())
    if duplicates:
        report.append(f"原文另有 {duplicates} 次重复出现。")
    inquiry.record("核对结构化清单", f"{len(names)} 个不同名称",fact=fact,sourceIds=list(proofs),
                   unique=len(names),duplicates=duplicates,unverified=skipped+len(missing))
    return {"fact":fact,"finding":"\n\n".join(report),"evidence":list(proofs.values()),"catalog":True}

