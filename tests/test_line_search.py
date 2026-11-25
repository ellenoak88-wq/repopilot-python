from repopilot.line_search import grep_lines


def test_literal_terms_filter_path_and_use_one_based_lines():
    files = {"README.md": "addr[0]", "src/port.go": "noise\nreturn Addr[0] // 65535",
             "src/test.go": "Addr0\n65535"}
    assert grep_lines(files, ["addr[0]", "65535"], "src/*")[0] == (
        "src/port.go", 2, "return Addr[0] // 65535")
    assert grep_lines(files, ["addr[0]"], "src/test.go") == []
    assert grep_lines(files, [], "*") == []


def test_bounded_results_include_matched_portion_of_long_line():
    files = {"p": "z"*300 + "needle\nneedle\nneedle\nneedle"}
    hits = grep_lines(files, ["needle"], limit=2)
    assert len(hits) == 2 and hits[0][1] == 1 and "needle" in hits[0][2]
    assert all(len(line) <= 180 for _, _, line in hits)


def test_leading_globstar_includes_root_files():
    hits = grep_lines({"Makefile": "test:", "a/Makefile": "test:", "other": "test:"}, ["test:"], "**/Makefile")
    assert {path for path, _, _ in hits} == {"Makefile", "a/Makefile"}


def test_explicit_file_set_allows_more_than_three_lines_per_file():
    files = {"a/api": "match\n"*6, "a/test": "match", "a/skip": "match"}
    hits = grep_lines(files, ["match"], "a/{api,test}", limit=10)
    assert len(hits) == 7 and {p for p, _, _ in hits} == {"a/api", "a/test"}
    assert len(grep_lines(files, ["match"], "a/*")) == 5
