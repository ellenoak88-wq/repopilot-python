import pytest

from repopilot.definitions import already_visible, called_definition


def excerpt(path, text, start):
    return dict(path=path, start=start, end=start + text.count("\n"), text=text)


@pytest.mark.parametrize(("path", "body", "call", "definition"), [
    ("t.go", "package t\nfunc run() { helper() }\nfunc helper() {}", 2, 3),
    ("t.py", "def run():\n    helper()\ndef helper():\n    pass", 2, 3),
    ("t.ts", "export function run() { helper(); }\nfunction helper() {}", 1, 2),
])
def test_resolves_calls_visible_in_source(path, body, call, definition):
    anchor = excerpt(path, body.splitlines()[call - 1], call)
    result = called_definition(body, anchor, "helper")
    assert result is not None
    assert result["start"] == definition
    assert result["text"] == "\n".join(body.splitlines()[definition - 1:])
    assert not already_visible(result, [anchor])
    assert already_visible(result, [excerpt(path, body, 1)])
    assert not called_definition(body, {**anchor, "text": anchor["text"].split("helper")[0]}, "helper")


@pytest.mark.parametrize("line", ["// helper()", 'var log = "helper()"', "func run(){ other.helper() }",
                                   "func run(helper func()){ helper() }", "func helper() {}"])
def test_go_rejects_non_calls_or_shadowed_names(line):
    body = "package t\n" + line + "\nfunc helper() {}"
    assert called_definition(body, excerpt("a.go", line, 2), "helper") is None
