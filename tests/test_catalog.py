import json
import httpx
import pytest

from repopilot.agent import ask_agent
from repopilot.investigation import Investigation


def inquiry(files):
    captured = []
    def cite(chunk):
        source = {**chunk,"id":f"S{len(captured)+1}"}
        captured.append(source)
        return source
    return Investigation(files,cite,lambda *a,**kw:None)


async def test_partial_reads_overlap_declared_count_and_long_result():
    names = [f"extension-{i:04d}" for i in range(84)]
    rows = ["| "+n+" |" for n in [*names,names[0]]]
    files = [{"path":"list.md","content":"\n".join(["# Plugin catalog","| Plugin |","| --- |",*rows])}]
    inv = inquiry(files)
    inv.facts=["具体是哪85个插件"]
    for start,end in [(1,14),(10,20),(70,88)]:
        await inv.run("read_file",{"fact":1,"path":"list.md","start":start,"end":end})
    inv.review([{"fact":1,"finding":"x"*1500,"evidence":[]}])
    text = inv.answer()
    assert all(text.count(n)==1 for n in names)
    assert "84 个不同名称" in text and "相差 1 项" in text and "1 次重复" in text
    for proof in inv.findings[0]["evidence"]:
        assert proof["quote"] in inv.opened[proof["source"]]["text"]


async def test_heading_scoped_list_and_ambiguous_headings():
    inv=inquiry([{"path":"options.md","content":"# Options\n## Local\n- alpha\n- beta\n## Global\n- gamma\n"}])
    inv.facts=["列出本地选项"]
    source=await inv.run("read_file",{"fact":1,"path":"options.md","start":1})
    args={"fact":1,"source":source["id"],"column":"","heading":"Local"}
    await inv.run("extract_catalog",args)
    inv.review([])
    assert "alpha" in inv.answer() and "gamma" not in inv.answer()
    inv.files["options.md"]+="## Local\n- other"
    from repopilot.catalog import collect
    with pytest.raises(ValueError,match="唯一"):
        collect(inv,1,"options.md","","Local")


async def test_five_catalog_sections_accumulate_with_overlapping_reads():
    groups = (58, 10, 5, 5, 7)
    doc = ["# Formats"]
    names = set()
    for group, count in enumerate(groups):
        doc.extend([f"## Family {group}", "| Format |", "| --- |"])
        for n in range(count):
            name = f"fmt-{group}-{n:02d}"
            names.add(name)
            doc.append(f"| {name} |")
    inv = inquiry([{"path":"formats.md", "content":"\n".join(doc)}])
    inv.facts = ["列出 85 个格式"]
    source = await inv.run("read_file", {"fact":1, "path":"formats.md", "start":1})
    args = {"fact":1, "source":source["id"], "column":"Format"}
    total = 0
    for group, count in enumerate(groups):
        result = await inv.run("extract_catalog", {**args, "heading":f"Family {group}"})
        total += count
        assert (result["added"], result["total"]) == (count, total)
    assert (await inv.run("extract_catalog", args))["added"] == 0
    inv.review([])
    assert all(inv.answer().count(f"`{name}`") == 1 for name in names)
    assert len(inv.findings[0]["evidence"]) > 1


async def test_markdown_catalog_tool_loop():
    files=[{"path":"manual.md","content":"# Available formats\n| Description | Format |\n| --- | --- |\n| text | TXT |\n| graphics | SVG |"}]
    calls=[("plan_search",{"facts":[{"fact":"列出文件格式","terms":["Format"]}]}),
           ("read_file",{"fact":1,"path":"manual.md","start":1}),
           ("extract_catalog",{"fact":1,"source":"S1","column":"Format","heading":"Available formats"}),
           ("review_facts",{"findings":[]})]
    def model(request):
        data=json.loads(request.content)
        if len(calls)==4:
            assert "manual.md" not in str(data) and "SVG" not in str(data)
        name,args=calls.pop(0)
        msg={"role":"assistant","tool_calls":[{"type":"function","id":f"call{len(calls)}",
             "function":{"name":name,"arguments":json.dumps(args)}}]}
        return httpx.Response(200,json={"choices":[{"message":msg}]})
    result=await ask_agent(repo={"id":"demo/sample","sha":"fixture","demo":True},files=files,chunks=[],
        question="列出支持的文件格式",investigate=True,config={"key":"fixture","model":"fixture","base":"https://fixture.invalid"},
        transport=httpx.MockTransport(model))
    assert not calls and result["evidenceSnapshot"]["citedIds"] == ["S1"]
    assert all(s in result["answer"] for s in ("TXT","SVG","[S1]"))


async def test_rejected_fact_does_not_discard_valid_sibling(monkeypatch):
    inv=inquiry([{"path":"a","content":"one"},{"path":"b","content":"two"}])
    inv.facts=["first","second"]
    for n,path in enumerate(("a","b"),1):
        await inv.run("read_file",{"fact":n,"path":path,"start":1})
    rows=[{"fact":n,"finding":s,"evidence":[{"source":f"S{n}","quote":s}]} for n,s in enumerate(("one","two"),1)]
    inv.review(rows)
    async def response(*a,**kw):
        return {"findings":[{**rows[0],"finding":"x"*901},rows[1]]}
    monkeypatch.setattr("repopilot.investigation.request_json",response)
    await inv.audit_links("question",{},None,None)
    assert "900" in inv.answer() and "源码证据不足" not in inv.answer() and "[S2]" in inv.answer()

