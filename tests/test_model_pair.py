import httpx
import pytest

from eval.model_pair import summarize_outcomes, verify_model


async def test_model_comparison_rejects_provider_substitution():
    request = httpx.Request("POST", "https://example.test/responses", json={"model": "gpt-6.2-astra"})
    await verify_model(httpx.Response(200, request=request, json={"model": "gpt-6.2-astra-2026-11-17"}))
    with pytest.raises(RuntimeError, match="model mismatch"):
        await verify_model(httpx.Response(200, request=request, json={"model": "gpt-5.4-mini"}))


def test_invalid_selection_preserves_denominator_and_network_failures_are_not_scored(tmp_path):
    ref = dict(path="file.go", start=5, end=6)
    case = dict(id="q", evidence_groups=[dict(any_of=[ref])])
    good = dict(final=[ref], calls=2, inputTokens=30, outputTokens=10, firstSearch=True, gapSearch=False)
    jobs = [(case, "baseline"), (case, "candidate")]
    configs = {side: dict(model=side) for _, side in jobs}
    args = (configs, [case], {"q": []}, {}, "", "", tmp_path)
    report = summarize_outcomes(jobs, [good, ValueError("Invalid rank selection")], *args)
    assert report["scored"] == 1 and report["matchedQuestions"] == 0
    assert report["results"]["candidate"]["metrics"]["5"]["evidence"] == {"union": 0, "total": 1, "single_chunk": 0}
    assert report["paired"]["5"]["questionsLost"] == 1
    with pytest.raises(RuntimeError):
        summarize_outcomes(jobs, [good, httpx.ConnectError("offline")], *args)
