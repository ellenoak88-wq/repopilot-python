"""Verify evidence and session boundaries for the optional SDK evaluation."""

import json
import pytest
from eval.harness_trial.tools import Snapshot, bind_snapshot
from eval.harness_trial.report import sdk_stats


def test_snapshot_binding_blocks_cross_commit_reuse(tmp_path):
    corpus = tmp_path / "corpus.json"
    corpus.write_text('{"main.py":"same text"}')
    bind_snapshot(tmp_path, corpus, "first", False)
    bind_snapshot(tmp_path, corpus, "first", True)
    with pytest.raises(ValueError):
        bind_snapshot(tmp_path, corpus, "second", True)
    corpus.write_text('{"main.py":"other text"}')
    with pytest.raises(ValueError):
        bind_snapshot(tmp_path, corpus, "first", True)


def test_read_only_tools_assign_sources_only_for_opened_lines(tmp_path):
    ledger = tmp_path / "reads.jsonl"
    snapshot = Snapshot({"main.py": "header\nneedle", "README.md": "intro"}, ledger)
    assert snapshot.call("search_lines", {"terms": ["needle"]})["matches"][0][:2] == (
        "main.py",
        2,
    )
    assert not ledger.exists()
    for args in ({"path": "../secret", "start": 1}, {"path": "main.py", "start": 5}):
        with pytest.raises(ValueError):
            snapshot.call("read_file", args)
    item = snapshot.call("read_file", {"path": "main.py", "start": 2, "end": 200})
    assert (item["id"], item["lines"]) == ("S1", [[2, "needle"]])
    assert (
        Snapshot(snapshot.files, ledger).call(
            "read_file", {"path": "README.md", "start": 1}
        )["id"]
        == "S2"
    )


def test_sdk_tokens_include_cache_but_do_not_recount_the_parent(tmp_path):
    directory = tmp_path / "home"
    directory.mkdir()
    rows = [
        {
            "type": "assistant/message",
            "data": {
                "usage": {"inputTokens": 3, "outputTokens": n, "cacheReadTokens": 7}
            },
        }
        for n in (4, 5)
    ]
    (directory / "session.v4.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    result = sdk_stats(
        {"parent": "first", "usage": {"reportedRounds": 1, "output": 5}}, tmp_path
    )
    assert result == dict(input=10, output=5, reportedRounds=1)
