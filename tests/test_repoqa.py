import pytest

from eval.run_repoqa import reference


def test_repoqa_reference_uses_bytes_and_inclusive_report_lines():
    src = "// 汉字\nfunc f() {\n}\n"
    raw = src.encode()
    n = dict(path='x.go', start_byte=raw.index(b'func'), end_byte=raw.index(b'}') + 1,
             start_line=1, end_line=3)
    assert reference(n, src) == {'path': 'x.go', 'start': 2, 'end': 3}
    with pytest.raises(ValueError):
        reference({**n, 'end_line': 4}, src)
