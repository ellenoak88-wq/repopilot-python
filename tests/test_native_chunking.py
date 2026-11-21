import pytest

from repopilot.chunking import chunk_file
from repopilot.github import eligible
from repopilot.routing import file_kind
from repopilot.gap_retrieval import eligible as gap_eligible


@pytest.mark.parametrize(("path", "source", "expected"), [
    ("lib.rs", "/// storage\n#[derive(Debug)]\npub struct Store;\nimpl<T> Cache<T> for Store {\n /// Fetch\n #[inline]\n fn get(&self)->i32 { 1 }\n}",
     [("Store", 1, 3), ("impl Cache<T> for Store / get", 5, 8)]),
    ("A.java", "class A {\n /** text */\n @Deprecated\n public int read(int k) { return k; }\n A(int key) {}\n}",
     [("A / read", 2, 4), ("A / A", 5, 6)]),
    ("a.hpp", "#include <string>\nnamespace api {\ntemplate <typename T>\nclass Cache {\npublic:\n T *get(int);\n};\ntemplate<class T>\nT* Cache<T>::get(int k) { return nullptr; }\n}",
     [("api / Cache", 3, 5), ("api / Cache / get", 6, 7), ("api / Cache<T>::get", 8, 10)]),
    ("short.cpp", "template<class T> T twice(T x) { return x+x; }", [("twice", 1, 1)]),
    ("entry.c", "int main(void) {return 0;}", [("main", 1, 1)]),
    ("Row.cs", "public record Row(int Value);", [("Row", 1, 1)]),
    ("module.C", "namespace api {\nint run() {return 1;}\n}", [("api / run", 2, 3)]),
    ("module.c", "#include <stdio.h>\nint *alloc(int n);\nstatic int run(void) {\n return 1;\n}",
     [("alloc", 2, 2), ("run", 3, 5)]),
    ("Db.cs", "namespace Api;\npublic class Db {\n public int X {get;set;}\n public int Get() => X;\n}",
     [("Api / Db / X", 3, 3), ("Api / Db / Get", 4, 5)]),
])
def test_native_source_is_imported_routed_and_citable(path, source, expected):
    assert eligible(dict(path=path, size=len(source), type="blob"))
    assert file_kind(path) == "source" and gap_eligible(path, "code")
    chunks = chunk_file(path, source)
    assert set(expected) <= {(c["scope"], c["start"], c["end"]) for c in chunks}
    assert all(c["text"] == "\n".join(source.split("\n")[c["start"]-1:c["end"]]) for c in chunks)
    assert "\n".join(c["text"] for c in chunks) == source


def test_long_rust_method_preserves_scope_at_statement_boundaries():
    src = "impl Service {\n fn run(&self) {\n" + "  step();\n" * 80 + " }\n}"
    chunks = chunk_file("main.rs", src, size=12, overlap=2)
    assert len(chunks) > 5
    assert all(c["scope"] == "impl Service / run" and c["end"]-c["start"] < 12 for c in chunks[1:])
