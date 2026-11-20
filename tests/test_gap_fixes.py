from eval.gap_fixes import needs_test,proof,soft_search


def test_assertion_requires_observed_test_source_and_literal():
    views=[dict(path='src/a.go',excerpt='require.Error(t, err)'),dict(path='src/a_test.go',excerpt='require.Error(t, err)')]
    assert needs_test('对非法请求有没有测试覆盖？')
    assert not needs_test('默认配置是什么？')
    assert proof(dict(proofId=1,assertion='require.Error(t, err)'),views) is None
    assert proof(dict(proofId=2,assertion='require.NoError(t, err)'),views) is None
    assert proof(dict(proofId=2,assertion='require.Error(t, err)'),views)==2


def test_named_config_competes_under_code_preference():
    def chunk(p,t):return dict(path=p,text=t,start=1,end=1)
    cs=[chunk(f'cmd/f{i}.go','entry point command '+' entry'*5) for i in range(15)]
    cs.append(chunk('local/pyproject.toml','entry'))
    hits=soft_search(cs,'entry command pyproject','code')
    assert len(hits)==8 and any(c['path']=='local/pyproject.toml' for c in hits)
