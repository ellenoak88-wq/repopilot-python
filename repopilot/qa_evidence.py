"""Maintain turn-local source numbers for complete, visible lines of a frozen repository."""

import re
from urllib.parse import quote


CITATION = re.compile(r"\[S(\d+)(?::L?(\d+)(?:-L?(\d+))?)?\]")


class Evidence:
    """Register snapshot reads separately from candidates; publish selected ranges only after validation."""

    def __init__(self, repo):
        self.repo = repo
        self.sources = {}
        self.by_range = {}
        self.visible = {}
        self.read_sources = {}

    def register(self, item):
        """Assign a stable turn-local ID to an exact snapshot range and build its source link."""
        key = (item["path"], item["start"], item["end"])
        if key not in self.by_range:
            sid = f"S{len(self.sources) + 1}"
            path, start, end = key
            url = self.repo.get("url")
            self.sources[sid] = {
                **{k: item[k] for k in ("path", "start", "end", "text")},
                "id": sid,
                "url": f"{url}/blob/{self.repo['sha']}/{quote(path, safe='/')}#L{start}-L{end}"
                if url
                else None,
            }
            self.by_range[key] = sid
        return self.sources[self.by_range[key]]

    def mark(self, sid, start, end):
        """Record the inclusive lines actually supplied to a model request."""
        self.visible.setdefault(sid, set()).update(range(start, end + 1))

    def validate(self, draft, kind="repository", headings=()):
        """Validate all anchors atomically, then map optional narrower ranges to clickable source IDs."""
        if not isinstance(draft, str) or not draft.strip():
            raise ValueError("请提交非空的回答正文")
        matches = list(CITATION.finditer(draft))
        if re.search(r"\[S\d", CITATION.sub("", draft)):
            raise ValueError("引用格式应为 [S1] 或 [S1:3-7]")
        if not matches and kind == "repository":
            raise ValueError("仓库结论缺少已读原文引用。请读取文件后在对应说法旁标注来源。")
        if kind not in ("repository", "conversation", "insufficient"):
            raise ValueError("回答类型无效")
        if headings:
            actual = [m[1].strip().strip("*") for m in re.finditer(r"^#{1,6}\s+(.+)$", draft, re.M)]
            required = [h for h in actual if h in headings]
            if required != list(headings):
                raise ValueError("按用户指定顺序保留 Markdown 章节：" + "、".join(headings))
        ranges = []
        for m in matches:
            sid = "S" + m[1]
            source = self.sources.get(sid)
            if source is None:
                raise ValueError(f"{sid} 未读。请使用本轮已读编号或补读原文。")
            start = int(m[2]) if m[2] else source["start"]
            end = int(m[3] or start) if m[2] else source["end"]
            if not source["start"] <= start <= end <= source["end"] or not all(
                n in self.visible.get(sid, ()) for n in range(start, end + 1)
            ):
                raise ValueError(f"{sid} 引用范围未全部展示。请按文件绝对行号补读或缩小范围。")
            lines = source["text"].split("\n")
            text = "\n".join(lines[start - source["start"] : end - source["start"] + 1])
            if not text.strip():
                raise ValueError(f"{sid} 引用范围为空白")
            ranges.append(dict(path=source["path"], start=start, end=end, text=text))
        ids = [self.register(item)["id"] for item in ranges]
        for sid, match in zip(ids, matches):
            self.read_sources[sid] = "S" + match[1]
        numbers = iter(ids)
        return CITATION.sub(lambda _: "[" + next(numbers) + "]", draft.strip()), list(dict.fromkeys(ids))

    def reuse(self, previous, files, char_limit):
        """Rebind prior citations only after checking scope upstream, snapshot identity and exact content."""
        if not previous or (previous.get("repoSha"), previous.get("indexVersion")) != (
            self.repo["sha"],
            self.repo.get("indexVersion"),
        ):
            return []
        rows = []
        for item in previous.get("sources", []):
            path = item.get("path")
            start, end = item.get("start"), item.get("end")
            if path not in files or type(start) != int or type(end) != int or not 1 <= start <= end:
                continue
            lines = files[path].split("\n")
            if end > len(lines):
                continue
            text = "\n".join(lines[start - 1 : end])
            if not text.strip() or text != item.get("text") or len(text) + len(path) + 80 > char_limit:
                continue
            char_limit -= len(text) + len(path) + 80
            rows.append({**self.register(item), "previousId": item.get("id")})
        return rows
