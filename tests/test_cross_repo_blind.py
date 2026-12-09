"""Check that cross-repository grading keeps the two arms and their histories independent."""

import csv
import json

import pytest

from eval.cross_repo import bench


@pytest.mark.asyncio
async def test_blind_replay_and_score(tmp_path, monkeypatch):
    from repopilot import agent, models

    questions = bench.load("questions.json")
    by_id = {q["id"]: q for q in questions}
    by_prompt = {(q["repo"], q["question"]): q for q in questions}
    monkeypatch.setattr(bench, "snapshot", lambda *_: {"README.md": "fixture"})
    monkeypatch.setattr(models, "select_model", lambda name, _: dict(model=name, base="local", key="fixture"))

    async def answer(*, repo, question, config, history, **kwargs):
        q = by_prompt[repo["id"], question]
        if q["parent"]:
            assert [h["question"] for h in history] == [by_id[q["parent"]]["question"]]
            assert history[0]["answer"] == config["model"] + q["parent"]
        else:
            assert history == []
        if q["id"] == "helm-1" and config["model"] == "first":
            raise TimeoutError()
        return dict(answer=config["model"] + q["id"], evidenceSnapshot={"citedIds": ["S1"]},
                    sources=[dict(id="S1", path="README.md", start=1, end=1)])

    monkeypatch.setattr(agent, "ask_agent", answer)
    first, second = tmp_path / "1.jsonl", tmp_path / "2.jsonl"
    for label, file in (("first", first), ("second", second)):
        await bench.run(tmp_path, file, label, "default")
    assert [r["status"] for r in map(json.loads, first.read_text(encoding="utf-8").splitlines())].count("parent_failed") == 1
    destination = tmp_path / "pair"
    bench.blind(first, second, destination)
    keyfile = destination / "organizer" / "key.json"
    key = json.loads(keyfile.read_text(encoding="utf-8"))
    assert len(list((destination / "review").iterdir())) == 25
    assert not (destination / "review" / "key.json").exists()
    for cid, q in by_id.items():
        packet = (destination / "review" / f"{cid}.txt").read_text(encoding="utf-8")
        side_a, side_b = packet.split("================ B ================")
        for letter, section in (("A", side_a), ("B", side_b)):
            arm = key["assignment"][cid][letter]
            if q["parent"] and (arm, cid) != ("first", "helm-5"):
                assert arm + q["parent"] in section
            if not (arm == "first" and cid in ("helm-1", "helm-5")):
                assert arm + cid in section
                assert "[S1] README.md:1-1" in section
    grades = tmp_path / "grades.csv"
    with grades.open("w", encoding="utf-8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["题号", "匿名位", "事实", "覆盖", "易懂", "引用", "判分依据"])
        for cid, mapping in key["assignment"].items():
            for letter, arm in mapping.items():
                writer.writerow([cid, letter, 2, 2, 1, 2 if arm == "first" else 1, "校准分数"])
    stats = bench.score(grades, keyfile)
    assert stats["arms"]["second"]["counts"]["全部"] == dict(n=25, content=25, supported=0)
    assert stats["arms"]["first"]["counts"]["故障解释"]["supported"] == 5
    assert stats["paired_supported_pass"] == {"first": 25}
