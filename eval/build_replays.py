"""Render the three curated public LoopForge traces, never read user chat history."""
import json
import re
from html import escape
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
CASES = [
    ('definition-followup-round2', 'frozen-sufficient', '首轮即可作答', '冻结候选实验：问题只问加锁和释放的时机，调用点已经足够，本次没有补搜。回答机制正确，但 S1 被写成普通代码文本，没有生成有效引用。'),
    ('chat-metrics', 'live-LF-008', '补搜找回证据', '首轮缺少校验和测试。补搜后，S6 给出端口上限，S7 给出 65536 的测试。'),
    ('chat-metrics', 'frozen-mechanism', '引用正确，解释仍有错', 'S6 支持同一路径复用互斥锁，但回答把登记延迟解锁写成先解锁再恢复文件。defer 在此登记，释放发生在函数返回时。'),
]

def render():
    sections, nav = [], []
    for i, (report, scenario, title, note) in enumerate(CASES, 1):
        data = json.loads((ROOT / f'data/evaluations/loopforge-dev-{report}.json').read_bytes())
        run, = (r for r in data['runs'] if r['scenario'] == scenario)
        sha = data['snapshot']['repo_sha']; assert data['snapshot']['repo'] == 'Tencent/LoopForge' and re.fullmatch('[a-f0-9]{40}', sha)
        src = {s['id']: s for s in run['sources']}; assert all(re.fullmatch('S[0-9]+', k) for k in src)
        def refs(raw):
            def inline(m):
                token=m[0]; body=escape(token[1:-1]);
                if token.startswith('`'):return f'<code>{body}</code>'
                if token.startswith('**'):return f'<strong>{escape(token[2:-2])}</strong>'
                return f'<a href="#case{i}-{body}">{escape(token)}</a>' if body in src else escape(token)
            pattern=r'`[^`\n]+`|\*\*[^*\n]+\*\*|\[S\d+\]'
            parts=[];cursor=0
            for m in re.finditer(pattern,raw):
                parts.extend((escape(raw[cursor:m.start()]),inline(m)));cursor=m.end()
            return ''.join(parts)+escape(raw[cursor:])
        evidence = []
        for key, s in src.items():
            path = s['path']; url = f'https://github.com/Tencent/LoopForge/blob/{sha}/{quote(path)}#L{s["start"]}-L{s["end"]}'
            evidence.append(f'<details id="case{i}-{key}"><summary>{key} · {escape(path)}:{s["start"]}–{s["end"]}</summary><a href="{escape(url)}">查看该提交的原文 ↗</a><pre><code>{escape(s["text"])}</code></pre></details>')
        steps = ''.join(f'<li>{escape(t["label"])} · {escape(t["detail"])}</li>' for t in run['trace'])
        nav.append(f'<a href="#case{i}">0{i}　{title}</a>'); sections.append(f'<article id="case{i}"><small>案例 0{i}　/　{title}</small><h2>{escape(run["question"])}</h2><p class="note"><b>复盘</b>　{note}</p><h3>原始回答</h3><div class="answer">{refs(run["answer"])}</div><details><summary>执行过程 · {escape(run["model"])} · {escape(scenario)}</summary><ol>{steps}</ol></details><h3>模型看到的片段 · {len(src)}</h3>{"".join(evidence)}</article>')
    return '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" href="data:,"><title>案例回放 · RepoPilot</title><link rel="stylesheet" href="replays.css"></head><body><main><a href="/">← 返回 RepoPilot</a><header><small>RepoPilot / 案例回放</small><h1>从问题到源码证据</h1><p>Tencent/LoopForge 的三次历史运行。无需密钥，不会发送新请求给模型。</p></header><nav aria-label="选择案例">' + ''.join(nav) + '</nav>' + ''.join(sections) + '<footer><p>源码摘自 Tencent/LoopForge · <a href="loopforge-license.txt">原仓库许可证与第三方声明</a></p></footer></main></body></html>\n'

if __name__ == '__main__':
    (ROOT/'public/replays.html').write_text(render(), encoding='utf8')
