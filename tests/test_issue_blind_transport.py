"""Exercise the actual Agent tool loop over an anonymised enumeration fixture."""
import json

import httpx

from repopilot.issue_checks import score_catalog


async def test_blind_list_goes_through_plan_read_review_without_a_second_model():
    skills=[f"item-{i:02}" for i in range(85)]
    commands=[f"/cmd-{i:02}" for i in range(16)]
    files=[{"path":"catalog.md","content":"、".join(skills)},
           {"path":"commands.md","content":"、".join(commands)}]
    original="请列出示例的全部技能与命令。"
    rows=[{"fact":i,"finding":"、".join(names),"evidence":[{"source":f"S{i}","startLine": 1, "endLine": 1}]}
          for i,names in enumerate((skills,commands),1)]
    seq=[("plan_search",{"facts":[{"fact":"哪些技能","terms":["item-01"]},{"fact":"哪些斜杠命令","terms":["cmd-01"]}]}),
         ("read_file",{"fact":1,"path":"catalog.md","start":1,"end":1}),
         ("read_file",{"fact":2,"path":"commands.md","start":1,"end":1}),
         ("review_facts",{"findings":rows})]
    calls=[]
    def provider(request):
        payload=json.loads(request.content)
        if not calls:
            assert original in str(payload)
            assert "SECRET_ORIGINAL_ANSWER" not in str(payload)
            assert "item-00" not in str(payload)
        calls.append(payload)
        if "tools" not in payload:
            material = payload["messages"][-1]["content"]
            assert original in material and all(name in material for name in skills + commands)
            text = "、".join(skills) + " [S1]\n\n" + "、".join(commands) + " [S2]"
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})
        name,args=seq.pop(0)
        message={"role":"assistant","tool_calls":[{"type":"function","id":str(len(calls)),"function":{
                "name":name,"arguments":json.dumps(args,ensure_ascii=False)}}]}
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":message}]})
    # Capture the product output independently, outside the agent and the provider.
    from repopilot.agent import ask_agent
    config={"model":"fixture","key":"fixture","base":"https://fixture.invalid","effort":"default"}
    repo={"id":"fixture/public-catalog","sha":"1234","demo":True}
    result=await ask_agent(repo=repo,files=files,question=original,
                           config=config,transport=httpx.MockTransport(provider))
    measured=score_catalog({"技能":set(skills),"命令":set(commands)},result["answer"])
    assert [(s["found"],len(s["extra"]),len(s["duplicates"])) for s in measured.values()] == [(85,0,0),(16,0,0)]
    assert len(calls)==5
