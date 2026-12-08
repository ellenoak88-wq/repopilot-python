from eval.compare_fusion import candidate_pools
from repopilot.hybrid import chunk_key, fuse


def test_weighted_start_matches_frozen_fusion():
    chunks = [dict(path=f"{i}.go", start=1, end=1) for i in range(200)]
    lexical, dense = chunks[:150], chunks[50:][::-1]
    frozen = candidate_pools(lexical, dense)["weighted"][:50]
    actual = fuse(lexical, dense, 50, priority="vector", priority_weight=2)
    assert list(map(chunk_key, actual)) == list(map(chunk_key, frozen))


def test_live_soft_candidates_match_frozen_reference():
    from eval.gap_fixes import soft_search as reference
    from repopilot.gap_retrieval import KINDS, soft_search

    paths = [f"src/entry{i}.go" for i in range(12)] + [
        "cli/main_test.go",
        "local/package.json",
        "docs/README.md",
        "app/entry.py",
    ]
    chunks = [
        dict(path=path, start=1, end=1, text="entry " * (i + 1))
        for i, path in enumerate(paths)
    ]
    for kind in KINDS:
        assert soft_search(chunks, "entry package.json", kind) == reference(
            chunks, "entry package.json", kind
        )
