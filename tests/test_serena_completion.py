from repopilot.completion import complete, group_symbols


def test_no_evidence_is_displaced_by_budget_or_oversized_function():
    path='a.go'
    lines=[str(i) for i in range(1,181)]
    source={path:'\n'.join(lines)}
    spans=[(1,25),(31,55),(61,120)]
    groups=group_symbols([dict(path=path,start=a,end=b,name=f'f{a}') for a,b in spans])
    def hit(a,b):
        return dict(path=path,start=a,end=b,text='\n'.join(lines[a-1:b]),score=9)
    original=[hit(1,3),hit(31,34),hit(70,72),hit(121,121)]
    result,added=complete(original,source,groups)
    assert added==22 and result[1:]==original[1:]
    assert result[0]['score']==9 and result[0]['text']==source[path].split('\n25\n')[0]+'\n25'
    assert original[0]['end']==3
    assert complete(original,{path:'x'*9999+'\n'+source[path]},groups)[0][0]==original[0]
