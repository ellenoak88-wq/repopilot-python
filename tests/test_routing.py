import pytest

from repopilot.routing import file_kind, literal_search, plan_route


@pytest.mark.parametrize(
    "query, priority",
    [
        ("怎样快速上手这个项目？", "vector"),
        ("项目默认配置在哪里？", "bm25"),
        ("怎样调用 loadConfig？", "grep"),
        ("函数 parse 在哪里定义？", "grep"),
        ("查找 server.timeout", "grep"),
        ("环境变量 APP_PORT 在哪里？", "grep"),
        ("src/config.go 是什么？", "grep"),
        ('报错："could not load" 是怎么回事？', "grep"),
        ("parse() 在哪？", "grep"),
        ("为什么出现 permission denied？", "grep"),
        ("--max-retries 生效了吗？", "grep"),
        ("port=3211 在哪里设置？", "grep"),
    ],
)
def test_query_signal(query, priority):
    assert plan_route(query).priority == priority


def test_fixed_strings_and_identifier_boundaries():
    chunks = [dict(path="x.py", text="foo_bar fooXbar too_long_name", start=1, end=2)]
    assert literal_search(chunks, ["too_long", "foo.bar", ".*"], 5) == []
    assert literal_search(chunks, ["foo_bar"], 5)
    assert file_kind("docs/ReadMe.MD") == "readme"
    assert file_kind("src/main.tsx") == "source"
    assert file_kind("src/config.yaml") == "config"
