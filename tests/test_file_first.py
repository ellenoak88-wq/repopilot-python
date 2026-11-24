from repopilot.evidence_slots import allocate, overlaps
from repopilot.file_search import FileIndex
from repopilot.focused_read import focus


def chunk(path, text, start=1) -> dict:
    return dict(path=path, text=text, start=start, end=start+text.count("\n"))


def test_comments_keys_and_symbols_are_file_searchable():
    rows = [chunk(f"src/f{i}.py", "pass") for i in range(15)]
    rows[-1].update(text="# 65535\nLIMIT_PORT = 12", scope="validateEndpoint")
    idx = FileIndex({c["path"]:c["text"] for c in rows}, rows)
    for q, rewrite in (("端口 65535",""),("","LIMIT_PORT"),("","validateEndpoint")):
        assert idx.files(q, rewrite)[0] == rows[-1]["path"]


def test_two_roles_get_distinct_slots_and_visible_lines_are_skipped():
    rows = [chunk("server.go","validate check"),chunk("server_test.go","test assert"),
            chunk("old.go","validate test")]
    idx = FileIndex({c["path"]:c["text"] for c in rows}, rows)
    picked = allocate(idx, list(idx.by_file),"哪里校验，哪个测试覆盖","validate test",rows,[rows[-1]])
    assert [c["path"] for c in picked] == ["server.go","server_test.go"]
    assert not overlaps(chunk("server.go","x",20),picked)


def test_read_selected_make_target_and_named_definition():
    make = "build:\n\tgo build ./...\ntest:\n\tgo test ./..."
    got = focus(chunk("Makefile",make),"make test","",{"Makefile":make},{})
    assert (got["start"],got["end"],got["text"]) == (3,4,"test:\n\tgo test ./...")
    src = "header\nfunc Check() {\n return\n}"
    got = focus(chunk("a.go",src),"Check","",{"a.go":src},{"a.go":[(2,4,"Check")]})
    assert (got["start"],got["end"]) == (2,4)
