"""Read-only, reproducible measurements on one frozen RepoPilot object."""
import re
from collections import Counter

from .feedback_paths import locate

CATALOG_SHA = "669430057aa9c3c9715242bf611b8c9df4a05364"
TABLE_NAME = re.compile(r"^\s*\|\s*\x60([a-z0-9_-]+)\x60\s*\|", re.M)
TOKEN = re.compile(r"(?<![A-Za-z0-9_/-])/?[A-Za-z][A-Za-z0-9_-]*(?![A-Za-z0-9_/-])")


def catalog_gold(repo, question, files):
    if (repo.get("id", "").lower() != "elementalsouls/claude-bughunter"
            or repo.get("sha") != CATALOG_SHA or not all(term in question for term in ("85", "技能", "16", "命令"))):
        return None
    catalog = next((f["content"] for f in files if f["path"] == "docs/skills.md"), "")
    skills = set(TABLE_NAME.findall("\n".join(catalog.splitlines()[12:121])))
    commands = {"/" + f["path"][9:-3] for f in files if re.fullmatch(r"commands/[^/]+\.md", f["path"])}
    if len(skills) == 85 and len(commands) == 16:
        return {"技能": skills, "命令": commands}
    return None


def score_catalog(gold, text):
    """Exclude adjacent citation excerpts and qualifiers from the enumeration itself."""
    # Exclude separate source quotations. Inline list items can themselves carry citations.
    prose = re.sub(r"(?m)^[ \t]*(\x60+)(?=\S)([^\n]*?)\1[ \t]*\n?[ \t]*\[S\d+\][ \t]*$", "", text)
    prose = re.sub(r"(?ms)^[ \t]*(\x60{3,})[ \t]*\n.*?^\1[ \t]*\n?\[S\d+\]", "", prose)
    parts = re.split(r"(?im)^\s*(?:\*\*|#{1,5}\s+)([^\n*]*(?:技能|斜杠命令|skills|slash commands)[^\n*]*)\*{0,2}\s*$", prose)
    groups = {"技能":[], "命令":[]}
    for heading, block in zip(parts[1::2], parts[2::2]):
        label = "命令" if re.search("命令|commands", heading, re.I) else "技能"
        groups[label].append(block)
    skills_text = "\n".join(groups["技能"]) or prose
    commands_text = ("\n".join(groups["命令"]) or prose).split("注意：")[0]
    result = {}
    for label, block in (("技能", skills_text), ("命令", commands_text)):
        expected = gold[label]
        tokens = TOKEN.findall(block)
        # Mark explicit code/list identifiers as candidate extras. Ordinary English prose is not a list.
        explicit = set(re.findall(r"\x60([a-zA-Z][\w-]*)\x60", block)) if label == "技能" else set()
        if label == "技能":
            for field in re.split(r"[、,，;；\n]",block):
                bare = field.strip().lstrip("-* ").strip("\x60 .。")
                if re.fullmatch(r"[A-Za-z][\w-]*",bare):
                    explicit.add(bare)
        candidates = [s for s in tokens if s.startswith("/")] if label == "命令" else [
            s for s in tokens if s in expected or s in explicit or ("-" in s and not s.startswith("/"))]
        counts = Counter(candidates)
        seen = set(counts)
        result[label] = {"expected": len(expected), "found": len(expected & seen),
                         "missing": sorted(expected - seen), "extra": sorted(seen - expected),
                         "duplicates": sorted(s for s, n in counts.items() if n > 1)}
    return result


def check(repo, obj, files, spec):
    """Compare captured evidence, including each checklist excerpt, with its repository snapshot."""
    question = obj.get("question", "")
    trace = obj.get("trace", [])
    sources = obj.get("sources", [])
    facts = obj.get("evidenceSnapshot") or {}
    report = {"historical": "unknown", "stage": "待定位", "evidence": [],
              "originalRelease": obj.get("appRelease"), "sha": repo.get("sha")}
    gold = catalog_gold(repo, question, files)
    if gold:
        ids = {sid for t in trace if t.get("label") == "阅读文件" for sid in t.get("sourceIds", [])}
        reads = [s for s in sources if s["id"] in ids and s["path"] == "docs/skills.md"]
        names = {n for s in reads for n in TABLE_NAME.findall(s["text"])}
        coverage = len(gold["技能"] & names)
        scores = score_catalog(gold, obj.get("answer", ""))
        missing = any(s["missing"] or s["extra"] for s in scores.values())
        planned = next((t.get("facts", []) for t in trace if t.get("label") == "拆解问题"), [])
        failed = {t.get("fact") for t in trace if t.get("label") == "复核证据不足"}
        verified_gap = any(i in failed and "技能" in fact for i, fact in enumerate(planned, 1))
        report.update(historical="confirmed" if missing else "not_confirmed", scores=scores, readSkills=coverage,
                      stage="独立核验" if missing and coverage == 85 and verified_gap else "待定位",
                      evidence=[f"{s['id']} · {s['path']} L{s['start']}–{s['end']}" for s in reads] +
                      [f"已读片段合计覆盖 {coverage}/85 个技能名。", "按原回答中的名称逐项比对固定版本清单。"])
        return report
    clue = spec.get("expected") or spec.get("description", "")
    target = locate(files, clue[:4000], question) if files else {}
    if obj.get("kind") == "checklist":
        docs = {f["path"]: f["content"] for f in files}
        if not files:
            report["evidence"].append("原清单对应的仓库版本不可用。")
            return report
        complete = bool(obj.get("tasks"))
        for task in obj.get("tasks", []):
            for src in task.get("sources") or [task.get("source") or {}]:
                lines = docs.get(src.get("path"), "").splitlines()
                if (src.get("text") and isinstance(src.get("start"), int) and isinstance(src.get("end"), int)
                        and 1 <= src["start"] <= src["end"] <= len(lines)):
                    actual = "\n".join(lines[src["start"]-1:src["end"]])
                    expected = actual[:len(src["text"])] if src.get("truncated") else actual
                    if src["text"].strip() != expected.strip():
                        report.update(historical="confirmed", stage="清单来源")
                        report["evidence"].append(f"{task['title']} · {src.get('path')} L{src['start']}–{src['end']} 的原文与清单摘录不同。")
                else:
                    complete = False
        report["verifiedSources"] = complete and not report["evidence"]
        if not report["evidence"]:
            report["evidence"].append("已核对清单引用的原文。判断语义错误或遗漏还需要具体预期。" if complete else "缺少可核对的清单原文。")
        if target.get("unique") and any(word in clue for word in ("遗漏","漏掉","未提及","缺少","缺失")):
            path = target["candidates"][0]
            hit = any(any(s.get("path") == path for s in (t.get("sources") or [t.get("source", {})])) or path in t.get("description","") for t in obj.get("tasks",[]))
            report.update(historical="not_confirmed" if hit else "confirmed",stage="清单文件覆盖",expected=path,
                          evidence=[f"用户指出应覆盖 {path}，固定版本存在该文件，选定清单中{'已' if hit else '未'}出现。"])
        return report
    quote = spec.get("sentence", "")
    pairs = re.findall(r"\x60+([^\x60]+?)\x60+\s*\[(S\d+)\]", obj.get("answer", ""))
    if not quote and len(pairs) == 1 and any(word in clue for word in ("引文","逐字","引用有误","引用错误")):
        quote = pairs[0][0]
    if quote:
        for literal, sid in pairs:
            src = next((s for s in sources if s["id"] == sid), None)
            if src and literal.strip() == quote.strip():
                hit = literal in src["text"]
                report.update(historical="not_confirmed" if hit else "confirmed", stage="回答引用",
                              evidence=[f"{sid} · {src['path']} L{src['start']}–{src['end']}，逐字核对{'一致' if hit else '不一致'}。"])
                return report
    if target.get("unique") and isinstance(facts.get("retrieved"), list) and (spec.get("category") == "retrieval" or any(word in clue for word in ("没找到","漏召回","检索遗漏","未检索到"))):
        path = target["candidates"][0]
        hits = [r for r in facts["retrieved"] if r.get("path") == path]
        report.update(historical="not_confirmed" if hits else "confirmed", stage="检索召回",
                      expected=path, evidence=[f"固定版本存在 {path}，当时记录中命中 {len(hits)} 次。"])
    else:
        report["evidence"].append("现有材料不足以判定所报告的问题。")
        if target.get("candidates"):
            report["evidence"].append("待核对文件：" + "、".join(target["candidates"]))
    return report
