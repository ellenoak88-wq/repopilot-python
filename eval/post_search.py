"""Measure same-turn evidence gains from the production Agent's read-only tools."""

from eval.chat_metrics import covered_groups, ratio
from repopilot.agent import ask_agent
from repopilot.models import select_model


def investigation_metrics(result, groups):
    """Count covered gold groups from actual opened sources and validated final citation IDs."""
    sources = result["sources"]
    cited = set(result["evidenceSnapshot"]["citedIds"])
    stages = {"first5Opened": sources[:5], "allOpened": sources,
              "finalCited": [s for s in sources if s["id"] in cited]}
    scores = {}
    for name, items in stages.items():
        union = covered_groups(groups, items)
        single = set().union(*(covered_groups(groups, [s]) for s in items))
        scores[name] = {"union": len(union), "singleChunk": len(single),
                        "hitQuestions": int(bool(union)), "completeQuestions": int(len(union) == len(groups))}
    return len(groups), scores


async def evaluate(store, snapshot, cases, split, document_search=None, document_types=()):
    """Run fresh investigations on the frozen split and aggregate verified evidence coverage."""
    config = select_model()
    if not config["key"]:
        raise ValueError("补搜评测需要配置模型 API Key。")
    repo = store.get(snapshot["repo"])
    files = store.files(repo["id"])
    selected = [c for c in cases if c["split"] == split and c["answerable"]]
    rows = []
    retries = 0

    for i, case in enumerate(selected, 1):
        question = case["question"]
        for attempt in range(2):
            try:
                result = await ask_agent(repo=repo, files=files, question=question,
                                         config=config, document_search=document_search, document_types=document_types,
                                         on_event=lambda event: None)
                break
            except ValueError:
                if attempt:
                    raise
                retries += 1
        else:
            raise RuntimeError("No completed answer")
        rows.append(investigation_metrics(result, case["evidence_groups"]))
        print(f"post-search · 已评估 {i}/{len(selected)} 题", flush=True)
    group_count = sum(count for count, _ in rows)
    scores = {}
    for stage in ("first5Opened", "allOpened", "finalCited"):
        scores[stage] = {metric: ratio(sum(row[stage][metric] for _, row in rows), denominator)
                         for metric, denominator in (("union", group_count), ("singleChunk", group_count),
                                                     ("hitQuestions", len(rows)), ("completeQuestions", len(rows)))}
    return dict(questions=len(rows), model=config["model"], effort=config["effort"], retries=retries,
                protocol="investigate-v1: opened sources and final citations",
                **scores)
