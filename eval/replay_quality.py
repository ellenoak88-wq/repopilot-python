"""Reproduce an editorial audit from immutable, real developer-set transcripts."""

import argparse
import hashlib
import json
from pathlib import Path
from eval.run_loopforge import write_report

CASES = [
    (
        "definition-followup-round2",
        "frozen-sufficient",
        "4160e945a5d67b1ed66fbf8b249a18a53ee0f74285f5d607e345f274fbf5aaa1",
        True,
        False,
        "机制正确，但写成了反引号中的 S1，没有给出可解析的 [S1] 引用。",
    ),
    (
        "chat-metrics",
        "live-LF-008",
        "c007fe3c2c02ed76ec65cfab8a28413466cb6962926e16147fea97e495629def",
        True,
        True,
        "S6 的范围检查与 S7 的 65536 单元测试分别支持拒绝启动和测试覆盖。",
    ),
    (
        "chat-metrics",
        "frozen-mechanism",
        "e18f57897660169d333d092d7490ada0eb7b4526a67ad0a6b4f7c81e7b2d4950",
        False,
        False,
        "锁复用依据正确，但回答写成先解锁再恢复产物。S1 的 defer 是注册调用，不是立即解锁。",
    ),
]


def audit(folder):
    rows = []
    for filename, scenario, digest, correct, supported, note in CASES:
        d = json.loads((folder / f"loopforge-dev-{filename}.json").read_bytes())
        (r,) = (x for x in d["runs"] if x["scenario"] == scenario)
        if hashlib.sha256(r["answer"].encode()).hexdigest() != digest:
            raise ValueError("历史回答已变更，请重新评阅")
        rows.append(
            dict(
                scenario=scenario,
                question=r["question"],
                answerHash=digest,
                correct=correct,
                supported=supported,
                reason=note,
                toolCalls=len(r["actions"]),
                seconds=None,
                sourceReport=filename,
            )
        )
    return dict(
        scope="3 curated historical examples, not a random benchmark or an A/B test",
        review="editorial claim-level check",
        correct=sum(r["correct"] for r in rows),
        supported=sum(r["supported"] for r in rows),
        total=len(rows),
        runs=rows,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--folder", type=Path, default=Path("data/evaluations"))
    p.add_argument("--output", required=True, type=Path)
    a = p.parse_args()
    write_report(a.output, audit(a.folder))
