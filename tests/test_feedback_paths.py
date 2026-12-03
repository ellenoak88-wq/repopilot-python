from repopilot.feedback_paths import locate

FILES = [{"path":"src/config.py","content":"DEFAULT_TIMEOUT = 8"},
         {"path":"src/auth.py","content":"def check_token(): pass"}]


def test_unique_basename_or_declaration():
    assert locate(FILES,"漏掉了config.py","")["candidates"] == ["src/config.py"]
    assert locate(FILES,"应该找到 check_token()","")["unique"]
    assert locate(FILES,"DEFAULT_TIMEOUT","")["candidates"] == ["src/config.py"]


def test_weak_or_ambiguous_matches_need_confirmation():
    other = {"path":"tests/config.py","content":""}
    result = locate([*FILES,other],"config.py","")
    assert not result["unique"] and result["total"] == 2
    assert locate([*FILES,other],"src/config.py","")["unique"]
    result=locate(FILES,"遗漏配置内容","")
    assert result["candidates"]==["src/config.py"] and not result["unique"]
    assert not locate(FILES,"不完整","看一下 auth.py")["unique"]
    assert not locate(FILES,"不完整","")["candidates"]
