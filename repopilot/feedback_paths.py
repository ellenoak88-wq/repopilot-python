"""Find candidate evidence paths in an authorized, version-checked repository snapshot."""
import re


def mentioned(name, text):
    return re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w/-])", text, re.ASCII | re.I)


def locate(files, clue, question):
    paths = [f["path"] for f in files]
    text = clue.replace("\\", "/").removeprefix("./")
    def names(value):
        matches = set()
        for path in paths:
            parts = path.split("/")
            # A basename may be shared by several modules. Keep all matching paths.
            if any(mentioned("/".join(parts[i:]), value) for i in range(len(parts))):
                matches.add(path)
        return matches

    matches = names(text)
    reason = "反馈中提到的文件"
    if not matches:
        words = re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,100}", text)
        symbols = {w for w in words if "_" in w or any(c.isupper() for c in w) or
                   re.search(r"\b"+re.escape(w)+r"\s*\(", text,re.ASCII) or text.strip("` ")==w}
        if symbols:
            token = "(?:" + "|".join(map(re.escape, sorted(symbols)[:32])) + ")"
            declaration = re.compile(r"^\s*(?:(?:export\s+(?:default\s+)?)?(?:async\s+)?"
                r"(?:class|def|function|type|func(?:\s*\([^)]*\))?|const|let|var)\s+" + token +
                r"\b|" + token + r"\s*(?::[^=\n]+)?=(?!=))", re.M | re.ASCII)
            matches = {f["path"] for f in files if declaration.search(f["content"])}
            reason = "反馈中点名的符号声明"
    confirmed = len(matches) == 1
    if not matches:
        matches = names(question)
        reason = "原问题提到的文件，请确认预期来源"
    if not matches:
        hints = {"配置":("config","settings"),"登录":("login","auth"),"超时":("timeout","settings","config"),
                 "索引":("index",),"路由":("route","router"),"检索":("search","retrieval")}
        words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,80}",text+" "+question)}
        for key, terms in hints.items():
            if key in text+question:
                words.update(terms)
        scores = {p:len(words & set(re.findall(r"[a-z0-9]+",p.lower()))) for p in paths}
        highest = max(scores.values(),default=0)
        matches = {p for p,score in scores.items() if score and score==highest}
        reason = "问题与文件名相关，请确认预期来源"
    return {"candidates":sorted(matches)[:12],"total":len(matches),"unique":confirmed,"reason":reason}
