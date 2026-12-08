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
        return {"findings":[{**rows[0],"finding":"x"*1801},rows[1]]}
    monkeypatch.setattr("repopilot.investigation.request_json",response)
    await inv.audit_links("question",{},None,None)
    assert "1800" in inv.answer() and "源码证据不足" not in inv.answer() and "[S2]" in inv.answer()


async def test_inventory_survives_count_only_plan_and_exhausted_review():
    skills = [f"format-{i:02}" for i in range(85)]
    commands = [f"view-{i:02}" for i in range(16)]
    files = [{"path":"docs/reference.md", "content":"\n".join(
        ["# Skill catalog", "| Skill |", "| --- |", *[f"| {name} |" for name in skills]])}]
    files.extend({"path":f"commands/{name}.md", "content":f"---\nname: {name}\n---\n# /{name}"}
                 for name in commands)
    inv = Investigation(files, lambda c: {**c, "id":f"S{len(inv.opened)+1}"}, lambda *a,**kw:None,
                        question="具体是 哪85 项技能、16 个斜杠命令")
    plan = await inv.run("plan_search", {"facts":[{"fact":"仓库有多少项", "terms":["85"]}]})
    assert [p["question"] for p in plan] == ["列出85 个技能的名称", "列出16 个斜杠命令的名称"]
    await inv.run("list_files", {"fact":2,"glob":"commands/*.md"})
    inv.finish_review()
    answer = inv.answer()
    assert all(answer.count(f"`{name}`")==1 for name in skills)
    assert all(answer.count(f"`/{name}`")==1 for name in commands)
    proofs = inv.findings[1]["evidence"]
    assert len(proofs) == 16
    assert all(p["quote"] in inv.opened[p["source"]]["text"] and f"[{p['source']}]" in answer for p in proofs)


def test_directory_count_does_not_invent_names_and_qualified_questions_keep_their_scope():
    from repopilot.catalog import command_definitions, requested_lists
    assert requested_lists("列出支持 Linux 的斜杠命令") == []
    inv = inquiry([{"path":"commands/example.md","content":"# Some examples\nTry /unrelated"},
                   {"path":"commands/a.md","content":"---\nname: actual\n---"}])
    result = command_definitions(inv, 1, 2)
    assert result["unique"] == 1 and "`/actual`" in result["finding"]
    assert "匹配 2 个" in result["finding"] and "另有 1 个文件" in result["finding"]
    assert "/unrelated" not in result["finding"] and "/example" not in result["finding"]


async def test_scoped_directory_tool_cites_declarations_only_in_requested_directory():
    inv = inquiry([{"path":f"{prefix}commands/demo.md", "content":f"# /{name}"}
                   for prefix, name in ((".one/", "first"), (".two/", "second"))])
    inv.facts = ["Which slash commands are defined under .two?"]
    result = await inv.run("list_files", {"fact":1, "glob":".two/commands/*.md", "verifyCommandNames":True})
    assert result["verifiedNames"] == 1 and result["sourceIds"] == ["S1"]
    inv.review([])
    assert "`/second`" in inv.answer() and "/first" not in inv.answer()

